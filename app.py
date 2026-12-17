"""
בוט המשלוחים - שרת ראשי.

ציבורי:   /webhook/green-api (הודעות נכנסות), /f/<token> (טופס הזמנה), /api/form/<token>
מוגן:     /app (מסך הפקידה) וכל /api/* האחרים - דורשים סיסמה
"""

import asyncio
import logging
import re
import secrets
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import BackgroundTasks, Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

import backup
import brain
import db
import gate
import manager
from config import BASE_DIR, normalize_phone, settings

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
logger = logging.getLogger("app")

STATIC = BASE_DIR / "static"
UPLOADS = Path(settings.UPLOAD_DIR)
try:
    from zoneinfo import ZoneInfo
    IL_TZ = ZoneInfo("Asia/Jerusalem")
except Exception:  # אם אין מאגר אזורי זמן
    IL_TZ = timezone(timedelta(hours=2))

PAY_NAMES = {"credit": "אשראי", "bit": "ביט", "bank": "העברה בנקאית", "cash": "מזומן"}
_seen: Dict[str, float] = {}


# ---------------------------------------------------------------- startup

async def _monitor_loop() -> None:
    while True:
        try:
            await gate.check_and_protect()
        except Exception as e:  # לא מפילים את השרת בגלל בדיקה
            logger.error("monitor error: %s", e)
        await asyncio.sleep(settings.STATE_CHECK_SECONDS)


@asynccontextmanager
async def lifespan(app: FastAPI):
    UPLOADS.mkdir(parents=True, exist_ok=True)
    await asyncio.to_thread(backup.restore)
    db.init()
    if not settings.ALLOWED_NUMBERS:
        logger.warning("ALLOWED_NUMBERS is empty - the bot will not answer or send to anyone")
    tasks = [asyncio.create_task(_monitor_loop()), asyncio.create_task(manager.summary_loop()), asyncio.create_task(backup.loop())]
    yield
    for t in tasks:
        t.cancel()
    await backup.save_now()  # שמירה אחרונה לפני כיבוי


app = FastAPI(lifespan=lifespan)
app.mount("/static", StaticFiles(directory=str(STATIC)), name="static")

security = HTTPBasic(realm="clerk")


def clerk_auth(creds: HTTPBasicCredentials = Depends(security)) -> str:
    ok_user = secrets.compare_digest(creds.username, settings.CLERK_USER)
    ok_pass = bool(settings.CLERK_PASSWORD) and secrets.compare_digest(creds.password, settings.CLERK_PASSWORD)
    if not (ok_user and ok_pass):
        raise HTTPException(status_code=401, detail="unauthorized", headers={"WWW-Authenticate": 'Basic realm="clerk"'})
    return creds.username


# ---------------------------------------------------------------- helpers

def fmt_phone(p: str) -> str:
    """972526467447 -> 052-6467447"""
    n = normalize_phone(p)
    if n.startswith("972") and len(n) == 12:
        local = "0" + n[3:]
        return f"{local[:3]}-{local[3:]}"
    return p


def addr(o: Dict[str, Any], side: str) -> str:
    street, house, apt, city = (o.get(f"{side}_{k}") or "" for k in ("street", "house", "apt", "city"))
    s = f"{street} {house}".strip()
    if apt:
        s += f", דירה {apt}"
    return f"{s}, {city}" if city else s


def customer_name(phone: str) -> str:
    c = db.one("SELECT name FROM customers WHERE phone=?", (phone,))
    return (c or {}).get("name") or fmt_phone(phone)


def form_link(phone: str) -> str:
    token = uuid.uuid4().hex
    db.run("INSERT INTO form_tokens(token, phone, created_at) VALUES(?,?,?)", (token, phone, time.time()))
    return f"{settings.PUBLIC_URL}/f/{token}"


def order_context(phone: str) -> str:
    rows = db.q("SELECT id, status, tracking FROM orders WHERE phone=? AND status!='closed' ORDER BY id DESC LIMIT 5",
                (phone,))
    names = {"new": "התקבלה, ממתינה לפתיחה", "open": "בדרך", "delivered": "נמסרה"}
    return "\n".join(f"- פנייה #{r['id']}: {names.get(r['status'], r['status'])}"
                     + (f", מספר מעקב {r['tracking']}" if r["tracking"] else "") for r in rows)


async def say(phone: str, text: str, kind: str, delay: bool = True) -> dict:
    """שולח ללקוח דרך השער ושומר בהיסטוריה רק אם יצא (או במצב בדיקה יבש)."""
    res = await gate.send(phone, text, kind, human_delay=delay)
    if res["ok"]:
        db.add_message(phone, "bot", text)
    return res


# ---------------------------------------------------------------- webhook

def _auth_webhook(request: Request) -> bool:
    if not settings.WEBHOOK_TOKEN:
        return True
    h = request.headers.get("authorization", "")
    return secrets.compare_digest(h.replace("Bearer ", "").strip(), settings.WEBHOOK_TOKEN)


@app.post("/webhook/green-api")
async def webhook(request: Request, background: BackgroundTasks):
    if not _auth_webhook(request):
        raise HTTPException(status_code=401)
    try:
        data = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid json"}, status_code=400)

    tw = data.get("typeWebhook")
    sender = data.get("senderData", {})
    chat_id = sender.get("chatId", "")
    if tw == "outgoingMessageReceived":
        # הודעה שנכתבה מהטלפון עצמו. בצ'אט "הודעה לעצמי" (בדיקות) היא נחשבת הודעה של לקוח.
        # בכל צ'אט אחר זה אומר שבן אדם עונה ללקוח מהוואטסאפ - הבוט שותק בשיחה הזו
        if not settings.SELF_CHAT_NUMBER or chat_id != f"{settings.SELF_CHAT_NUMBER}@c.us":
            if chat_id.endswith("@c.us") and data.get("idMessage", "") not in gate.SENT_IDS:
                p = normalize_phone(chat_id.replace("@c.us", ""))
                if gate.is_allowed(p):
                    background.add_task(owner_wrote, p, _msg_text(data.get("messageData", {})) or "")
            return {"ok": True, "skipped": "outgoing"}
    elif tw != "incomingMessageReceived":
        return {"ok": True, "skipped": tw}
    if data.get("idMessage", "") in gate.SENT_IDS:   # הבוט לא עונה להודעות של עצמו
        return {"ok": True, "skipped": "own_message"}

    if not chat_id.endswith("@c.us"):          # קבוצות, ערוצים וכו' - מתעלמים
        return {"ok": True, "skipped": "not_private"}
    phone = normalize_phone(chat_id.replace("@c.us", ""))

    if not gate.is_allowed(phone):              # מספר לא מורשה: לא שומרים תוכן ולא עונים
        db.run("INSERT INTO sends(ts, phone, kind, result, detail) VALUES(?,?,?,?,?)",
               (time.time(), phone, "incoming", "ignored", ""))
        return {"ok": True, "skipped": "not_allowed"}

    wa_id = data.get("idMessage", "")
    now = time.time()
    for k in [k for k, t in _seen.items() if now - t > 600]:
        _seen.pop(k, None)
    if wa_id in _seen:
        return {"ok": True, "skipped": "duplicate"}
    _seen[wa_id] = now

    md = data.get("messageData", {})
    text = _msg_text(md)
    if text is None:
        return {"ok": True, "skipped": md.get("typeMessage")}
    if not text.strip():
        return {"ok": True, "skipped": "empty"}

    background.add_task(handle_incoming, phone, sender.get("senderName", ""), text.strip(), wa_id)
    return {"ok": True}


