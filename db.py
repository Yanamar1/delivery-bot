"""
מסד הנתונים (SQLite): לקוחות, פניות, שיחות, נהגים, יומן פעילות וחסימות.
"""

import sqlite3
import threading
import time
from typing import Any, Dict, List, Optional

from config import settings

_lock = threading.RLock()
_conn: Optional[sqlite3.Connection] = None

SEED_DRIVERS = [
    ("אברהם בן חמו", "050-6885090"), ("אליה חנו", "052-6169932"),
    ("בן ישראל ארואס", "050-3111276"), ("גויתים בני הבתה", "050-5985079"),
    ("חנן חנניה ביטון", "050-9174470"), ("ליאור עמר", "054-4429550"),
    ("ניר בן עמי", "052-6460900"), ("ניר פטיטו", "052-4875758"),
    ("עמית גונן", "053-4554223"), ("פבל קבלניי", "053-9461868"),
    ("רואי משולם", "050-3330390"), ("רוזמט קוזייב", "053-5524575"),
    ("שמעון אלעזרא", "050-2400758"), ("מתן מתניה ביטון", "052-6467447"),
    ("נהוראי רחמים", "052-3399890"), ("ליעד הורביץ", "050-5700989"),
]

SCHEMA = """
CREATE TABLE IF NOT EXISTS customers(
  phone TEXT PRIMARY KEY, name TEXT, created_at REAL
);
CREATE TABLE IF NOT EXISTS orders(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  phone TEXT NOT NULL, created_at REAL, updated_at REAL,
  status TEXT NOT NULL DEFAULT 'new',
  s_name TEXT, s_phone TEXT, s_street TEXT, s_house TEXT, s_apt TEXT, s_city TEXT,
  r_name TEXT, r_phone TEXT, r_street TEXT, r_house TEXT, r_apt TEXT, r_city TEXT,
  size TEXT, price INTEGER, payer TEXT, pay TEXT, email TEXT, photo TEXT,
  paid INTEGER DEFAULT 0, cash_ok INTEGER DEFAULT 0, tracking TEXT,
  pick_driver INTEGER, drop_driver INTEGER, supplier INTEGER, sup_new INTEGER DEFAULT 0, feedback TEXT,
  opened_at REAL, delivered_at REAL, closed_at REAL
);
CREATE TABLE IF NOT EXISTS messages(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  phone TEXT, ts REAL, who TEXT, text TEXT, wa_id TEXT
);
CREATE INDEX IF NOT EXISTS idx_messages_phone ON messages(phone, id);
CREATE TABLE IF NOT EXISTS convos(
  phone TEXT PRIMARY KEY, mode TEXT DEFAULT 'bot',
  needs_reply INTEGER DEFAULT 0, waiting_since REAL, question TEXT,
  awaiting_feedback INTEGER, unhappy INTEGER DEFAULT 0, unhappy_note TEXT,
  pkg_check INTEGER DEFAULT 0, pkg_since REAL, pkg_reason TEXT, pkg_ok REAL,
  by_phone REAL, greeted REAL
);
CREATE TABLE IF NOT EXISTS drivers(
  id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, phone TEXT, active INTEGER DEFAULT 1
);
CREATE TABLE IF NOT EXISTS form_tokens(
  token TEXT PRIMARY KEY, phone TEXT, created_at REAL, order_id INTEGER
);
CREATE TABLE IF NOT EXISTS driver_msgs(
  id INTEGER PRIMARY KEY AUTOINCREMENT, order_id INTEGER, role TEXT, type TEXT,
  driver_id INTEGER, driver_name TEXT, ts REAL, text TEXT, result TEXT
);
CREATE TABLE IF NOT EXISTS events(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, icon TEXT, text TEXT
);
CREATE TABLE IF NOT EXISTS sends(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, phone TEXT, kind TEXT, result TEXT, detail TEXT
);
CREATE TABLE IF NOT EXISTS complaints(
  id INTEGER PRIMARY KEY AUTOINCREMENT, phone TEXT, order_id INTEGER, ts REAL, note TEXT,
  source TEXT, status TEXT DEFAULT 'open', done_at REAL
);
CREATE TABLE IF NOT EXISTS suppliers(
  id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, phone TEXT, email TEXT, active INTEGER DEFAULT 1
);
CREATE TABLE IF NOT EXISTS responses(
  id INTEGER PRIMARY KEY AUTOINCREMENT, phone TEXT, ts REAL, seconds REAL
);
CREATE TABLE IF NOT EXISTS kv(
  key TEXT PRIMARY KEY, value TEXT
);
"""


def conn() -> sqlite3.Connection:
    global _conn
    if _conn is None:
        _conn = sqlite3.connect(settings.DB_PATH, check_same_thread=False)
        _conn.row_factory = sqlite3.Row
        _conn.execute("PRAGMA journal_mode=WAL")
    return _conn


