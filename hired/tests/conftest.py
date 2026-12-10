"""Optional real PostgreSQL test isolation: unique schema per test."""
import os
import secrets

import pytest


@pytest.fixture(autouse=True)
def postgres_test_schema(monkeypatch, tmp_path):
    dsn = os.environ.get("HIRED_TEST_POSTGRES_URL")
    if not dsn:
        yield
        return
    import psycopg
    from psycopg import sql
    from psycopg.conninfo import make_conninfo
    schema = "hired_test_" + secrets.token_hex(8)
    with psycopg.connect(dsn, autocommit=True) as db:
        db.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
    keyfile = tmp_path / "test-session.key"
    keyfile.write_bytes(secrets.token_bytes(32))
    monkeypatch.setenv("HIRED_SESSION_KEY_FILE", str(keyfile))
    monkeypatch.setenv("HIRED_DATABASE_URL", make_conninfo(dsn, options=f"-c search_path={schema}"))
    try:
        yield
    finally:
        with psycopg.connect(dsn, autocommit=True) as db:
            db.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))
