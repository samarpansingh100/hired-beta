"""Local account storage with password-derived encryption for saved resumes."""

import hashlib
import hmac
import json
import os
import secrets
import sqlite3
from contextlib import contextmanager, nullcontext
from pathlib import Path

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from hired.database import postgres_enabled, PostgresConnection, initialize_postgres, managed_postgres, set_report_owner, set_scope


DATA_DIR = Path(os.environ["HIRED_DATA_DIR"]) if os.environ.get("HIRED_DATA_DIR") else Path(os.environ.get("LOCALAPPDATA", Path.home())) / "Hired"
DB_PATH = DATA_DIR / "hired.sqlite3"
MAX_REPORTS_PER_ACCOUNT = 100
MAX_SAVED_ANALYSES_PER_ACCOUNT = 20
MAX_SAVED_RESUME_BYTES = 15 * 1024 * 1024
_PASSWORD_LABEL = b"hired-account-password-v2"
_ENCRYPTION_LABEL = b"hired-account-data-key-v2"


@contextmanager
def _connect():
    if postgres_enabled():
        with PostgresConnection() as connection:
            yield connection
        return
    DATA_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    connection = sqlite3.connect(DB_PATH, timeout=10)
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA journal_mode = WAL")
    connection.execute("PRAGMA secure_delete = ON")
    try:
        with connection:
            yield connection
    finally:
        connection.close()


