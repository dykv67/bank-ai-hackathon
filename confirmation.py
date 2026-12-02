"""One-time authorization for a single immutable demo payment preview."""
import hashlib
import hmac
import secrets
import time
from threading import Lock, Timer

from fastapi import HTTPException

LIFETIME = 180
MAX_ATTEMPTS = 5
MAX_ISSUES = 3
RESEND_DELAY = 30
# One worker as in workflow.py. Restart invalidates all outstanding codes.
_secret = secrets.token_bytes(32)
_notifications = {}
_notification_lock = Lock()
UNAVAILABLE = "Код недействителен. Проверьте превью и запросите актуальный код."


def initialize(db):
    db.execute("""CREATE TABLE IF NOT EXISTS payment_challenges(
        version TEXT PRIMARY KEY REFERENCES drafts(version),
        challenge TEXT UNIQUE NOT NULL, session_id TEXT NOT NULL, client_id TEXT NOT NULL,
        account TEXT NOT NULL, snapshot_hash TEXT NOT NULL, digest TEXT NOT NULL,
        issued REAL NOT NULL, expires REAL NOT NULL, issues INTEGER NOT NULL,
        failed INTEGER NOT NULL DEFAULT 0, used INTEGER NOT NULL DEFAULT 0)""")
    db.execute("""CREATE TABLE IF NOT EXISTS payment_code_issues(
        challenge TEXT PRIMARY KEY, client_id TEXT NOT NULL, session_id TEXT NOT NULL,
        issued REAL NOT NULL)""")
    db.execute("CREATE INDEX IF NOT EXISTS payment_code_issue_time ON payment_code_issues(issued)")


def snapshot_hash(draft):
    return hashlib.sha256(draft["snapshot"].encode("utf-8")).hexdigest()


def digest(challenge, code):
    return hmac.digest(_secret, f"{challenge}:{code}".encode("ascii"), "sha256").hex()


def live_draft(db, session, version):
    return db.execute("""SELECT d.* FROM drafts d JOIN sessions s ON s.id=d.session_id
        WHERE d.version=? AND s.version=d.version AND s.id=? AND d.client_id=s.client_id
        AND d.account=s.account AND d.state='pending' AND d.expires>? AND s.expires>?
        AND EXISTS (SELECT 1 FROM control WHERE id=1 AND writes_paused=0)
        AND d.client_id=? AND d.account=?""",
        (version, session["id"], time.time(), time.time(), session["client_id"], session["account"])).fetchone()


def remove_delivery(challenge):
    entry = _notifications.pop(challenge, None)
    if entry:
        entry[3].cancel()


def expire_delivery(challenge):
    with _notification_lock:
        remove_delivery(challenge)


def memory_code(challenge, now):
    with _notification_lock:
        expired = [key for key, entry in _notifications.items() if entry[1] <= now]
        for key in expired:
            remove_delivery(key)
        entry = _notifications.get(challenge)
        return entry[0] if entry else None


def forget_invalid(db, session_id):
    """Prune deliveries on committed changes, including failures and context changes."""
    now = time.time()
    memory_code(None, now)
    with _notification_lock:
        candidates = [key for key, entry in _notifications.items() if entry[2] == session_id]
    if not candidates:
        return
    row = db.execute("""SELECT c.challenge FROM payment_challenges c
        JOIN sessions s ON s.id=c.session_id AND s.version=c.version
        JOIN drafts d ON d.version=c.version AND d.session_id=s.id
        WHERE s.id=? AND d.state='pending' AND c.used=0 AND c.failed<?
        AND min(s.expires,d.expires,c.expires)>? AND c.client_id=s.client_id AND c.account=s.account
        AND d.client_id=s.client_id AND d.account=s.account
        AND EXISTS(SELECT 1 FROM control WHERE id=1 AND writes_paused=0)""",
        (session_id, MAX_ATTEMPTS, now)).fetchone()
    live = row["challenge"] if row else None
    with _notification_lock:
        for key in candidates:
            if key != live:
                remove_delivery(key)