def _msg_text(md: Dict[str, Any]) -> Optional[str]:
    mtype = md.get("typeMessage")
    if mtype == "textMessage":
        return md.get("textMessageData", {}).get("textMessage", "")
    if mtype == "extendedTextMessage":
        return md.get("extendedTextMessageData", {}).get("text", "")
    if mtype in ("imageMessage", "videoMessage", "documentMessage", "audioMessage"):
        cap = md.get("fileMessageData", {}).get("caption", "")
        return f"[נשלח קובץ{': ' + cap if cap else ''}]"
    return None


def _is_customer(phone: str) -> bool:
    return db.one("SELECT phone FROM customers WHERE phone=?", (phone,)) is not None


async def owner_wrote(phone: str, text: str) -> None:
    """מישהו ענה מהטלפון עצמו. הבוט שותק בשיחה הזו עד שהפקידה מחזירה אותה לבוט מהמסך.
    את תוכן ההודעה שומרים רק אם זה לקוח משלוחים, כדי שהפקידה תראה את השיחה."""
    p = _pending.pop(phone, None)
    if p:
        p["task"].cancel()
    c = db.convo(phone)
    db.update_convo(phone, mode="human", by_phone=time.time(), needs_reply=0, waiting_since=None, pkg_check=0)
    if _is_customer(phone):
        if text:
            db.add_message(phone, "clerk", text)
        if not c["by_phone"] or c["mode"] != "human":
            db.event("ti-hand-stop", f"ענו ל{customer_name(phone)} מהוואטסאפ · הבוט שותק עד שתחזירי אותו")


# ---------------------------------------------------------------- greetings

GREET_WAIT = 15
GREET_CORE = [
    "היי", "הי", "הלו", "הלוו", "שלום", "שלומות", "שלום רב", "אהלן", "אהלן וסהלן", "אהלנים", "יו",
    "מה קורה", "מה נשמע", "מה המצב", "מה העניינים", "מה שלומך", "מה שלומכם", "מה איתך", "מה הולך",
    "בוקר טוב", "ערב טוב", "צהריים טובים", "צהרים טובים", "שבוע טוב", "שבת שלום", "חג שמח",
    "hi", "hey", "hello", "yo",
]
GREET_EXTRA = ["אחי", "אח שלי", "אחותי", "מותק", "גבר", "נשמה", "חביבי", "מלך", "כפרה", "יא", "וואלה", "רבה", "לך", "לכם"]


def _norm(t: str) -> str:
    t = re.sub(r"[^\w\s]", " ", t.lower())
    t = re.sub(r"(.)\1+", r"\1", t)          # הייייי -> הי
    return " ".join(t.split())


_CORE = sorted({_norm(w) for w in GREET_CORE}, key=len, reverse=True)
_EXTRA = sorted({_norm(w) for w in GREET_EXTRA}, key=len, reverse=True)


def is_greeting(text: str) -> bool:
    """ההודעה היא רק ברכה (היי / שלום / מה קורה אחי...) בלי שום תוכן נוסף."""
    rest, core = _norm(text), False
    if not rest or len(rest) > 40:
        return False
    while rest:
        for w in _CORE + _EXTRA:
            if rest == w or rest.startswith(w + " "):
                core = core or w in _CORE
                rest = rest[len(w):].strip()
                break
        else:
            return False
    return core


def _talked_recently(phone: str) -> bool:
    """הבוט או הפקידה כתבו לו בשעתיים האחרונות - אז "היי" הוא חלק מהשיחה ולא פתיחה."""
    return db.one("SELECT id FROM messages WHERE phone=? AND who IN ('bot','clerk') AND ts>? LIMIT 1",
                  (phone, time.time() - 7200)) is not None


_pending: Dict[str, Dict[str, Any]] = {}


def _wait_for_more(phone: str, name: str, text: str, wa_id: str) -> None:
    entry: Dict[str, Any] = {"text": text, "name": name, "wa_id": wa_id}
    entry["task"] = asyncio.create_task(_greet_later(phone, entry))
    _pending[phone] = entry


async def _greet_later(phone: str, entry: Dict[str, Any]) -> None:
    await asyncio.sleep(GREET_WAIT)
    if _pending.get(phone) is not entry:
        return
    _pending.pop(phone, None)
    try:
        await _greet(phone, entry["name"], entry["text"], entry["wa_id"])
    except Exception as e:
        logger.error("greet failed: %s", e)


async def _greet(phone: str, name: str, text: str, wa_id: str) -> None:
    """הלקוח כתב רק ברכה ולא המשיך תוך 15 שניות."""
    c = db.convo(phone)
    if in_package_convo(phone, c):
        db.upsert_customer(phone, name)
        db.add_message(phone, "in", text, wa_id)
        if c["mode"] == "human" or db.kv_get("bot_off") == "1":
            await respond(phone, text)          # שותק ומסמן לפקידה
        else:
            await say(phone, brain.GREETING, "bot:greet")
        return
    if c["mode"] == "human" or db.kv_get("bot_off") == "1":
        return
    if c["pkg_check"]:
        since = (c["pkg_since"] or 0) - 1
        rows = db.q("SELECT text FROM messages WHERE phone=? AND who='in' AND ts>=?", (phone, since))
        if not all(is_greeting(r["text"]) for r in rows):
            # יש כבר שאלה אמיתית שמחכה לפקידה - שומרים ומחכים לה
            db.add_message(phone, "in", text, wa_id)
            db.update_convo(phone, question=((c["question"] or "") + "\n" + text)[-300:])
            return
        # השאלה לפקידה נפתחה רק בגלל ברכות - סוגרים אותה ועונים בברכה
        db.run("DELETE FROM messages WHERE phone=? AND who='in' AND ts>=?", (phone, since))
        db.update_convo(phone, pkg_check=0, pkg_since=None, pkg_reason=None, question=None, waiting_since=None)
        if not db.one("SELECT id FROM orders WHERE phone=? LIMIT 1", (phone,)) and \
                not db.one("SELECT id FROM messages WHERE phone=? LIMIT 1", (phone,)):
            db.run("DELETE FROM customers WHERE phone=?", (phone,))
    # עוד לא ידוע אם זה לקוח - עונים בברכה בלי לשמור את תוכן השיחה
    res = await gate.send(phone, brain.GREETING, "greet")
    if res["ok"]:
        db.update_convo(phone, greeted=time.time())


