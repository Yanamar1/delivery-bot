"""
שער השליחה - המקום היחיד במערכת שמדבר עם וואטסאפ.

כל הודעה יוצאת (תשובת בוט, הודעה לנהג, מספר מעקב, תשובת פקידה) עוברת כאן.
השער חוסם:
  1. כל מספר שלא נמצא ב-ALLOWED_NUMBERS
  2. כל שליחה כשהשליחה מושהית (למשל אחרי אזהרה מגרין)
  3. חריגה ממכסת הודעות לשעה / ליום
במצב DRY_RUN שום דבר לא נשלח - רק נרשם.
"""

import asyncio
import logging
import mimetypes
import random
import time
from pathlib import Path
from typing import Optional

import httpx

import db
from config import normalize_phone, settings

logger = logging.getLogger("gate")


def _green(method: str) -> str:
    return f"{settings.GREEN_API_URL}/waInstance{settings.GREEN_API_INSTANCE}/{method}/{settings.GREEN_API_TOKEN}"


# מזהי הודעות שהבוט עצמו שלח - כדי שבצ'אט עם עצמך הוא לא יענה לעצמו
SENT_IDS: dict = {}


def is_allowed(phone: str) -> bool:
    return normalize_phone(phone) in settings.ALLOWED_NUMBERS


def is_paused() -> bool:
    return db.kv_get("paused") == "1"


def _log(phone: str, kind: str, result: str, detail: str = "") -> None:
    db.run("INSERT INTO sends(ts, phone, kind, result, detail) VALUES(?,?,?,?,?)",
           (time.time(), phone, kind, result, detail[:300]))


def _count_sent(seconds: int) -> int:
    row = db.one("SELECT COUNT(*) AS n FROM sends WHERE result IN ('sent','dry') AND ts>?",
                 (time.time() - seconds,))
    return row["n"] if row else 0


def check(phone: str) -> Optional[str]:
    """מחזיר סיבת חסימה, או None אם מותר לשלוח."""
    p = normalize_phone(phone)
    if not p or p not in settings.ALLOWED_NUMBERS:
        return "not_allowed"
    if is_paused():
        return "paused"
    if _count_sent(3600) >= settings.MAX_SENDS_PER_HOUR:
        return "hour_limit"
    if _count_sent(86400) >= settings.MAX_SENDS_PER_DAY:
        return "day_limit"
    return None


REASONS = {
    "not_allowed": "המספר לא ברשימת המספרים המורשים (מצב בדיקה)",
    "paused": "השליחה מושהית",
    "hour_limit": "הגעת למכסת ההודעות לשעה",
    "day_limit": "הגעת למכסת ההודעות ליום",
}


async def send(phone: str, text: str, kind: str, human_delay: bool = False,
               photo_path: Optional[str] = None) -> dict:
    """שולח הודעת טקסט (ואופציונלית תמונה עם כיתוב). מחזיר {"ok", "result", "reason"}."""
    p = normalize_phone(phone)
    reason = check(p)
    if reason:
        _log(p, kind, "blocked", reason)
        db.event("ti-shield-x", f"הודעה נחסמה ({REASONS.get(reason, reason)}) · {kind}")
        logger.warning("BLOCKED send to %s (%s): %s", p, kind, reason)
        return {"ok": False, "result": "blocked", "reason": reason, "reason_text": REASONS.get(reason, reason)}

    if settings.DRY_RUN:
        _log(p, kind, "dry", text[:200])
        logger.info("DRY_RUN send to %s (%s): %s", p, kind, text[:80])
        return {"ok": True, "result": "dry"}

    if human_delay:
        await asyncio.sleep(random.uniform(2.0, 4.5))

    chat_id = f"{p}@c.us"
    try:
        async with httpx.AsyncClient(timeout=60) as client:
            if photo_path and Path(photo_path).exists():
                mime = mimetypes.guess_type(photo_path)[0] or "image/jpeg"
                with open(photo_path, "rb") as f:
                    r = await client.post(_green("sendFileByUpload"),
                                          data={"chatId": chat_id, "caption": text},
                                          files={"file": (Path(photo_path).name, f, mime)})
            else:
                r = await client.post(_green("sendMessage"), json={"chatId": chat_id, "message": text})
            r.raise_for_status()
        try:
            mid = r.json().get("idMessage")
            if mid:
                now = time.time()
                for k in [k for k, t in SENT_IDS.items() if now - t > 3600]:
                    SENT_IDS.pop(k, None)
                SENT_IDS[mid] = now
        except Exception:
            pass
        _log(p, kind, "sent", text[:200])
        return {"ok": True, "result": "sent"}
    except Exception as e:  # רשת / שגיאת גרין
        _log(p, kind, "error", str(e))
        logger.error("send failed to %s: %s", p, e)
        return {"ok": False, "result": "error", "reason": "error", "reason_text": "השליחה נכשלה"}


async def instance_state() -> str:
    """בודק את מצב החיבור בגרין (קריאה בלבד)."""
    if not settings.GREEN_API_INSTANCE or not settings.GREEN_API_TOKEN:
        return "not_configured"
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            r = await client.get(_green("getStateInstance"))
            r.raise_for_status()
            return r.json().get("stateInstance", "unknown")
    except Exception as e:
        logger.error("state check failed: %s", e)
        return "unreachable"


# מצבים שבהם וואטסאפ מגביל או חוסם את המספר - עוצרים הכל מיד
DANGER_STATES = {"yellowCard", "blocked"}


async def check_and_protect() -> str:
    state = await instance_state()
    prev = db.kv_get("green_state")
    db.kv_set("green_state", state)
    db.kv_set("green_state_at", str(time.time()))
    if state in DANGER_STATES and not is_paused():
        db.kv_set("paused", "1")
        db.kv_set("paused_reason", f"גרין דיווח על מצב {state} - וואטסאפ מגביל את המספר")
        db.event("ti-alert-octagon", f"השליחה נעצרה אוטומטית: גרין דיווח על מצב {state}")
        logger.error("DANGER state %s - sending paused", state)
    elif state != prev:
        db.event("ti-plug", f"מצב החיבור לוואטסאפ: {state}")
    return state
