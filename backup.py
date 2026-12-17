"""
גיבוי קבוע למאגר פרטי בגיטהאב.

בשרת החינמי הדיסק נמחק בכל עדכון ובכל "שינה". לכן:
- בעלייה: מורידים את הגיבוי האחרון ומחזירים את המאגר והתמונות.
- כל דקה: אם משהו השתנה, שומרים עותק ודוחפים אותו (תמיד גרסה אחת בלבד).
- בכיבוי: שמירה אחרונה.
אם ההחזרה נכשלה - לא דוחפים כלום, כדי לא לדרוס גיבוי טוב במאגר ריק.
"""

import asyncio
import logging
import os
import shutil
import sqlite3
import subprocess
import tempfile
import time
from pathlib import Path

import db
from config import settings

logger = logging.getLogger("backup")

GITHUB_HOST_KEY = "github.com ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl"
REPO = os.getenv("BACKUP_REPO", "")
KEY = os.getenv("BACKUP_SSH_KEY", "")
BASE = Path(tempfile.gettempdir()) / "delivery-backup"
WORK = BASE / "repo"

state = {"status": "off", "last_push": None, "error": ""}
_can_push = False
_last_changes = -1
_last_uploads = -1


def enabled() -> bool:
    return bool(REPO and KEY)


def _env() -> dict:
    key_file = BASE / "key"
    hosts = BASE / "known_hosts"
    env = dict(os.environ)
    env["GIT_SSH_COMMAND"] = (
        f"ssh -i {key_file} -o IdentitiesOnly=yes -o UserKnownHostsFile={hosts} -o StrictHostKeyChecking=yes"
    )
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def _git(*args: str, cwd: Path = WORK) -> str:
    r = subprocess.run(["git", *args], cwd=str(cwd), env=_env(), capture_output=True, text=True, timeout=90)
    if r.returncode != 0:
        raise RuntimeError((r.stderr or r.stdout).strip()[-300:])
    return r.stdout.strip()


def restore() -> None:
    """נקרא לפני db.init(). מחזיר את הנתונים מהגיבוי האחרון."""
    global _can_push
    if not enabled():
        return
    try:
        BASE.mkdir(parents=True, exist_ok=True)
        key_file = BASE / "key"
        key_file.write_text(KEY.replace("\\n", "\n").strip() + "\n")
        key_file.chmod(0o600)
        (BASE / "known_hosts").write_text(GITHUB_HOST_KEY + "\n")
        shutil.rmtree(WORK, ignore_errors=True)
        _git("clone", "--depth", "1", REPO, str(WORK), cwd=BASE)
        _git("config", "user.name", "delivery-bot")
        _git("config", "user.email", "delivery-bot@users.noreply.github.com")
        snap = WORK / "delivery.db"
        if snap.exists():
            dbp = Path(settings.DB_PATH)
            for p in (dbp, Path(str(dbp) + "-wal"), Path(str(dbp) + "-shm")):
                p.unlink(missing_ok=True)
            shutil.copy2(snap, dbp)
            up = Path(settings.UPLOAD_DIR)
            up.mkdir(parents=True, exist_ok=True)
            src = WORK / "uploads"
            if src.is_dir():
                for f in src.iterdir():
                    if f.is_file():
                        shutil.copy2(f, up / f.name)
            state["status"] = "restored"
            logger.info("backup restored")
        else:
            state["status"] = "empty"
            logger.info("backup repo is empty - starting fresh")
        _can_push = True
    except Exception as e:
        state["status"] = "error"
        state["error"] = str(e)[:200]
        logger.error("backup restore failed - backups disabled: %s", e)


def _snapshot() -> bool:
    """שומר עותק ודוחף אם השתנה. מחזיר אמת אם נדחף."""
    tmp = WORK / "delivery.db.tmp"
    out = sqlite3.connect(str(tmp))
    with db._lock:
        db.conn().backup(out)
    out.close()
    os.replace(tmp, WORK / "delivery.db")

    dst = WORK / "uploads"
    dst.mkdir(exist_ok=True)
    up = Path(settings.UPLOAD_DIR)
    have = {f.name for f in up.iterdir() if f.is_file()} if up.is_dir() else set()
    for name in have:
        if not (dst / name).exists():
            shutil.copy2(up / name, dst / name)
    for f in dst.iterdir():
        if f.name not in have:
            f.unlink()

    _git("add", "-A")
    tree = _git("write-tree")
    try:
        if _git("rev-parse", "HEAD^{tree}") == tree:
            return False
    except RuntimeError:
        pass  # אין עדיין אף שמירה
    commit = _git("commit-tree", tree, "-m", time.strftime("גיבוי %Y-%m-%d %H:%M"))
    _git("reset", "--soft", commit)
    _git("push", "--force", "origin", "HEAD:refs/heads/main")
    return True


def _changed() -> bool:
    global _last_changes, _last_uploads
    ch = db.conn().total_changes
    up = Path(settings.UPLOAD_DIR)
    n = len(list(up.iterdir())) if up.is_dir() else 0
    if ch == _last_changes and n == _last_uploads:
        return False
    _last_changes, _last_uploads = ch, n
    return True


async def save_now() -> None:
    global _last_changes
    if not _can_push:
        return
    try:
        if await asyncio.to_thread(_snapshot):
            state["last_push"] = time.time()
            logger.info("backup pushed")
        state["status"] = "ok"
        state["error"] = ""
    except Exception as e:
        _last_changes = -1  # ננסה שוב בסיבוב הבא
        state["status"] = "push-error"
        state["error"] = str(e)[:200]
        logger.error("backup push failed: %s", e)


async def loop() -> None:
    while True:
        await asyncio.sleep(60)
        if _can_push and _changed():
            await save_now()