def _supplier_reply_target(phone: str) -> Optional[Dict[str, Any]]:
    """אם ההודעה הגיעה מספק מסירה - מחזיר את הספק ואת המשלוח שאליו היא שייכת.
    מספר שהוא גם לקוח (למשל בבדיקות) נחשב ספק רק אם ההודעה האחרונה שיצאה אליו הייתה הודעת ספק."""
    sup = next((x for x in db.q("SELECT * FROM suppliers") if normalize_phone(x["phone"]) == phone), None)
    if not sup:
        return None
    is_customer = db.one("SELECT id FROM orders WHERE phone=? LIMIT 1", (phone,))
    if is_customer:
        last = db.one("SELECT kind FROM sends WHERE phone=? AND result IN ('sent','dry') ORDER BY id DESC LIMIT 1",
                      (phone,))
        if not last or not last["kind"].startswith("supplier:"):
            return None
    m = db.one("SELECT order_id FROM driver_msgs WHERE role='sup' AND driver_id=? AND type!='reply' "
               "ORDER BY id DESC LIMIT 1", (sup["id"],))
    if not m:
        m = db.one("SELECT id AS order_id FROM orders WHERE supplier=? AND status!='closed' ORDER BY id DESC LIMIT 1",
                   (sup["id"],))
    return {"sup": sup, "order_id": m["order_id"] if m else None}


async def handle_incoming(phone: str, sender_name: str, text: str, wa_id: str = "") -> None:
    t = _supplier_reply_target(phone)
    if t:
        sup, oid = t["sup"], t["order_id"]
        db.run("INSERT INTO driver_msgs(order_id, role, type, driver_id, driver_name, ts, text, result) "
               "VALUES(?,?,?,?,?,?,?,?)", (oid, "sup", "reply", sup["id"], sup["name"], time.time(), text, "in"))
        if oid:
            db.update_order(oid, sup_new=1)
        db.event("ti-building-warehouse", f"עדכון מ{sup['name']}" + (f" על משלוח #{oid}" if oid else "") + f": {text[:80]}")
        return

    p = _pending.pop(phone, None)
    if p:                                   # הגיעה עוד הודעה אחרי ברכה - מטפלים בהכל יחד
        p["task"].cancel()
        text, wa_id = p["text"] + "\n" + text, wa_id or p["wa_id"]
    if is_greeting(text) and not _talked_recently(phone):
        _wait_for_more(phone, sender_name, text, wa_id)
        return

    c = db.convo(phone)
    if not in_package_convo(phone, c):
        if c["mode"] == "human" and not c["pkg_check"]:
            # עונים לו מהטלפון והוא לא לקוח משלוחים: נכנס רק אם ההודעה על משלוח, והבוט שותק
            r = await asyncio.to_thread(brain.relevance, db.history(phone), text)
            if r["verdict"] != "package":
                return
            db.upsert_customer(phone, sender_name)
            db.add_message(phone, "in", text, wa_id)
            await respond(phone, text)
            return
        if c["pkg_check"]:
            # כבר מחכה להחלטה של הפקידה - שומרים ומחכים, בלי לענות
            db.upsert_customer(phone, sender_name)
            db.add_message(phone, "in", text, wa_id)
            db.update_convo(phone, question=((c["question"] or "") + "\n" + text)[-300:])
            return
        r = await asyncio.to_thread(brain.relevance, db.history(phone), text)
        if r["verdict"] == "greeting":
            _wait_for_more(phone, sender_name, text, wa_id)
            return
        if r["verdict"] == "troll":
            # עונים בקו המקצועי רק למי שכבר דיבר עם הבוט. אחרת זה כנראה חבר שצוחק עם הבעלים
            if c["greeted"] and time.time() - c["greeted"] < 3600 and db.kv_get("bot_off") != "1":
                await gate.send(phone, brain.PRO_LINE, "troll")
            return
        if r["verdict"] == "unrelated":
            # לא קשור למשלוחים: הבוט לא עונה ולא שומר את התוכן. הבעלים עונה בוואטסאפ בעצמו
            db.run("INSERT INTO sends(ts, phone, kind, result, detail) VALUES(?,?,?,?,?)",
                   (time.time(), phone, "incoming", "unrelated", ""))
            return
        if r["verdict"] == "unsure":
            db.upsert_customer(phone, sender_name)
            db.add_message(phone, "in", text, wa_id)
            db.update_convo(phone, pkg_check=1, pkg_since=time.time(), pkg_reason=r["reason"][:200],
                            question=text[:300], waiting_since=time.time())
            db.event("ti-help", f"לא ברור אם {customer_name(phone)} רוצה משלוח · מחכה להחלטה שלך")
            return

    db.upsert_customer(phone, sender_name)
    db.add_message(phone, "in", text, wa_id)
    await respond(phone, text)


PKG_WINDOW = 24 * 3600


def in_package_convo(phone: str, c: Dict[str, Any]) -> bool:
    """האם האדם הזה כבר בשיחה על משלוח, ואז אין צורך לסנן."""
    now = time.time()
    if c["mode"] == "human" and not _is_customer(phone):
        return False   # עונים לו מהטלפון אבל הוא לא לקוח משלוחים - ממשיכים לסנן
    if c["mode"] == "human" or c["awaiting_feedback"] or c["needs_reply"] or c["unhappy"]:
        return True
    if c["pkg_ok"] and now - c["pkg_ok"] < PKG_WINDOW:
        return True
    if db.one("SELECT id FROM orders WHERE phone=? AND (status!='closed' OR closed_at>?) LIMIT 1",
              (phone, now - 2 * 86400)):
        return True
    if db.one("SELECT id FROM messages WHERE phone=? AND who IN ('bot','clerk') AND ts>? LIMIT 1",
              (phone, now - PKG_WINDOW)):
        return True
    return bool(db.one("SELECT token FROM form_tokens WHERE phone=? AND created_at>? LIMIT 1",
                       (phone, now - PKG_WINDOW)))


