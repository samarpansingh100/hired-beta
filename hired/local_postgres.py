"""Provision local least-privilege roles and verify H!red before cutover."""
import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import secrets
import sqlite3

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from hired import database, queue, signin_limits, storage
from hired.migrate_postgres import migrate
from hired.sessions import SessionStore

PRIVATE = Path("D:/HiredDev/Postgres/private")
CONFIG = PRIVATE / "hired-beta-runtime.json"
ROLES = {"web": "hired_local_web", "worker": "hired_local_worker"}
TARGETS = {"rehearsal": "hired_local_rehearsal", "live": "hired_local_beta"}


def admin_dsn(dbname="postgres"):
    base = conninfo_to_dict(json.loads((PRIVATE / "dev.json").read_text())["dsn"])
    if base.get("host") not in {"127.0.0.1", "localhost"}:
        raise ValueError("Only a local PostgreSQL server is allowed")
    base["dbname"] = dbname
    return make_conninfo(**base)


@contextmanager
def configured(dsn, managed=False, key=None):
    updates = {"HIRED_DATABASE_URL": dsn, "HIRED_POSTGRES_MANAGED": "1" if managed else None,
               "HIRED_SESSION_KEY_FILE": str(key) if key else None}
    saved = {name: os.environ.get(name) for name in updates}
    for name, value in updates.items():
        if value is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = value
    try:
        yield
    finally:
        for name, value in saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def prepare_db(dbname):
    with psycopg.connect(admin_dsn(), autocommit=True) as admin:
        if not CONFIG.exists():
            credentials = {name: secrets.token_urlsafe(36) for name in ROLES}
            with CONFIG.open("x", encoding="utf-8") as config_file:
                json.dump(credentials, config_file)
        credentials = json.loads(CONFIG.read_text())
        for name, role in ROLES.items():
            found = admin.execute("SELECT rolsuper, rolbypassrls, rolcreatedb, rolcreaterole, rolreplication, rolcanlogin FROM pg_roles WHERE rolname=%s", (role,)).fetchone()
            if found is None:
                admin.execute(sql.SQL("CREATE ROLE {} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION NOBYPASSRLS PASSWORD {}").format(
                    sql.Identifier(role), sql.Literal(credentials[name])))
            elif found != (False, False, False, False, False, True):
                raise RuntimeError("An existing runtime role has unexpected privileges")
        if not admin.execute("SELECT 1 FROM pg_database WHERE datname=%s",(dbname,)).fetchone():
            admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(dbname)))
        admin.execute(sql.SQL("REVOKE ALL ON DATABASE {} FROM PUBLIC").format(sql.Identifier(dbname)))
        admin.execute(sql.SQL("GRANT CONNECT ON DATABASE {} TO hired_local_web, hired_local_worker").format(sql.Identifier(dbname)))

    key = storage.DB_PATH.with_name("session.key")
    if not key.is_file() or key.stat().st_size != 32:
        raise RuntimeError("The original H!red encryption key was not found")
    server = conninfo_to_dict(admin_dsn(dbname))
    return {name: make_conninfo(host=server["host"], port=server.get("port","5432"),
                              dbname=dbname, user=role, password=credentials[name])
            for name, role in ROLES.items()}, key


def policy(db, name, table, role, condition):
    db.execute(sql.SQL("DROP POLICY IF EXISTS {} ON {}").format(sql.Identifier(name),sql.Identifier(table)))
    db.execute(sql.SQL("CREATE POLICY {} ON {} TO {} USING ({}) WITH CHECK ({})").format(
        sql.Identifier(name),sql.Identifier(table),sql.Identifier(role),sql.SQL(condition),sql.SQL(condition)))


