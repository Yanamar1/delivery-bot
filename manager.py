"""
מסך המנהל: נתונים אמיתיים מתוך מסד הנתונים, תלונות, וסיכום יומי בוואטסאפ.
כניסה נפרדת מהפקידה (MANAGER_USER / MANAGER_PASSWORD).
"""

import asyncio
import logging
import secrets
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel

import db
import gate
from config import BASE_DIR, normalize_phone, settings

logger = logging.getLogger("manager")
router = APIRouter()

try:
    from zoneinfo import ZoneInfo
    TZ = ZoneInfo("Asia/Jerusalem")
except Exception:
    TZ = timezone(timedelta(hours=2))

PAY_NAMES = {"credit": "אשראי", "bit": "ביט", "bank": "העברה בנקאית", "cash": "מזומן"}
DAYS = ["ב׳", "ג׳", "ד׳", "ה׳", "ו׳", "ש׳", "א׳"]  # לפי weekday() של פייתון: שני=0

security = HTTPBasic(realm="manager")


def manager_auth(creds: HTTPBasicCredentials = Depends(security)) -> str:
    ok_user = secrets.compare_digest(creds.username, settings.MANAGER_USER)
    ok_pass = bool(settings.MANAGER_PASSWORD) and secrets.compare_digest(creds.password, settings.MANAGER_PASSWORD)
    if not (ok_user and ok_pass):
        raise HTTPException(status_code=401, detail="unauthorized", headers={"WWW-Authenticate": 'Basic realm="manager"'})
    return creds.username


# ---------------------------------------------------------------- helpers

def fmt_phone(p: str) -> str:
    n = normalize_phone(p)
    if n.startswith("972") and len(n) == 12:
        local = "0" + n[3:]
        return f"{local[:3]}-{local[3:]}"
    return p or ""


def name_of(phone: str) -> str:
    c = db.one("SELECT name FROM customers WHERE phone=?", (phone,))
    return (c or {}).get("name") or fmt_phone(phone)


def now_il() -> datetime:
    return datetime.now(TZ)


def day_start(d: datetime) -> datetime:
    return d.replace(hour=0, minute=0, second=0, microsecond=0)


def period_start(period: str) -> float:
    today = day_start(now_il())
    days = {"day": 0, "week": 6, "month": 29}[period]
    return (today - timedelta(days=days)).timestamp()


def minutes_text(sec: Optional[float]) -> Optional[str]:
    if sec is None:
        return None
    m = sec / 60
    if m < 60:
        return f"{max(1, round(m))} דק׳"
    h = m / 60
    if h < 48:
        return f"{h:.1f} שע׳"
    return f"{h / 24:.1f} ימים"


def ago(ts: float) -> str:
    m = (time.time() - ts) / 60
    if m < 60:
        return f"לפני {max(0, round(m))} דק׳"
    if m < 1440:
        return f"לפני {round(m / 60)} שע׳"
    return f"לפני {round(m / 1440)} ימים"


def avg(rows: List[Dict[str, Any]], key: str) -> Optional[float]:
    vals = [r[key] for r in rows if r.get(key) is not None and r[key] >= 0]
    return sum(vals) / len(vals) if vals else None


# ---------------------------------------------------------------- stats

