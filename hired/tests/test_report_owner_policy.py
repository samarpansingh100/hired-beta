"""Real PostgreSQL regression coverage for the isolated report policy."""
import os
import secrets

import pytest

from hired import database, storage


def test_report_policy_enforces_owner_without_query_filter():
    dsn = os.environ.get("HIRED_DATABASE_URL")
    if not os.environ.get("HIRED_TEST_POSTGRES_URL") or not dsn:
        pytest.skip("Requires isolated PostgreSQL fixture")
    import psycopg
    from psycopg import sql

    schema = psycopg.conninfo.conninfo_to_dict(dsn)["options"].split("search_path=")[1]
    assert schema.startswith("hired_test_")
    role = sql.Identifier("hired_report_test_" + secrets.token_hex(6))
    storage.initialize()
    alice = storage.create_user("alice@example.test", "long-test-password-alice")[0]
    bob = storage.create_user("bob@example.test", "long-test-password-bob")[0]
    storage.save_report(alice, "Alice report", [])
    storage.save_report(bob, "Bob report", [])
    with database.PostgresConnection() as db:
        database.install_report_owner_policy(db)

    with psycopg.connect(dsn) as db:
        # All grants/role setup and writes below are rolled back by design.
        db.execute(sql.SQL("CREATE ROLE {} NOLOGIN NOBYPASSRLS").format(role))
        db.execute(sql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(sql.Identifier(schema), role))
        db.execute(sql.SQL("GRANT SELECT, INSERT, UPDATE, DELETE ON reports TO {}").format(role))
        db.execute(sql.SQL("GRANT USAGE ON SEQUENCE reports_id_seq TO {}").format(role))
        db.execute(sql.SQL("SET LOCAL ROLE {}").format(role))
        assert db.execute("SELECT report FROM reports").fetchall() == []
        db.execute("SELECT set_config('hired.report_owner', %s, true)", (str(alice),))
        assert db.execute("SELECT report FROM reports").fetchall() == [("Alice report",)]
        assert db.execute("DELETE FROM reports WHERE user_id=%s", (bob,)).rowcount == 0
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            with db.transaction():
                db.execute("INSERT INTO reports(user_id, report) VALUES(%s,%s)", (bob, "wrong owner"))
        assert db.execute("UPDATE reports SET report='edited'").rowcount == 1
        db.execute("SELECT set_config('hired.report_owner', %s, true)", (str(bob),))
        assert db.execute("SELECT report FROM reports").fetchall() == [("Bob report",)]
        db.rollback()
