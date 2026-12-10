"""Shared fixed-window sign-in limits for the ASGI server."""
import hashlib
import time

from hired import storage

WINDOW_SECONDS = 60


def initialize():
    with storage._connect() as db:
        if storage.managed_postgres():
            db.execute("SELECT attempts FROM signin_limits WHERE false")
            return
        if storage.postgres_enabled():
            db.execute("SELECT pg_advisory_xact_lock(73419281)")
        db.execute("""CREATE TABLE IF NOT EXISTS signin_limits (
            bucket TEXT PRIMARY KEY, expires BIGINT NOT NULL, attempts INTEGER NOT NULL
        )""")
        db.execute("CREATE INDEX IF NOT EXISTS signin_limits_expiry ON signin_limits(expires)")


def admit(kind, identifier, limit):
    now = int(time.time())
    expires = now - now % WINDOW_SECONDS + WINDOW_SECONDS
    bucket = hashlib.sha256(f"{expires}:{kind}:{identifier}".encode()).hexdigest()
    with storage._connect() as db:
        db.execute("DELETE FROM signin_limits WHERE expires<=?", (now,))
        row = db.execute("""INSERT INTO signin_limits(bucket,expires,attempts)
            VALUES (?,?,1)
            ON CONFLICT(bucket) DO UPDATE SET attempts=signin_limits.attempts+1
            WHERE signin_limits.attempts<?
            RETURNING attempts""", (bucket, expires, limit)).fetchone()
    return row is not None