def init() -> None:
    with _lock:
        c = conn()
        c.executescript(SCHEMA)
        # עמודות שנוספו אחרי שהטבלה כבר נוצרה
        cols = {r[1] for r in c.execute("PRAGMA table_info(orders)").fetchall()}
        for col, typ in (("supplier", "INTEGER"), ("sup_new", "INTEGER DEFAULT 0")):
            if col not in cols:
                c.execute(f"ALTER TABLE orders ADD COLUMN {col} {typ}")
        cols = {r[1] for r in c.execute("PRAGMA table_info(convos)").fetchall()}
        for col, typ in (("pkg_check", "INTEGER DEFAULT 0"), ("pkg_since", "REAL"), ("pkg_reason", "TEXT"),
                         ("pkg_ok", "REAL"), ("by_phone", "REAL"), ("greeted", "REAL")):
            if col not in cols:
                c.execute(f"ALTER TABLE convos ADD COLUMN {col} {typ}")
        # מספרי פניות מתחילים מ-1001
        if c.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 0 and \
                c.execute("SELECT seq FROM sqlite_sequence WHERE name='orders'").fetchone() is None:
            c.execute("INSERT INTO sqlite_sequence(name, seq) VALUES('orders', 1000)")
        if c.execute("SELECT COUNT(*) FROM drivers").fetchone()[0] == 0 and kv_get("drivers_seeded") is None:
            c.executemany("INSERT INTO drivers(name, phone, active) VALUES(?,?,1)", SEED_DRIVERS)
            kv_set("drivers_seeded", "1")
        c.commit()


def q(sql: str, args: tuple = ()) -> List[Dict[str, Any]]:
    with _lock:
        return [dict(r) for r in conn().execute(sql, args).fetchall()]


def one(sql: str, args: tuple = ()) -> Optional[Dict[str, Any]]:
    rows = q(sql, args)
    return rows[0] if rows else None


def run(sql: str, args: tuple = ()) -> int:
    with _lock:
        cur = conn().execute(sql, args)
        conn().commit()
        return cur.lastrowid


def kv_get(key: str) -> Optional[str]:
    with _lock:
        r = conn().execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        return r[0] if r else None


def kv_set(key: str, value: str) -> None:
    with _lock:
        conn().execute("INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                       (key, value))
        conn().commit()


def event(icon: str, text: str) -> None:
    run("INSERT INTO events(ts, icon, text) VALUES(?,?,?)", (time.time(), icon, text))


def add_message(phone: str, who: str, text: str, wa_id: str = "") -> None:
    run("INSERT INTO messages(phone, ts, who, text, wa_id) VALUES(?,?,?,?,?)",
        (phone, time.time(), who, text, wa_id))


def history(phone: str, limit: int = 30) -> List[Dict[str, Any]]:
    rows = q("SELECT who, text, ts FROM messages WHERE phone=? ORDER BY id DESC LIMIT ?", (phone, limit))
    return list(reversed(rows))


def convo(phone: str) -> Dict[str, Any]:
    c = one("SELECT * FROM convos WHERE phone=?", (phone,))
    if c is None:
        run("INSERT OR IGNORE INTO convos(phone) VALUES(?)", (phone,))
        c = one("SELECT * FROM convos WHERE phone=?", (phone,))
    return c


def update_convo(phone: str, **fields: Any) -> None:
    convo(phone)
    cols = ", ".join(f"{k}=?" for k in fields)
    run(f"UPDATE convos SET {cols} WHERE phone=?", tuple(fields.values()) + (phone,))


def upsert_customer(phone: str, name: str) -> None:
    if one("SELECT phone FROM customers WHERE phone=?", (phone,)) is None:
        run("INSERT INTO customers(phone, name, created_at) VALUES(?,?,?)", (phone, name, time.time()))
    elif name:
        run("UPDATE customers SET name=? WHERE phone=? AND (name IS NULL OR name='')", (name, phone))


def update_order(order_id: int, **fields: Any) -> None:
    fields["updated_at"] = time.time()
    cols = ", ".join(f"{k}=?" for k in fields)
    run(f"UPDATE orders SET {cols} WHERE id=?", tuple(fields.values()) + (order_id,))


def complaint(phone: str, note: str, source: str, order_id: Optional[int] = None) -> None:
    """רושם לקוח לא מרוצה. אם כבר יש תלונה פתוחה מאותו לקוח - מעדכן אותה במקום לפתוח חדשה."""
    cur = one("SELECT id FROM complaints WHERE phone=? AND status='open' ORDER BY id DESC LIMIT 1", (phone,))
    if cur:
        run("UPDATE complaints SET note=?, ts=?, order_id=COALESCE(?, order_id) WHERE id=?",
            (note, time.time(), order_id, cur["id"]))
    else:
        run("INSERT INTO complaints(phone, order_id, ts, note, source) VALUES(?,?,?,?,?)",
            (phone, order_id, time.time(), note, source))


def complaints_done(phone: str) -> None:
    run("UPDATE complaints SET status='done', done_at=? WHERE phone=? AND status='open'", (time.time(), phone))