async def respond(phone: str, text: str) -> None:
    """הטיפול הרגיל בהודעה של לקוח משלוחים (ההודעה כבר שמורה בהיסטוריה)."""
    c = db.convo(phone)

    # הבוט כבוי מהמסך, או שהפקידה מנהלת את השיחה - הבוט שותק וההודעה מחכה לפקידה
    if c["mode"] == "human" or db.kv_get("bot_off") == "1":
        db.update_convo(phone, needs_reply=1, waiting_since=c["waiting_since"] or time.time(), question=text[:300])
        return

    # מחכים לתשובה על שביעות רצון
    if c["awaiting_feedback"]:
        order_id = c["awaiting_feedback"]
        fb = await asyncio.to_thread(brain.feedback, text)
        if fb["verdict"] in ("happy", "unhappy"):
            db.update_convo(phone, awaiting_feedback=None)
            db.update_order(order_id, feedback=fb["verdict"])
            if fb["verdict"] == "happy":
                db.event("ti-mood-happy", f"{customer_name(phone)} מרוצה ממשלוח #{order_id}")
                await say(phone, "איזה כיף לשמוע, תודה רבה! 🙏", "feedback")
            else:
                note = fb.get("note") or text[:200]
                db.update_convo(phone, needs_reply=1, waiting_since=time.time(), question=text[:300],
                                unhappy=1, unhappy_note=note)
                db.complaint(phone, note, "feedback", order_id)
                db.event("ti-mood-sad", f"{customer_name(phone)} לא מרוצה ממשלוח #{order_id}: {note}")
                await say(phone, "מצטערת לשמוע 😔 מעבירה לנציגה שתחזור אלייך בהקדם.", "feedback")
            return
        db.update_convo(phone, awaiting_feedback=None)

    hist = db.history(phone)[:-1]  # בלי ההודעה הנוכחית, היא נשלחת בנפרד
    d = await asyncio.to_thread(brain.decide, hist, text, order_context(phone))
    reply = d["reply"].strip()

    if d["intent"] == "new_order":
        reply += f"\n\n👇 הטופס להזמנת משלוח:\n{form_link(phone)}"
        db.event("ti-forms", f"נשלח טופס הזמנה ל{customer_name(phone)}")
    elif d["intent"] in ("order_question", "human"):
        fields = dict(needs_reply=1, waiting_since=c["waiting_since"] or time.time(), question=d["summary"] or text[:300])
        if d["sentiment"] == "negative":
            fields.update(unhappy=1, unhappy_note=d["summary"] or text[:200])
            last = db.one("SELECT id FROM orders WHERE phone=? ORDER BY id DESC LIMIT 1", (phone,))
            db.complaint(phone, d["summary"] or text[:200], "chat", last["id"] if last else None)
        db.update_convo(phone, **fields)
        db.event("ti-message-question", f"{customer_name(phone)}: {d['summary'] or text[:80]} · הבוט העביר אלייך")

    await say(phone, reply, f"bot:{d['intent']}")


# ---------------------------------------------------------------- order form (public)

@app.get("/f/{token}", response_class=HTMLResponse)
async def form_page(token: str):
    t = db.one("SELECT * FROM form_tokens WHERE token=?", (token,))
    if not t:
        return HTMLResponse("<h3 dir=rtl style='font-family:sans-serif'>הקישור לא תקין</h3>", status_code=404)
    return FileResponse(STATIC / "form.html")


@app.get("/api/form/{token}")
async def form_info(token: str):
    t = db.one("SELECT * FROM form_tokens WHERE token=?", (token,))
    if not t:
        raise HTTPException(404)
    if t["order_id"]:
        return {"used": True, "order_id": t["order_id"]}
    last = db.one("SELECT * FROM orders WHERE phone=? ORDER BY id DESC LIMIT 1", (t["phone"],))
    prefill = {}
    if last:
        prefill = {k: last.get(k) or "" for k in
                   ("s_name", "s_phone", "s_street", "s_house", "s_apt", "s_city", "email")}
    return {"used": False, "prefill": prefill,
            "prices": {"regular": settings.PRICE_REGULAR, "oversize": settings.PRICE_OVERSIZE}}


IMG_EXT = (".jpg", ".jpeg", ".png", ".webp", ".heic", ".heif", ".gif")


def clean_phone(raw: str) -> str:
    """מספר ישראלי בכל צורת כתיבה (052-646-7447, +972 52..., 0526467447) -> 052-6467447. לא תקין -> ""."""
    n = normalize_phone(raw)
    if not n.startswith("972") or len(n) not in (11, 12):
        return ""
    return fmt_phone(n) if len(n) == 12 else "0" + n[3] + "-" + n[4:]
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