def stats(period: str) -> Dict[str, Any]:
    start = period_start(period)
    orders = db.q("SELECT * FROM orders WHERE created_at>=?", (start,))
    ships = len(orders)
    revenue = sum(o["price"] or 0 for o in orders)
    oversize = sum(1 for o in orders if o["size"] == "oversize")

    # גרף
    now = now_il()
    series = []
    if period == "day":
        counts: Dict[int, int] = {}
        for o in orders:
            h = datetime.fromtimestamp(o["created_at"], TZ).hour
            counts[h] = counts.get(h, 0) + 1
        for h in range(7, 22):
            series.append({"x": f"{h}:00", "full": f"בשעה {h}:00", "v": counts.get(h, 0)})
    else:
        n = 7 if period == "week" else 30
        counts = {}
        for o in orders:
            k = datetime.fromtimestamp(o["created_at"], TZ).strftime("%Y-%m-%d")
            counts[k] = counts.get(k, 0) + 1
        for i in range(n - 1, -1, -1):
            d = day_start(now) - timedelta(days=i)
            wd = DAYS[d.weekday()]
            label = wd if period == "week" else (f"{d.day}/{d.month}" if i % 5 == 0 else "")
            series.append({"x": label, "full": f"יום {wd} {d.day}/{d.month}", "v": counts.get(d.strftime("%Y-%m-%d"), 0)})

    pay = []
    for k, nm in PAY_NAMES.items():
        s = sum(o["price"] or 0 for o in orders if o["pay"] == k)
        pay.append({"name": nm, "sum": s, "count": sum(1 for o in orders if o["pay"] == k)})

    cash = db.q("SELECT * FROM orders WHERE pay='cash' AND cash_ok=0 AND status IN ('open','delivered')")
    open_orders = db.q("SELECT status FROM orders WHERE status!='closed'")
    by_status = {s: sum(1 for o in open_orders if o["status"] == s) for s in ("new", "open", "delivered")}

    delivered = db.q("SELECT feedback FROM orders WHERE delivered_at>=?", (start,))
    happy = sum(1 for o in delivered if o["feedback"] == "happy")
    sad = sum(1 for o in delivered if o["feedback"] == "unhappy")

    opened = db.q("SELECT opened_at-created_at AS s FROM orders WHERE opened_at>=?", (start,))
    dlv = db.q("SELECT delivered_at-opened_at AS s FROM orders WHERE delivered_at>=? AND opened_at IS NOT NULL", (start,))
    resp = db.q("SELECT seconds AS s FROM responses WHERE ts>=?", (start,))

    # תלונות - 30 יום אחרונים, פתוחות קודם
    comps = db.q("SELECT * FROM complaints WHERE ts>=? ORDER BY (status='open') DESC, ts DESC LIMIT 40",
                 (period_start("month"),))
    complaints = [{
        "id": c["id"], "name": name_of(c["phone"]), "phone": fmt_phone(c["phone"]), "order_id": c["order_id"],
        "note": c["note"] or "", "ago": ago(c["ts"]), "status": c["status"],
        "source": "ענה שהוא לא מרוצה" if c["source"] == "feedback" else "זוהה מתוך השיחה",
    } for c in comps]

    alerts = []
    for c in db.q("SELECT * FROM convos WHERE needs_reply=1 AND waiting_since<?", (time.time() - 300,)):
        alerts.append({"ic": "ti-alert-triangle", "c": "red",
                       "t": f"{name_of(c['phone'])} מחכה לתשובה {ago(c['waiting_since']).replace('לפני ', '')}",
                       "s": c["question"] or ""})
    for o in cash:
        if o["status"] == "delivered" and o["delivered_at"] and o["delivered_at"] < time.time() - 2 * 3600:
            alerts.append({"ic": "ti-cash", "c": "amb", "t": f"מזומן {o['price']} ₪ בפנייה #{o['id']} לא אושר",
                           "s": f"נמסר {ago(o['delivered_at'])}"})
    for o in db.q("SELECT * FROM orders WHERE status!='closed' AND pay!='cash' AND paid=0 AND created_at<?",
                  (time.time() - 20 * 60,)):
        alerts.append({"ic": "ti-clock", "c": "amb", "t": f"פנייה #{o['id']} עוד לא שולמה",
                       "s": f"{PAY_NAMES.get(o['pay'], '')} · {o['s_name']} · {ago(o['created_at'])}"})

    work_days = sum(1 for d in series if d["v"]) if period != "day" else 1
    return {
        "period": period,
        "kpi": {
            "ships": ships, "ships_avg": round(ships / work_days) if work_days else 0,
            "revenue": revenue, "oversize": oversize,
            "cash_count": len(cash), "cash_sum": sum(o["price"] or 0 for o in cash),
            "cash_oldest": ago(min(o["created_at"] for o in cash)) if cash else "",
            "unhappy_open": sum(1 for c in complaints if c["status"] == "open"),
            "open_total": len(open_orders), "by_status": by_status,
        },
        "series": series, "pay": pay,
        "sat": {"happy": happy, "sad": sad, "none": len(delivered) - happy - sad, "delivered": len(delivered),
                "review_sent": len(delivered) if settings.GOOGLE_REVIEW_URL else 0,
                "review_on": bool(settings.GOOGLE_REVIEW_URL)},
        "times": {"to_open": minutes_text(avg(opened, "s")), "reply": minutes_text(avg(resp, "s")),
                  "to_deliver": minutes_text(avg(dlv, "s"))},
        "complaints": complaints, "alerts": alerts,
        "summary": {"text": summary_text(), "on": db.kv_get("summary_on") != "0",
                    "time": db.kv_get("summary_time") or "20:00",
                    "phone": fmt_phone(settings.MANAGER_PHONE) if settings.MANAGER_PHONE else "",
                    "last": db.kv_get("summary_last") or ""},
        "sys": {"dry_run": settings.DRY_RUN, "free_note": True},
    }