def apply_permissions(dbname):
    with psycopg.connect(admin_dsn(dbname)) as db:
        db.execute("REVOKE ALL ON SCHEMA public FROM PUBLIC")
        db.execute("GRANT USAGE ON SCHEMA public TO hired_local_web, hired_local_worker")
        for role in ROLES.values():
            db.execute(sql.SQL("REVOKE ALL ON ALL TABLES IN SCHEMA public FROM {}").format(sql.Identifier(role)))
            db.execute(sql.SQL("REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM {}").format(sql.Identifier(role)))
        db.execute("GRANT SELECT, INSERT, DELETE ON users TO hired_local_web")
        db.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON signin_limits TO hired_local_web")
        db.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON reports,sessions TO hired_local_web")
        db.execute("GRANT USAGE ON SEQUENCE users_id_seq,reports_id_seq TO hired_local_web")
        db.execute("GRANT SELECT(id,user_id,state,report_id,created_at), INSERT(id,user_id,payload,created_at) ON analysis_jobs TO hired_local_web")
        db.execute("GRANT SELECT, UPDATE ON analysis_jobs TO hired_local_worker")
        db.execute("GRANT SELECT(id,user_id,resume_blob), INSERT(user_id,report,roles_json), UPDATE(analysis_blob,resume_blob) ON reports TO hired_local_worker")
        db.execute("GRANT USAGE ON SEQUENCE reports_id_seq TO hired_local_worker")
        db.execute("GRANT SELECT(expires), DELETE ON sessions TO hired_local_worker")
        for table in ("users","reports","sessions","analysis_jobs"):
            db.execute(sql.SQL("ALTER TABLE {} ENABLE ROW LEVEL SECURITY").format(sql.Identifier(table)))
        own = "NULLIF(current_setting('hired.owner',true),'')::bigint"
        user = "NULLIF(current_setting('hired.username',true),'')"
        token = "NULLIF(current_setting('hired.token',true),'')"
        policy(db, "hired_web_user", "users", ROLES["web"], f"id={own} OR lower(username)=lower({user})")
        policy(db, "hired_web_session", "sessions", ROLES["web"], f"token_hash={token} OR user_id={own}")
        policy(db, "hired_worker_expired", "sessions", ROLES["worker"], "expires <= extract(epoch from clock_timestamp())")
        policy(db, "hired_web_job", "analysis_jobs", ROLES["web"], f"user_id={own}")
        policy(db, "hired_worker_job", "analysis_jobs", ROLES["worker"], "true")
        db.execute("DROP POLICY IF EXISTS hired_report_owner ON reports")
        for role in ROLES.values():
            policy(db, role+"_report", "reports", role, "user_id=NULLIF(current_setting('hired.report_owner',true),'')::bigint")
        db.execute("""CREATE OR REPLACE FUNCTION public.hired_pending_job_count() RETURNS bigint
            LANGUAGE sql SECURITY DEFINER STABLE SET search_path=pg_catalog
            AS $$ SELECT count(*) FROM public.analysis_jobs WHERE state IN ('queued','processing') $$""")
        db.execute("REVOKE ALL ON FUNCTION public.hired_pending_job_count() FROM PUBLIC")
        db.execute("GRANT EXECUTE ON FUNCTION public.hired_pending_job_count() TO hired_local_web")