def initialize():
    if postgres_enabled():
        initialize_postgres()
        return
    with _connect() as db:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY,
                username TEXT NOT NULL UNIQUE COLLATE NOCASE,
                password_salt BLOB NOT NULL,
                password_hash BLOB NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS reports (
                id INTEGER PRIMARY KEY,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                report TEXT NOT NULL DEFAULT '',
                roles_json TEXT NOT NULL DEFAULT '[]',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS reports_by_user ON reports(user_id, id DESC);
        """)
        db.execute("BEGIN IMMEDIATE")
        _add_column(db, "users", "credential_version", "INTEGER NOT NULL DEFAULT 1")
        _add_column(db, "reports", "analysis_blob", "BLOB")
        _add_column(db, "reports", "resume_blob", "BLOB")
        db.execute("""CREATE TABLE IF NOT EXISTS sessions (
            token_hash TEXT PRIMARY KEY, user_id INTEGER REFERENCES users(id) ON DELETE CASCADE,
            payload BLOB NOT NULL, expires REAL NOT NULL, version INTEGER NOT NULL DEFAULT 0)""")
        db.execute("CREATE INDEX IF NOT EXISTS sessions_expiry ON sessions(expires)")


def _add_column(db, table, column, declaration):
    columns = {row[1] for row in db.execute(f"PRAGMA table_info({table})")}
    if column not in columns:
        db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {declaration}")


def _derive_secret(password, salt):
    # OWASP's lower-memory scrypt profile; the result never leaves process memory.
    return hashlib.scrypt(
        password.encode("utf-8"), salt=salt, n=2**14, r=8, p=5,
        maxmem=128 * 1024 * 1024, dklen=32,
    )


def _legacy_password_hash(password, salt):
    return hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2**14, r=8, p=1, dklen=32)


def is_valid_email(value):
    if not isinstance(value, str) or len(value) > 254 or value.count("@") != 1:
        return False
    local, domain = value.rsplit("@", 1)
    return bool(
        local and len(local) <= 64 and not local.startswith(".") and not local.endswith(".")
        and ".." not in local and "." in domain and len(domain) <= 253
        and all(part and len(part) <= 63 and not part.startswith("-") and not part.endswith("-")
                and all(ch.isalnum() or ch == "-" for ch in part) for part in domain.split("."))
        and all(ch.isalnum() or ch in ".!#$%&'*+/=?^_`{|}~-" for ch in local)
    )


def user_exists(username):
    """Return whether a local account already owns this email identifier."""
    if not isinstance(username, str):
        return False
    with _connect() as db:
        set_scope(db, username=username.strip())
        return db.execute(
            "SELECT 1 FROM users WHERE lower(username)=lower(?) LIMIT 1", (username.strip(),)
        ).fetchone() is not None


def create_user(username, password, *, return_key=False):
    if not isinstance(username, str):
        raise ValueError("Enter a valid email address.")
    username = username.strip()
    if not 3 <= len(username) <= 254:
        raise ValueError("Enter a valid email address.")
    if "@" in username and not is_valid_email(username):
        raise ValueError("Enter a valid email address.")
    if not isinstance(password, str) or not 12 <= len(password) <= 128:
        raise ValueError("Password must be 12–128 characters.")
    salt = secrets.token_bytes(16)
    derived = _derive_secret(password, salt)
    verifier = hmac.new(derived, _PASSWORD_LABEL, hashlib.sha256).digest()
    try:
        with _connect() as db:
            set_scope(db, username=username)
            cursor = db.execute(
                "INSERT INTO users(username,password_salt,password_hash,credential_version) VALUES(?,?,?,2)",
                (username.lower(), salt, verifier),
            )
            user_id = cursor.lastrowid
    except sqlite3.IntegrityError as exc:
        raise ValueError("An account with this email is already registered. Sign in instead.") from exc
    data_key = hmac.new(derived, _ENCRYPTION_LABEL, hashlib.sha256).digest()
    return (user_id, username.lower(), data_key) if return_key else (user_id, username.lower())


def authenticate(username, password):
    if not isinstance(username, str) or len(username) > 254 or not isinstance(password, str) or not 1 <= len(password) <= 128:
        return None
    username = username.strip()
    with _connect() as db:
        set_scope(db, username=username)
        row = db.execute(
            "SELECT id,username,password_salt,password_hash,credential_version FROM users WHERE lower(username)=lower(?)",
            (username,),
        ).fetchone()
    if not row:
        # Spend comparable time on unknown account names to reduce enumeration clues.
        _derive_secret(password, b"hired-unknown-account")
        return None
    if row[4] == 2:
        derived = _derive_secret(password, row[2])
        verifier = hmac.new(derived, _PASSWORD_LABEL, hashlib.sha256).digest()
        if not hmac.compare_digest(verifier, row[3]):
            return None
    else:
        if not hmac.compare_digest(_legacy_password_hash(password, row[2]), row[3]):
            return None
        derived = _derive_secret(password, row[2])
    data_key = hmac.new(derived, _ENCRYPTION_LABEL, hashlib.sha256).digest()
    return row[0], row[1], data_key


def encrypt_legacy_reports(user_id, key):
    """Re-encrypt older report-only records when their owner signs in."""
    with _connect() as db:
        set_report_owner(db, user_id)
        rows = db.execute(
            "SELECT id,report,roles_json FROM reports WHERE user_id=? AND analysis_blob IS NULL",
            (user_id,),
        ).fetchall()
        for report_id, report, roles_json in rows:
            payload = json.dumps(
                {"report": report, "roles": json.loads(roles_json), "findings": [], "live_jobs": None,
                 "filename": "", "content_type": "application/octet-stream"},
                ensure_ascii=False, separators=(",", ":"),
            ).encode("utf-8")
            prefix = f"hired:{user_id}:{report_id}:".encode("ascii")
            db.execute(
                "UPDATE reports SET report='',roles_json='[]',analysis_blob=? WHERE id=? AND user_id=?",
                (_encrypt(key, payload, prefix + b"analysis"), report_id, user_id),
            )
    if rows and not postgres_enabled():
        with _connect() as db:
            db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()


def _encrypt(key, payload, associated_data):
    nonce = secrets.token_bytes(12)
    return nonce + AESGCM(key).encrypt(nonce, payload, associated_data)


def _decrypt(key, payload, associated_data):
    if not payload or len(payload) < 29:
        raise ValueError("Saved data is incomplete. It may have been damaged.")
    return AESGCM(key).decrypt(payload[:12], payload[12:], associated_data)


def save_analysis(user_id, key, report, roles, findings, live_jobs, resume_data, filename, content_type, *, _db=None):
    if not key or not isinstance(key, bytes) or len(key) != 32:
        raise ValueError("Sign in again before saving this analysis.")
    if not isinstance(resume_data, bytes) or not resume_data or len(resume_data) > MAX_SAVED_RESUME_BYTES:
        raise ValueError("The resume could not be saved because it exceeds the storage limit.")
    if len(report.split()) > 149:
        raise ValueError("Report is too long to save.")
    content = {
        "report": report,
        "roles": roles,
        "findings": findings,
        "live_jobs": live_jobs,
        "filename": Path(filename).name[:200],
        "content_type": str(content_type)[:100],
    }
    analysis_json = json.dumps(content, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(analysis_json) > 300_000:
        raise ValueError("Analysis data is too large to save.")
    with (_connect() if _db is None else nullcontext(_db)) as db:
        set_report_owner(db, user_id)
        count = db.execute(
            "SELECT COUNT(*) FROM reports WHERE user_id=? AND resume_blob IS NOT NULL", (user_id,)
        ).fetchone()[0]
        if count >= MAX_SAVED_ANALYSES_PER_ACCOUNT:
            raise ValueError("Saved resume limit reached. Delete an old analysis first.")
        cursor = db.execute(
            "INSERT INTO reports(user_id,report,roles_json) VALUES(?,?,?)", (user_id, "", "[]")
        )
        report_id = cursor.lastrowid
        row_prefix = f"hired:{user_id}:{report_id}:".encode("ascii")
        db.execute(
            "UPDATE reports SET analysis_blob=?,resume_blob=? WHERE id=? AND user_id=?",
            (
                _encrypt(key, analysis_json, row_prefix + b"analysis"),
                _encrypt(key, resume_data, row_prefix + b"resume"),
                report_id, user_id,
            ),
        )
    return report_id


def save_report(user_id, report, roles, key=None):
    """Compatibility path for pre-existing local report records; new analyses use save_analysis."""
    if len(report.split()) > 149:
        raise ValueError("Report is too long to save.")
    roles_json = json.dumps(roles, ensure_ascii=False, separators=(",", ":"))
    if len(roles_json) > 100_000:
        raise ValueError("Report data is too large to save.")
    if key:
        if not isinstance(key, bytes) or len(key) != 32:
            raise ValueError("Invalid local encryption key.")
        content = json.dumps(
            {"report": report, "roles": roles, "findings": [], "live_jobs": None,
             "filename": "", "content_type": "application/octet-stream"},
            ensure_ascii=False, separators=(",", ":"),
        ).encode("utf-8")
        if len(content) > 300_000:
            raise ValueError("Report data is too large to save.")
        with _connect() as db:
            set_report_owner(db, user_id)
            count = db.execute("SELECT COUNT(*) FROM reports WHERE user_id=?", (user_id,)).fetchone()[0]
            if count >= MAX_REPORTS_PER_ACCOUNT:
                raise ValueError("Report limit reached. Delete an old saved report first.")
            cursor = db.execute("INSERT INTO reports(user_id,report,roles_json) VALUES(?,?,?)", (user_id, "", "[]"))
            report_id = cursor.lastrowid
            prefix = f"hired:{user_id}:{report_id}:".encode("ascii")
            db.execute("UPDATE reports SET analysis_blob=? WHERE id=? AND user_id=?",
                       (_encrypt(key, content, prefix + b"analysis"), report_id, user_id))
        return report_id
    with _connect() as db:
        set_report_owner(db, user_id)
        count = db.execute("SELECT COUNT(*) FROM reports WHERE user_id=?", (user_id,)).fetchone()[0]
        if count >= MAX_REPORTS_PER_ACCOUNT:
            raise ValueError("Report limit reached. Delete an old saved report first.")
        db.execute("INSERT INTO reports(user_id,report,roles_json) VALUES(?,?,?)", (user_id, report, roles_json))


def _report_from_row(row, user_id, key):
    report_id, plain_report, plain_roles, created_at, analysis_blob, resume_blob = row
    if analysis_blob:
        if not key:
            raise ValueError("Sign in again to decrypt this saved analysis.")
        prefix = f"hired:{user_id}:{report_id}:".encode("ascii")
        content = json.loads(_decrypt(key, analysis_blob, prefix + b"analysis").decode("utf-8"))
        return {
            "id": report_id,
            "report": content.get("report", ""),
            "roles": content.get("roles", []),
            "findings": content.get("findings", []),
            "live_jobs": content.get("live_jobs"),
            "filename": content.get("filename", "resume"),
            "content_type": content.get("content_type", "application/octet-stream"),
            "created_at": created_at,
            "has_resume": bool(resume_blob),
        }
    return {
        "id": report_id, "report": plain_report, "roles": json.loads(plain_roles),
        "findings": [], "live_jobs": None, "filename": "", "content_type": "application/octet-stream",
        "created_at": created_at, "has_resume": False,
    }


def list_reports(user_id, key=None):
    with _connect() as db:
        set_report_owner(db, user_id)
        rows = db.execute(
            "SELECT id,report,roles_json,created_at,analysis_blob,resume_blob FROM reports WHERE user_id=? ORDER BY id DESC",
            (user_id,),
        ).fetchall()
    return [_report_from_row(row, user_id, key) for row in rows]


def delete_report(user_id, report_id):
    with _connect() as db:
        set_report_owner(db, user_id)
        result = db.execute("DELETE FROM reports WHERE id=? AND user_id=?", (report_id, user_id))
        return result.rowcount == 1


def get_report(user_id, report_id, key=None):
    with _connect() as db:
        set_report_owner(db, user_id)
        row = db.execute(
            "SELECT id,report,roles_json,created_at,analysis_blob,resume_blob FROM reports WHERE id=? AND user_id=?",
            (report_id, user_id),
        ).fetchone()
    return _report_from_row(row, user_id, key) if row else None


def get_resume(user_id, report_id, key):
    item = get_report(user_id, report_id, key)
    if not item or not item["has_resume"]:
        return None
    with _connect() as db:
        set_report_owner(db, user_id)
        row = db.execute(
            "SELECT resume_blob FROM reports WHERE id=? AND user_id=?", (report_id, user_id)
        ).fetchone()
    if not row:
        return None
    prefix = f"hired:{user_id}:{report_id}:".encode("ascii")
    return _decrypt(key, row[0], prefix + b"resume"), item["filename"], item["content_type"]


def delete_user(user_id, password):
    if not isinstance(password, str) or not 1 <= len(password) <= 128:
        return False
    with _connect() as db:
        set_scope(db, owner=user_id)
        row = db.execute(
            "SELECT password_salt,password_hash,credential_version FROM users WHERE id=?", (user_id,)
        ).fetchone()
        if not row:
            return False
        if row[2] == 2:
            derived = _derive_secret(password, row[0])
            verifier = hmac.new(derived, _PASSWORD_LABEL, hashlib.sha256).digest()
        else:
            verifier = _legacy_password_hash(password, row[0])
        if not hmac.compare_digest(verifier, row[1]):
            return False
        db.execute("DELETE FROM users WHERE id=?", (user_id,))
        return True