def summary_text() -> str:
    start = period_start("day")
    now = now_il()
    orders = db.q("SELECT * FROM orders WHERE created_at>=?", (start,))
    revenue = sum(o["price"] or 0 for o in orders)
    cash = db.q("SELECT price FROM orders WHERE pay='cash' AND cash_ok=0 AND status IN ('open','delivered')")
    open_n = db.one("SELECT COUNT(*) n FROM orders WHERE status!='closed'")["n"]
    delivered = db.one("SELECT COUNT(*) n FROM orders WHERE delivered_at>=?", (start,))["n"]
    comps = db.q("SELECT * FROM complaints WHERE status='open' ORDER BY ts DESC LIMIT 10")
    lines = [
        f"📦 סיכום יום – {settings.BUSINESS_NAME}",
        f"יום {DAYS[now.weekday()]}, {now.day}/{now.month}",
        "",
        f"הזמנות היום: {len(orders)}",
        f"נמסרו היום: {delivered}",
        f"הכנסות מהזמנות היום: {revenue:,} ₪",
        f"מזומן שעוד לא אושר: {len(cash)} ({sum(c['price'] or 0 for c in cash):,} ₪)",
        f"פניות שנשארו פתוחות: {open_n}",
        "",
        "⚠️ לקוחות לא מרוצים:",
    ]
    if comps:
        lines += [f"• {name_of(c['phone'])} {fmt_phone(c['phone'])} – {(c['note'] or '').split('.')[0]}" for c in comps]
    else:
        lines.append("אין 🎉")
    return "\n".join(lines)


async def send_summary(kind: str) -> Dict[str, Any]:
    if not settings.MANAGER_PHONE:
        return {"ok": False, "result": "blocked", "reason": "no_phone", "reason_text": "לא הוגדר מספר לסיכום"}
    return await gate.send(settings.MANAGER_PHONE, summary_text(), kind)


async def summary_loop() -> None:
    while True:
        try:
            if db.kv_get("summary_on") != "0":
                now = now_il()
                hh, mm = (db.kv_get("summary_time") or "20:00").split(":")
                today = now.strftime("%Y-%m-%d")
                due = now.replace(hour=int(hh), minute=int(mm), second=0, microsecond=0)
                # שולחים פעם ביום, ורק בשעתיים שאחרי השעה שנקבעה (אם השרת ישן - לא שולחים באמצע הלילה)
                if db.kv_get("summary_last") != today and due <= now < due + timedelta(hours=2):
                    db.kv_set("summary_last", today)
                    res = await send_summary("summary")
                    db.event("ti-report", "הסיכום היומי נשלח" if res["ok"] else
                             f"הסיכום היומי לא נשלח: {res.get('reason_text', '')}")
        except Exception as e:
            logger.error("summary loop error: %s", e)
        await asyncio.sleep(30)


# ---------------------------------------------------------------- routes

@router.get("/manager")
async def manager_page(_: str = Depends(manager_auth)):
    return FileResponse(BASE_DIR / "static" / "manager.html")


@router.get("/api/manager/stats")
async def manager_stats(period: str = "week", _: str = Depends(manager_auth)):
    if period not in ("day", "week", "month"):
        raise HTTPException(422)
    return stats(period)


class SummarySettings(BaseModel):
    on: bool
    time: str


@router.post("/api/manager/summary/settings")
async def summary_settings(body: SummarySettings, _: str = Depends(manager_auth)):
    try:
        hh, mm = body.time.split(":")
        assert 0 <= int(hh) < 24 and 0 <= int(mm) < 60
    except Exception:
        raise HTTPException(422, "שעה לא תקינה")
    db.kv_set("summary_on", "1" if body.on else "0")
    db.kv_set("summary_time", f"{int(hh):02d}:{int(mm):02d}")
    return {"ok": True}


@router.post("/api/manager/summary/send")
async def summary_send_now(_: str = Depends(manager_auth)):
    return {"send": await send_summary("summary_test")}


@router.post("/api/manager/complaints/{cid}/done")
async def complaint_done(cid: int, _: str = Depends(manager_auth)):
    c = db.one("SELECT * FROM complaints WHERE id=?", (cid,))
    if not c:
        raise HTTPException(404)
    db.run("UPDATE complaints SET status='done', done_at=? WHERE id=?", (time.time(), cid))
    if not db.one("SELECT id FROM complaints WHERE phone=? AND status='open'", (c["phone"],)):
        db.update_convo(c["phone"], unhappy=0)
    return {"ok": True}