def verify_roles(dbname, runtime, key):
    a = "hired-local-probe-a-"+secrets.token_hex(5)+"@example.test"
    b = "hired-local-probe-b-"+secrets.token_hex(5)+"@example.test"
    password = secrets.token_urlsafe(28)
    try:
        with configured(runtime["web"],True,key):
            storage.initialize()
            queue.initialize()
            signin_limits.initialize()
            assert signin_limits.admit("rehearsal", a, 1)
            assert not signin_limits.admit("rehearsal", a, 1)
            au, _, ak = storage.create_user(a,password,return_key=True)
            bu, _, bk = storage.create_user(b,password,return_key=True)
            assert storage.authenticate(a,password)[0] == au
            sess = SessionStore.configured()
            at, _, _ = sess.create({"user_id":au,"username":a,"data_key":ak})
            assert sess.load(at)[1]["user_id"] == au
            jid = queue.enqueue(au,ak,"check.txt",b"synthetic resume",sess.cipher)
            assert queue.status(bu,jid) is None
            assert queue.status(au,jid)["state"] == "queued"
            with database.PostgresConnection() as web:
                database.set_scope(web,owner=bu)
                assert web.execute("SELECT id FROM analysis_jobs WHERE id=?", (jid,)).fetchone() is None
                assert web.execute("SELECT id FROM users WHERE id=?", (au,)).fetchone() is None
                assert web.execute("SELECT count(*) FROM sessions").fetchone()[0] == 0
            with psycopg.connect(runtime["web"]) as web:
                check = web.execute("""SELECT has_column_privilege(current_user,'analysis_jobs','payload','SELECT'),
                    has_schema_privilege(current_user,'public','CREATE')""").fetchone()
                assert check == (False,False)
        with configured(runtime["worker"],True,key):
            storage.initialize()
            queue.initialize()
            with psycopg.connect(runtime["worker"]) as worker:
                assert worker.execute("""SELECT has_column_privilege(current_user,'users','password_hash','SELECT'),
                    has_column_privilege(current_user,'sessions','payload','SELECT'),
                    has_schema_privilege(current_user,'public','CREATE')""").fetchone() == (False,False,False)
            claimed = queue.claim()
            assert claimed and claimed["id"] == jid
            worker_key,raw,name = queue.decode(claimed,SessionStore.configured().cipher)
            assert queue.complete(claimed,worker_key,raw,name,("synthetic result",[],[],None))
        with configured(runtime["web"],True,key):
            rid = queue.status(au,jid)["report_id"]
            assert storage.get_resume(au,rid,ak)[0] == b"synthetic resume"
            assert storage.get_resume(bu,rid,bk) is None
            with database.PostgresConnection() as web:
                database.set_report_owner(web, bu)
                assert web.execute("SELECT id FROM reports WHERE id=?", (rid,)).fetchone() is None
                assert web.execute("DELETE FROM reports WHERE id=?", (rid,)).rowcount == 0
            assert not storage.delete_report(bu,rid)
            assert storage.delete_user(au,password)
            assert sess.load(at) is None
    finally:
        with psycopg.connect(admin_dsn(dbname)) as db:
            db.execute("DELETE FROM users WHERE username IN (%s,%s)",(a,b))
    print("Verified restricted web and worker roles, account isolation, session revocation and analysis completion")


def digest(rows):
    out=hashlib.sha256()
    for row in rows:
        out.update(repr(tuple(row)).encode())
    return out.digest()


def migrate_verified(dbname):
    backup = PRIVATE / ("hired-before-postgres-"+secrets.token_hex(5)+".sqlite3")
    source = storage.DB_PATH.resolve()
    with sqlite3.connect(source.as_uri()+"?mode=ro",uri=True) as db:
        exists=db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='analysis_jobs'").fetchone()
        if exists and db.execute("SELECT 1 FROM analysis_jobs LIMIT 1").fetchone():
            raise RuntimeError("The source now has job records; stop and extend migration before switching")
    with configured(admin_dsn(dbname)):
        counts = migrate(source, backup)
    cols = {
      "users":"id,username,password_salt,password_hash,created_at,credential_version",
      "reports":"id,user_id,report,roles_json,created_at,analysis_blob,resume_blob",
    }
    with sqlite3.connect(backup.as_uri()+"?mode=ro",uri=True) as original, psycopg.connect(admin_dsn(dbname)) as target:
        assert original.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        for name,columns in cols.items():
            query=f"SELECT {columns} FROM {name} ORDER BY id"
            assert digest(original.execute(query)) == digest(target.execute(query)), name
    print("Verified SQLite backup and PostgreSQL copy:",counts)
    print("Backup filename:",backup.name)


def main():
    p=argparse.ArgumentParser()
    p.add_argument("mode",choices=("rehearsal","prepare-live","copy-live"))
    mode=p.parse_args().mode
    name=TARGETS["rehearsal" if mode=="rehearsal" else "live"]
    runtime,key=prepare_db(name)
    with configured(admin_dsn(name)):
        storage.initialize()
        queue.initialize()
        signin_limits.initialize()
    if mode=="copy-live":
        migrate_verified(name)
    apply_permissions(name)
    if mode != "copy-live":
        verify_roles(name,runtime,key)
    if mode=="prepare-live":
        config=PRIVATE/"hired-beta-launch.json"
        if config.exists():
            raise RuntimeError("Launch configuration already exists; verify it before replacing")
        with config.open("x",encoding="utf-8") as output:
            json.dump({**runtime,"key":str(key)},output)


if __name__=="__main__":
    main()