@app.post("/api/form/{token}")
async def form_submit(
    token: str,
    s_name: str = Form(...), s_phone: str = Form(...), s_street: str = Form(...), s_house: str = Form(...),
    s_apt: str = Form(""), s_city: str = Form(...),
    r_name: str = Form(...), r_phone: str = Form(...), r_street: str = Form(...), r_house: str = Form(...),
    r_apt: str = Form(""), r_city: str = Form(...),
    size: str = Form(...), payer: str = Form(...), pay: str = Form(...), email: str = Form(...),
    photo: UploadFile = File(...),
):
    t = db.one("SELECT * FROM form_tokens WHERE token=?", (token,))
    if not t:
        raise HTTPException(404)
    if t["order_id"]:
        return JSONResponse({"error": "הטופס הזה כבר נשלח", "order_id": t["order_id"]}, status_code=409)

    errors = []
    vals = {k: v.strip() for k, v in dict(s_name=s_name, s_phone=s_phone, s_street=s_street, s_house=s_house,
            s_apt=s_apt, s_city=s_city, r_name=r_name, r_phone=r_phone, r_street=r_street, r_house=r_house,
            r_apt=r_apt, r_city=r_city, email=email).items()}
    for k in ("s_name", "s_street", "s_house", "s_city", "r_name", "r_street", "r_house", "r_city"):
        if not vals[k]:
            errors.append(k)
    for k in ("s_phone", "r_phone"):
        vals[k] = clean_phone(vals[k])
        if not vals[k]:
            errors.append(k)
    if not EMAIL_RE.match(vals["email"]):
        errors.append("email")
    if size not in ("regular", "oversize"):
        errors.append("size")
    if payer not in ("sender", "recipient"):
        errors.append("payer")
    if pay not in PAY_NAMES:
        errors.append("pay")
    ext = Path(photo.filename or "").suffix.lower()
    if ext not in IMG_EXT:   # יש טלפונים ששולחים קובץ בלי סיומת - לוקחים אותה מסוג הקובץ
        ext = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp", "image/heic": ".heic",
               "image/heif": ".heif", "image/gif": ".gif"}.get(photo.content_type or "", "")
    if (photo.content_type or "image").split("/")[0] != "image" or ext not in IMG_EXT:
        errors.append("photo")
    data = await photo.read()
    if not data or len(data) > 25 * 1024 * 1024:
        errors.append("photo")
    if errors:
        return JSONResponse({"error": "יש שדות חסרים או לא תקינים", "fields": sorted(set(errors))}, status_code=422)

    fname = f"{uuid.uuid4().hex}{ext}"
    (UPLOADS / fname).write_bytes(data)
    price = settings.PRICE_REGULAR if size == "regular" else settings.PRICE_OVERSIZE
    now = time.time()
    order_id = db.run(
        """INSERT INTO orders(phone, created_at, updated_at, status, s_name, s_phone, s_street, s_house, s_apt, s_city,
           r_name, r_phone, r_street, r_house, r_apt, r_city, size, price, payer, pay, email, photo)
           VALUES(?,?,?,'new',?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (t["phone"], now, now, vals["s_name"], vals["s_phone"], vals["s_street"], vals["s_house"], vals["s_apt"],
         vals["s_city"], vals["r_name"], vals["r_phone"], vals["r_street"], vals["r_house"], vals["r_apt"],
         vals["r_city"], size, price, payer, pay, vals["email"], fname))
    db.run("UPDATE form_tokens SET order_id=? WHERE token=?", (order_id, token))
    db.upsert_customer(t["phone"], vals["s_name"])
    db.event("ti-inbox", f"פנייה חדשה #{order_id} מ{vals['s_name']} · {PAY_NAMES[pay]}")

    if pay == "cash":
        payline = ("התשלום במזומן לשליח באיסוף." if payer == "sender"
                   else "התשלום במזומן אצל המקבל, בזמן המסירה.")
    else:
        payline = f"נציגה תשלח קישור לתשלום ב{PAY_NAMES[pay]} בהקדם."
    first = vals["s_name"].split()[0]
    await say(t["phone"], f"תודה {first}! קיבלנו את ההזמנה ✅\nמספר פנייה: #{order_id}\nמחיר: {price} ₪\n{payline}\n"
                          f"נעדכן אותך ברגע שהמשלוח יצא לדרך.", "order_received", delay=False)
    return {"ok": True, "order_id": order_id, "price": price}


# ---------------------------------------------------------------- clerk app (protected)

@app.get("/")
async def root():
    return RedirectResponse("/app")


@app.get("/app", response_class=HTMLResponse)
async def clerk_page(_: str = Depends(clerk_auth)):
    return FileResponse(STATIC / "clerk.html")


@app.get("/api/photo/{name}")
async def photo_file(name: str, _: str = Depends(clerk_auth)):
    p = (UPLOADS / Path(name).name)
    if not p.exists():
        raise HTTPException(404)
    return FileResponse(p)


def _order_out(o: Dict[str, Any], prof: Dict[str, Dict[str, Any]], sent: Dict[int, list]) -> Dict[str, Any]:
    return {
        "id": o["id"], "t": o["created_at"] * 1000, "status": o["status"], "phone": o["phone"],
        "phone_fmt": fmt_phone(o["phone"]),
        "paid": bool(o["paid"]), "cashOk": bool(o["cash_ok"]),
        "size": "רגילה" if o["size"] == "regular" else "חריגה", "price": o["price"],
        "payer": "מוען" if o["payer"] == "sender" else "נמען", "pay": o["pay"], "email": o["email"],
        "tracking": o["tracking"], "pick": o["pick_driver"], "drop": o["drop_driver"],
        "sup": o["supplier"], "sup_new": bool(o["sup_new"]), "feedback": o["feedback"],
        "photo": f"/api/photo/{o['photo']}" if o["photo"] else None,
        "s": {"name": o["s_name"], "phone": o["s_phone"], "addr": addr(o, "s"), "city": o["s_city"]},
        "r": {"name": o["r_name"], "phone": o["r_phone"], "addr": addr(o, "r"), "city": o["r_city"]},
        "prof": prof.get(o["phone"], {"orders": 1, "since": ""}),
        "sent": sent.get(o["id"], []),
    }


def _today_start() -> float:
    now = datetime.now(IL_TZ)
    return now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()


@app.get("/api/state")
async def state(_: str = Depends(clerk_auth)):
    week_ago = time.time() - 7 * 86400
    orders = db.q("SELECT * FROM orders WHERE status!='closed' OR closed_at>? ORDER BY id DESC LIMIT 300", (week_ago,))
    phones = sorted({o["phone"] for o in orders})
    prof = {}
    for p in phones:
        r = db.one("SELECT COUNT(*) AS n, MIN(created_at) AS since FROM orders WHERE phone=?", (p,))
        prof[p] = {"orders": r["n"], "since": datetime.fromtimestamp(r["since"], IL_TZ).strftime("%d/%m/%Y")}
    sent: Dict[int, list] = {}
    if orders:
        ids = tuple(o["id"] for o in orders)
        for m in db.q(f"SELECT * FROM driver_msgs WHERE order_id IN ({','.join('?' * len(ids))}) ORDER BY id", ids):
            sent.setdefault(m["order_id"], []).append(
                {"t": m["ts"] * 1000, "role": m["role"], "type": m["type"], "to": m["driver_name"], "result": m["result"],
                 "text": m["text"] if m["type"] == "reply" else ""})

    convos = db.q("SELECT * FROM convos WHERE needs_reply=1 OR unhappy=1 OR pkg_check=1 "
                  "OR (mode='human' AND phone IN (SELECT phone FROM customers))")
    chat_phones = set(phones) | {c["phone"] for c in convos}
    chats = {p: [[m["who"], m["text"], m["ts"] * 1000] for m in db.history(p, 40)] for p in chat_phones}
    names = {p: customer_name(p) for p in chat_phones}

    ts = _today_start()
    stats = {
        "orders_today": db.one("SELECT COUNT(*) n FROM orders WHERE created_at>=?", (ts,))["n"],
        "opened": db.one("SELECT COUNT(*) n FROM orders WHERE opened_at>=?", (ts,))["n"],
        "delivered": db.one("SELECT COUNT(*) n FROM orders WHERE delivered_at>=?", (ts,))["n"],
        "closed": db.one("SELECT COUNT(*) n FROM orders WHERE closed_at>=?", (ts,))["n"],
        "answered": db.one("SELECT COUNT(*) n FROM messages WHERE who='clerk' AND ts>=?", (ts,))["n"],
    }
    blocked_today = db.one("SELECT COUNT(*) n FROM sends WHERE result='blocked' AND ts>=?", (ts,))["n"]
    return {
        "now": time.time() * 1000,
        "sys": {
            "dry_run": settings.DRY_RUN,
            "allowed": [fmt_phone(p) for p in sorted(settings.ALLOWED_NUMBERS)],
            "green_state": db.kv_get("green_state") or "unknown",
            "paused": gate.is_paused(), "paused_reason": db.kv_get("paused_reason") or "",
            "blocked_today": blocked_today, "bot_off": db.kv_get("bot_off") == "1", "review_url": bool(settings.GOOGLE_REVIEW_URL),
        },
        "orders": [_order_out(o, prof, sent) for o in orders],
        "convos": [{
            "phone": c["phone"], "phone_fmt": fmt_phone(c["phone"]), "name": names.get(c["phone"]),
            "mode": c["mode"], "needs_reply": bool(c["needs_reply"]), "since": (c["waiting_since"] or 0) * 1000,
            "question": c["question"] or "", "unhappy": bool(c["unhappy"]), "note": c["unhappy_note"] or "",
            "pkg_check": bool(c["pkg_check"]), "pkg_reason": c["pkg_reason"] or "",
            "pkg_since": (c["pkg_since"] or 0) * 1000, "by_phone": bool(c["by_phone"]),
        } for c in convos],
        "chats": chats, "names": names,
        "drivers": db.q("SELECT * FROM drivers ORDER BY id"),
        "suppliers": db.q("SELECT * FROM suppliers ORDER BY id"),
        "events": [[e["ts"] * 1000, e["icon"], e["text"]] for e in db.q("SELECT * FROM events ORDER BY id DESC LIMIT 12")],
        "stats": stats,
    }


def _get_order(order_id: int) -> Dict[str, Any]:
    o = db.one("SELECT * FROM orders WHERE id=?", (order_id,))
    if not o:
        raise HTTPException(404, "פנייה לא נמצאה")
    return o


class Val(BaseModel):
    value: bool


class Tracking(BaseModel):
    tracking: str


@app.post("/api/orders/{order_id}/open")
async def order_open(order_id: int, body: Tracking, _: str = Depends(clerk_auth)):
    o = _get_order(order_id)
    tr = body.tracking.strip()
    if not re.fullmatch(r"\d{3,}", tr):
        raise HTTPException(422, "מספר מעקב לא תקין")
    if not o["pick_driver"]:
        raise HTTPException(422, "קודם צריך לבחור נהג איסוף")
    db.update_order(order_id, status="open", tracking=tr, opened_at=time.time())
    db.event("ti-external-link", f"פנייה #{order_id} נפתחה בבלדר · מספר מעקב {tr}")
    res = await say(o["phone"], f"המשלוח שלך יצא לדרך 🚚\nמספר פנייה: #{order_id}\nמספר מעקב: {tr}", "tracking", delay=False)
    return {"ok": True, "send": res}


@app.post("/api/orders/{order_id}/paid")
async def order_paid(order_id: int, body: Val, _: str = Depends(clerk_auth)):
    _get_order(order_id)
    db.update_order(order_id, paid=int(body.value))
    if body.value:
        db.event("ti-credit-card", f"פנייה #{order_id} סומנה כשולמה")
    return {"ok": True}


@app.post("/api/orders/{order_id}/deliver")
async def order_deliver(order_id: int, _: str = Depends(clerk_auth)):
    o = _get_order(order_id)
    if o["status"] != "open":
        raise HTTPException(422, "אפשר לסמן כנמסר רק משלוח שבדרך")
    db.update_order(order_id, status="delivered", delivered_at=time.time())
    db.update_convo(o["phone"], awaiting_feedback=order_id)
    db.event("ti-truck-delivery", f"משלוח #{order_id} נמסר")
    text = f"המשלוח #{order_id} נמסר ליעדו 🎉\nהיית מרוצה מהשירות?"
    if settings.GOOGLE_REVIEW_URL:
        text += f"\nנשמח מאוד לביקורת קצרה בגוגל: {settings.GOOGLE_REVIEW_URL}"
    res = await say(o["phone"], text, "delivered", delay=False)
    return {"ok": True, "send": res}


@app.post("/api/orders/{order_id}/cash")
async def order_cash(order_id: int, body: Val, _: str = Depends(clerk_auth)):
    o = _get_order(order_id)
    db.update_order(order_id, cash_ok=int(body.value))
    if body.value:
        db.event("ti-cash", f"מזומן {o['price']} ₪ אושר · פנייה #{order_id}")
    return {"ok": True}


@app.post("/api/orders/{order_id}/close")
async def order_close(order_id: int, _: str = Depends(clerk_auth)):
    o = _get_order(order_id)
    if o["status"] != "delivered":
        raise HTTPException(422, "אי אפשר לסגור לפני שהמשלוח סומן כנמסר.")
    if o["pay"] == "cash" and not o["cash_ok"]:
        raise HTTPException(422, "אי אפשר לסגור פנייה במזומן לפני שאישרת שהמזומן התקבל ותקין.")
    db.update_order(order_id, status="closed", closed_at=time.time())
    db.event("ti-circle-check", f"פנייה #{order_id} נסגרה")
    return {"ok": True}


class DriverSet(BaseModel):
    role: str
    driver_id: Optional[int] = None


@app.post("/api/orders/{order_id}/driver")
async def order_driver(order_id: int, body: DriverSet, _: str = Depends(clerk_auth)):
    _get_order(order_id)
    if body.role not in ("pick", "drop"):
        raise HTTPException(422)
    col = "pick_driver" if body.role == "pick" else "drop_driver"
    if body.driver_id is not None and not db.one("SELECT id FROM drivers WHERE id=?", (body.driver_id,)):
        raise HTTPException(422, "נהג לא קיים")
    fields = {col: body.driver_id}
    if body.role == "drop" and body.driver_id:
        fields["supplier"] = None
    db.update_order(order_id, **fields)
    if body.driver_id:
        d = db.one("SELECT name FROM drivers WHERE id=?", (body.driver_id,))
        db.event("ti-steering-wheel", f"{d['name']} שובץ ל{'איסוף' if body.role == 'pick' else 'מסירה'} של משלוח #{order_id}")
    return {"ok": True}


class DriverMsg(BaseModel):
    role: str
    type: str
    text: str


@app.post("/api/orders/{order_id}/driver-msg")
async def order_driver_msg(order_id: int, body: DriverMsg, _: str = Depends(clerk_auth)):
    o = _get_order(order_id)
    if body.role not in ("pick", "drop") or body.type not in ("pickup", "drop", "cash", "other"):
        raise HTTPException(422)
    text = body.text.strip()
    if not text:
        raise HTTPException(422, "ההודעה ריקה")
    driver_id = o["pick_driver"] if body.role == "pick" else o["drop_driver"]
    d = db.one("SELECT * FROM drivers WHERE id=?", (driver_id,)) if driver_id else None
    if not d:
        raise HTTPException(422, "לא נבחר נהג")
    photo = str(UPLOADS / o["photo"]) if o["photo"] and body.type in ("pickup", "drop") else None
    res = await gate.send(d["phone"], text, f"driver:{body.type}", photo_path=photo)
    db.run("INSERT INTO driver_msgs(order_id, role, type, driver_id, driver_name, ts, text, result) VALUES(?,?,?,?,?,?,?,?)",
           (order_id, body.role, body.type, d["id"], d["name"], time.time(), text, res["result"]))
    if res["ok"]:
        db.event("ti-steering-wheel", f"נשלחה הודעה ל{d['name']} · משלוח #{order_id}")
    return {"ok": res["ok"], "send": res}


class SupplierSet(BaseModel):
    supplier_id: Optional[int] = None


@app.post("/api/orders/{order_id}/supplier")
async def order_supplier(order_id: int, body: SupplierSet, _: str = Depends(clerk_auth)):
    _get_order(order_id)
    sup = None
    if body.supplier_id is not None:
        sup = db.one("SELECT * FROM suppliers WHERE id=?", (body.supplier_id,))
        if not sup:
            raise HTTPException(422, "ספק לא קיים")
    fields: Dict[str, Any] = {"supplier": body.supplier_id}
    if sup:
        fields["drop_driver"] = None   # המסירה עוברת לספק במקום לנהג שלנו
    db.update_order(order_id, **fields)
    if sup:
        db.event("ti-building-warehouse", f"משלוח #{order_id} הועבר למסירה של {sup['name']}")
    return {"ok": True}


SUP_TYPES = ("handoff", "remind", "check", "other")


class SupplierMsg(BaseModel):
    type: str
    text: str
    channel: str = "wa"


@app.post("/api/orders/{order_id}/supplier-msg")
async def order_supplier_msg(order_id: int, body: SupplierMsg, _: str = Depends(clerk_auth)):
    o = _get_order(order_id)
    if body.type not in SUP_TYPES or body.channel not in ("wa", "mail"):
        raise HTTPException(422)
    text = body.text.strip()
    if not text:
        raise HTTPException(422, "ההודעה ריקה")
    sup = db.one("SELECT * FROM suppliers WHERE id=?", (o["supplier"],)) if o["supplier"] else None
    if not sup:
        raise HTTPException(422, "לא נבחר ספק")
    if body.channel == "mail":
        # המייל עצמו נפתח בתוכנת המייל של הפקידה, כאן רק רושמים שהוא נשלח
        if not sup["email"]:
            raise HTTPException(422, "לספק הזה אין כתובת מייל")
        res = {"ok": True, "result": "mail"}
    else:
        photo = str(UPLOADS / o["photo"]) if o["photo"] and body.type == "handoff" else None
        res = await gate.send(sup["phone"], text, f"supplier:{body.type}", photo_path=photo)
    db.run("INSERT INTO driver_msgs(order_id, role, type, driver_id, driver_name, ts, text, result) VALUES(?,?,?,?,?,?,?,?)",
           (order_id, "sup", body.type, sup["id"], sup["name"], time.time(), text, res["result"]))
    if res["ok"]:
        db.event("ti-building-warehouse",
                 f"{'נפתח מייל' if body.channel == 'mail' else 'נשלחה הודעה'} ל{sup['name']} · משלוח #{order_id}")
    return {"ok": res["ok"], "send": res}


@app.post("/api/orders/{order_id}/sup-seen")
async def order_sup_seen(order_id: int, _: str = Depends(clerk_auth)):
    _get_order(order_id)
    db.update_order(order_id, sup_new=0)
    return {"ok": True}


class Text(BaseModel):
    text: str


@app.post("/api/orders/{order_id}/customer-update")
async def order_customer_update(order_id: int, body: Text, _: str = Depends(clerk_auth)):
    """מעביר ללקוח עדכון (למשל ממה שהספק כתב). הבוט ממשיך לנהל את השיחה כרגיל."""
    o = _get_order(order_id)
    text = body.text.strip()
    if not text:
        raise HTTPException(422, "ההודעה ריקה")
    res = await say(o["phone"], text, "sup_update", delay=False)
    if res["ok"]:
        db.update_order(order_id, sup_new=0)
        db.event("ti-send", f"עדכון נשלח ללקוח · משלוח #{order_id}")
    return {"ok": res["ok"], "send": res}


@app.post("/api/convos/{phone}/take")
async def convo_take(phone: str, _: str = Depends(clerk_auth)):
    db.update_convo(normalize_phone(phone), mode="human")
    return {"ok": True}


@app.post("/api/convos/{phone}/release")
async def convo_release(phone: str, _: str = Depends(clerk_auth)):
    p = normalize_phone(phone)
    db.update_convo(p, mode="bot", needs_reply=0, waiting_since=None, question=None, by_phone=None)
    db.event("ti-message-check", f"השיחה עם {customer_name(p)} חזרה לבוט")
    return {"ok": True}


@app.post("/api/convos/{phone}/send")
async def convo_send(phone: str, body: Text, _: str = Depends(clerk_auth)):
    p = normalize_phone(phone)
    text = body.text.strip()
    if not text:
        raise HTTPException(422, "ההודעה ריקה")
    c = db.convo(p)
    db.update_convo(p, mode="human")
    res = await gate.send(p, text, "clerk")
    if res["ok"]:
        db.add_message(p, "clerk", text)
        if c["needs_reply"] and c["waiting_since"]:
            db.run("INSERT INTO responses(phone, ts, seconds) VALUES(?,?,?)",
                   (p, time.time(), time.time() - c["waiting_since"]))
        db.update_convo(p, needs_reply=0, waiting_since=None)
    return {"ok": res["ok"], "send": res}


@app.post("/api/convos/{phone}/pkg/{answer}")
async def convo_pkg(phone: str, answer: str, background: BackgroundTasks, _: str = Depends(clerk_auth)):
    """הפקידה מחליטה אם הודעה לא ברורה קשורה למשלוחים."""
    p = normalize_phone(phone)
    c = db.convo(p)
    if answer not in ("yes", "no"):
        raise HTTPException(404)
    if not c["pkg_check"]:
        return {"ok": True}
    if answer == "yes":
        db.update_convo(p, pkg_check=0, pkg_reason=None, pkg_ok=time.time(), question=None, waiting_since=None)
        last = db.one("SELECT text FROM messages WHERE phone=? AND who='in' ORDER BY id DESC LIMIT 1", (p,))
        db.event("ti-package", f"{customer_name(p)} סומן כלקוח משלוחים · הבוט עונה לו")
        if last:
            background.add_task(respond, p, last["text"])
    else:
        # לא קשור: מוחקים את מה שנשמר מההודעות האלה, והבעלים עונה בוואטסאפ בעצמו
        db.run("DELETE FROM messages WHERE phone=? AND who='in' AND ts>=?", (p, (c["pkg_since"] or 0) - 1))
        db.update_convo(p, pkg_check=0, pkg_reason=None, question=None, waiting_since=None)
        if not db.one("SELECT id FROM orders WHERE phone=? LIMIT 1", (p,)) and \
                not db.one("SELECT id FROM messages WHERE phone=? LIMIT 1", (p,)):
            db.run("DELETE FROM customers WHERE phone=?", (p,))
    return {"ok": True}


@app.post("/api/convos/{phone}/unhappy-done")
async def convo_unhappy_done(phone: str, _: str = Depends(clerk_auth)):
    db.update_convo(normalize_phone(phone), unhappy=0)
    db.complaints_done(normalize_phone(phone))
    return {"ok": True}


class DriverNew(BaseModel):
    name: str
    phone: str


@app.post("/api/drivers")
async def driver_add(body: DriverNew, _: str = Depends(clerk_auth)):
    name, phone = body.name.strip(), body.phone.strip().replace(" ", "")
    if not name or not re.fullmatch(r"05\d-?\d{7}", phone):
        raise HTTPException(422, "שם או טלפון לא תקינים")
    if "-" not in phone:
        phone = f"{phone[:3]}-{phone[3:]}"
    db.run("INSERT INTO drivers(name, phone, active) VALUES(?,?,1)", (name, phone))
    return {"ok": True}


class SupplierNew(BaseModel):
    name: str
    phone: str
    email: str = ""


EMAIL_OK = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


@app.post("/api/suppliers")
async def supplier_add(body: SupplierNew, _: str = Depends(clerk_auth)):
    name, email = body.name.strip(), body.email.strip()
    if not name:
        raise HTTPException(422, "חסר שם")
    # כל צורת כתיבה: 052-646-7447, 0526467447, +972 52 646 7447, (03) 1234567 וכו'
    n = normalize_phone(body.phone)
    if not (n.startswith("972") and len(n) in (11, 12)) and not (body.phone.strip().startswith("+") and 8 <= len(n) <= 15):
        raise HTTPException(422, "מספר טלפון לא תקין")
    phone = fmt_phone(n) if n.startswith("972") and len(n) == 12 else (
        "0" + n[3] + "-" + n[4:] if n.startswith("972") else "+" + n)
    if email and not EMAIL_OK.match(email):
        raise HTTPException(422, "כתובת מייל לא תקינה")
    db.run("INSERT INTO suppliers(name, phone, email, active) VALUES(?,?,?,1)", (name, phone, email))
    db.event("ti-building-warehouse", f"נוסף ספק מסירה: {name}")
    return {"ok": True}


@app.post("/api/suppliers/{sup_id}/active")
async def supplier_active(sup_id: int, body: Val, _: str = Depends(clerk_auth)):
    db.run("UPDATE suppliers SET active=? WHERE id=?", (int(body.value), sup_id))
    return {"ok": True}


@app.delete("/api/suppliers/{sup_id}")
async def supplier_delete(sup_id: int, _: str = Depends(clerk_auth)):
    busy = db.one("SELECT COUNT(*) n FROM orders WHERE status!='closed' AND supplier=?", (sup_id,))["n"]
    if busy:
        raise HTTPException(422, "יש לספק הזה משלוחים פתוחים. אפשר לסמן אותו כלא פעיל.")
    db.run("DELETE FROM suppliers WHERE id=?", (sup_id,))
    return {"ok": True}


@app.post("/api/drivers/{driver_id}/active")
async def driver_active(driver_id: int, body: Val, _: str = Depends(clerk_auth)):
    db.run("UPDATE drivers SET active=? WHERE id=?", (int(body.value), driver_id))
    return {"ok": True}


@app.delete("/api/drivers/{driver_id}")
async def driver_delete(driver_id: int, _: str = Depends(clerk_auth)):
    busy = db.one("SELECT COUNT(*) n FROM orders WHERE status!='closed' AND (pick_driver=? OR drop_driver=?)",
                  (driver_id, driver_id))["n"]
    if busy:
        raise HTTPException(422, f"לנהג יש {busy} משלוחים פעילים. קודם צריך להעביר אותם לנהג אחר.")
    db.run("DELETE FROM drivers WHERE id=?", (driver_id,))
    return {"ok": True}


@app.post("/api/sending/resume")
async def sending_resume(_: str = Depends(clerk_auth)):
    state = await gate.check_and_protect()
    if state in gate.DANGER_STATES:
        raise HTTPException(422, f"גרין עדיין מדווח על מצב {state}. אי אפשר לחדש את השליחה.")
    db.kv_set("paused", "0")
    db.kv_set("paused_reason", "")
    db.event("ti-player-play", "השליחה חודשה")
    return {"ok": True}


@app.post("/api/bot/{onoff}")
async def bot_switch(onoff: str, _: str = Depends(clerk_auth)):
    if onoff not in ("on", "off"):
        raise HTTPException(404)
    db.kv_set("bot_off", "1" if onoff == "off" else "0")
    db.event("ti-robot-off" if onoff == "off" else "ti-robot",
             "הבוט כובה מהמסך - הודעות נכנסות מחכות לפקידה" if onoff == "off" else "הבוט הודלק מחדש")
    return {"ok": True}


app.include_router(manager.router)


@app.get("/health")
async def health():
    return {"ok": True, "dry_run": settings.DRY_RUN, "allowed_count": len(settings.ALLOWED_NUMBERS),
            "backup": backup.state["status"], "backup_last": backup.state["last_push"]}


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8100)
