"""Small SQL compatibility boundary for existing parameterized repositories."""
import os
import sqlite3


def postgres_enabled():
    return bool(os.environ.get("HIRED_DATABASE_URL"))


def managed_postgres():
    return postgres_enabled() and os.environ.get("HIRED_POSTGRES_MANAGED") == "1"


def set_scope(db, owner=None, username=None, token=None):
    if isinstance(db, PostgresConnection) and managed_postgres():
        db.execute("""SELECT set_config('hired.owner', ?, true),
            set_config('hired.username', ?, true), set_config('hired.token', ?, true)""",
            (str(int(owner)) if owner is not None else "", username or "", token or ""))


class Cursor:
    def __init__(self, cursor, lastrowid=None):
        self.cursor, self.lastrowid = cursor, lastrowid
        self.rowcount = cursor.rowcount

    def fetchone(self):
        return self.cursor.fetchone()

    def fetchall(self):
        return self.cursor.fetchall()


class PostgresConnection:
    def __init__(self):
        import psycopg
        self.connection = psycopg.connect(os.environ["HIRED_DATABASE_URL"], connect_timeout=5)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return self.connection.__exit__(*exc)

    def execute(self, sql, params=()):
        import psycopg
        query = sql.replace("?", "%s")
        # Only fixed repository queries use this adapter, never caller SQL.
        insert_id = query.startswith(("INSERT INTO users(", "INSERT INTO reports("))
        if insert_id:
            query += " RETURNING id"
        try:
            cursor = self.connection.execute(query, params)
        except psycopg.IntegrityError as exc:
            raise sqlite3.IntegrityError("Database constraint failed") from exc
        except psycopg.OperationalError as exc:
            raise sqlite3.OperationalError("Database temporarily unavailable") from exc
        return Cursor(cursor, cursor.fetchone()[0] if insert_id else None)



def set_report_owner(db, user_id):
    """Set the report owner for this transaction from a trusted app identity."""
    if isinstance(db, PostgresConnection):
        db.execute("SELECT set_config('hired.report_owner', ?, true)", (str(int(user_id)),))


def install_report_owner_policy(db):
    """Schema-owner rollout step. Use only after the restricted role is configured."""
    db.execute("SELECT pg_advisory_xact_lock(73419281)")
    db.execute("DROP POLICY IF EXISTS hired_report_owner ON reports")
    owner = "user_id = NULLIF(current_setting('hired.report_owner', true), '')::bigint"
    db.execute(f"CREATE POLICY hired_report_owner ON reports USING ({owner}) WITH CHECK ({owner})")
    db.execute("ALTER TABLE reports ENABLE ROW LEVEL SECURITY")


def initialize_postgres():
    with PostgresConnection() as db:
        if managed_postgres():
            db.execute("SELECT 1 FROM reports WHERE false")
            db.execute("SELECT id FROM reports WHERE false")
            return
        # Serializes concurrent startup schema creation across worker processes.
        db.execute("SELECT pg_advisory_xact_lock(73419281)")
        db.execute("""CREATE TABLE IF NOT EXISTS users (
            id BIGSERIAL PRIMARY KEY, username TEXT NOT NULL,
            password_salt BYTEA NOT NULL, password_hash BYTEA NOT NULL,
            credential_version INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL DEFAULT (CURRENT_TIMESTAMP::text))""")
        db.execute("CREATE UNIQUE INDEX IF NOT EXISTS users_username_ci ON users(lower(username))")
        db.execute("""CREATE TABLE IF NOT EXISTS reports (
            id BIGSERIAL PRIMARY KEY, user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            report TEXT NOT NULL DEFAULT '', roles_json TEXT NOT NULL DEFAULT '[]',
            created_at TEXT NOT NULL DEFAULT (CURRENT_TIMESTAMP::text),
            analysis_blob BYTEA, resume_blob BYTEA)""")
        db.execute("CREATE INDEX IF NOT EXISTS reports_by_user ON reports(user_id,id DESC)")
        db.execute("""CREATE TABLE IF NOT EXISTS sessions (
            token_hash TEXT PRIMARY KEY, user_id BIGINT REFERENCES users(id) ON DELETE CASCADE,
            payload BYTEA NOT NULL, expires DOUBLE PRECISION NOT NULL, version INTEGER NOT NULL DEFAULT 0)""")
        db.execute("CREATE INDEX IF NOT EXISTS sessions_expiry ON sessions(expires)")