def issue(db, session, version, resend):
    now = time.time()
    memory_code(None, now)
    with db:
        db.execute("BEGIN IMMEDIATE")
        draft = live_draft(db, session, version)
        if not draft:
            raise HTTPException(409, "Превью недоступно для подтверждения. Запросите актуальное превью.")
        old = db.execute("SELECT * FROM payment_challenges WHERE version=?", (version,)).fetchone()
        if old:
            if old["used"] or old["failed"] >= MAX_ATTEMPTS:
                raise HTTPException(429, "Лимит попыток исчерпан. Подготовьте новое превью.")
            resend_after = old["issued"] + RESEND_DELAY
            if (not resend or now < resend_after) and memory_code(old["challenge"], now):
                return {"challenge": old["challenge"], "expires": old["expires"], "resend_after": resend_after}
            if not resend or now < resend_after:
                raise HTTPException(409, "Старый код недоступен. Запросите новый код после паузы повторной выдачи.")
            if old["issues"] >= MAX_ISSUES:
                raise HTTPException(429, "Лимит выдачи кодов исчерпан. Подготовьте новое превью.")
        db.execute("DELETE FROM payment_code_issues WHERE issued<=?", (now - LIFETIME,))
        too_many = db.execute("""SELECT count(*) FROM payment_code_issues
            WHERE client_id=? OR session_id=?""", (session["client_id"], session["id"])).fetchone()[0] >= 8
        if too_many:
            raise HTTPException(429, "Слишком много запросов кода. Повторите позже.")
        challenge = secrets.token_hex(16)
        code = f"{secrets.randbelow(1_000_000):06d}"
        expires = min(now + LIFETIME, draft["expires"], session["expires"])
        db.execute("""INSERT INTO payment_challenges
            (version,challenge,session_id,client_id,account,snapshot_hash,digest,issued,expires,issues)
            VALUES (?,?,?,?,?,?,?,?,?,1)
            ON CONFLICT(version) DO UPDATE SET challenge=excluded.challenge,digest=excluded.digest,
            issued=excluded.issued,expires=excluded.expires,issues=payment_challenges.issues+1""",
            (version, challenge, session["id"], session["client_id"], session["account"],
             snapshot_hash(draft), digest(challenge, code), now, expires))
        db.execute("INSERT INTO payment_code_issues VALUES(?,?,?,?)",
                   (challenge, session["client_id"], session["id"], now))
    with _notification_lock:
        if old:
            remove_delivery(old["challenge"])
        timer = Timer(max(0, expires - time.time()), expire_delivery, args=(challenge,))
        timer.daemon = True
        _notifications[challenge] = (code, expires, session["id"], timer)
        timer.start()
    return {"challenge": challenge, "expires": expires, "resend_after": now + RESEND_DELAY}


def active_code(db, session, version, challenge):
    draft = live_draft(db, session, version)
    if not draft:
        return None
    row = db.execute("""SELECT * FROM payment_challenges
        WHERE version=? AND challenge=? AND session_id=? AND client_id=? AND account=?
        AND snapshot_hash=? AND expires>? AND used=0 AND failed<?""",
        (version, challenge, session["id"], session["client_id"], session["account"],
         snapshot_hash(draft), time.time(), MAX_ATTEMPTS)).fetchone()
    if row and memory_code(challenge, time.time()) is not None:
        return row
    return None


def notification(db, session):
    memory_code(None, time.time())
    row = db.execute("SELECT challenge FROM payment_challenges WHERE version=?", (session["version"],)).fetchone()
    if row:
        challenge = row["challenge"]
        active = active_code(db, session, session["version"], challenge)
        code = memory_code(challenge, time.time())
        if active and code is not None:
            return {"notification": {"code": code, "expires": active["expires"]}}
    return {"notification": None}


def verify(db, session, version, challenge, code):
    """Check under a write transaction and retain failed attempts across resends."""
    with db:
        db.execute("BEGIN IMMEDIATE")
        row = active_code(db, session, version, challenge)
        if not row:
            return UNAVAILABLE
        if hmac.compare_digest(row["digest"], digest(challenge, code)):
            return None
        db.execute("UPDATE payment_challenges SET failed=failed+1 WHERE challenge=?", (challenge,))
        if row["failed"] + 1 == MAX_ATTEMPTS:
            return "Лимит попыток исчерпан. Подготовьте новое превью."
        return "Неверный код. Проверьте уведомление и введите код ещё раз."


def consume(db, draft, session, challenge, code):
    """Run after taking SQLite's write lock, before claiming the payment version."""
    row = active_code(db, session, draft["version"], challenge)
    if not row or not hmac.compare_digest(row["digest"], digest(challenge, code)):
        raise HTTPException(409, UNAVAILABLE)
    db.execute("UPDATE payment_challenges SET used=1 WHERE challenge=?", (challenge,))
