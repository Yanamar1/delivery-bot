"""
הגדרות בוט המשלוחים - הכל נטען ממשתני סביבה (קובץ .env).
"""

import os
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).parent
load_dotenv(BASE_DIR / ".env", override=True)


def _bool(name: str, default: bool) -> bool:
    v = os.getenv(name)
    if v is None or v.strip() == "":
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


def normalize_phone(raw: str) -> str:
    """ממיר מספר ישראלי לפורמט בינלאומי בלי סימנים: 0526467447 -> 972526467447."""
    digits = "".join(ch for ch in (raw or "") if ch.isdigit())
    if digits.startswith("972"):
        return digits
    if digits.startswith("0"):
        return "972" + digits[1:]
    return digits


class Settings:
    # Green API
    GREEN_API_URL: str = os.getenv("GREEN_API_URL", "https://api.green-api.com")
    GREEN_API_INSTANCE: str = os.getenv("GREEN_API_INSTANCE", "")
    GREEN_API_TOKEN: str = os.getenv("GREEN_API_TOKEN", "")
    # אם מוגדר - כל בקשה לכתובת הקבלה חייבת לשאת את הטוקן הזה (מוגדר גם בגרין)
    WEBHOOK_TOKEN: str = os.getenv("WEBHOOK_TOKEN", "")

    # Claude
    LLM_MODEL: str = os.getenv("BOT_LLM_MODEL", "claude-opus-5-5")

    # ===== שער הבטיחות =====
    # המספרים היחידים שהבוט מורשה לענות להם ולשלוח אליהם. כל מספר אחר נחסם.
    ALLOWED_NUMBERS = {
        normalize_phone(p) for p in os.getenv("ALLOWED_NUMBERS", "").split(",") if p.strip()
    }
    # מספר הוואטסאפ של הבוט עצמו. כשמוגדר: אפשר לבדוק את הבוט בצ'אט "הודעה לעצמי"
    SELF_CHAT_NUMBER: str = normalize_phone(os.getenv("SELF_CHAT_NUMBER", ""))
    # DRY_RUN=true: שום הודעה לא יוצאת לוואטסאפ, רק נרשמת. ברירת המחדל היא בטוחה.
    DRY_RUN: bool = _bool("DRY_RUN", True)
    MAX_SENDS_PER_HOUR: int = int(os.getenv("MAX_SENDS_PER_HOUR", "30"))
    MAX_SENDS_PER_DAY: int = int(os.getenv("MAX_SENDS_PER_DAY", "120"))
    STATE_CHECK_SECONDS: int = int(os.getenv("STATE_CHECK_SECONDS", "300"))

    # אתר ואבטחה
    PUBLIC_URL: str = os.getenv("PUBLIC_URL", "http://localhost:8100").rstrip("/")
    CLERK_USER: str = os.getenv("CLERK_USER", "admin")
    CLERK_PASSWORD: str = os.getenv("CLERK_PASSWORD", "")
    MANAGER_USER: str = os.getenv("MANAGER_USER", "manager")
    MANAGER_PASSWORD: str = os.getenv("MANAGER_PASSWORD", "")
    # לאן נשלח הסיכום היומי. ריק = לא נשלח. חייב להיות גם ברשימת המורשים כדי שהשער יעביר.
    MANAGER_PHONE: str = os.getenv("MANAGER_PHONE", "")
    DB_PATH: str = os.getenv("DB_PATH", str(BASE_DIR / "delivery.db"))
    UPLOAD_DIR: str = os.getenv("UPLOAD_DIR", str(BASE_DIR / "uploads"))

    # עסק
    BUSINESS_NAME: str = os.getenv("BUSINESS_NAME", "עולם המשלוחים")
    PRICE_REGULAR: int = int(os.getenv("PRICE_REGULAR", "120"))
    PRICE_OVERSIZE: int = int(os.getenv("PRICE_OVERSIZE", "240"))
    # קישור לביקורת בגוגל. ריק = לא שולחים קישור.
    GOOGLE_REVIEW_URL: str = os.getenv("GOOGLE_REVIEW_URL", "")


settings = Settings()
