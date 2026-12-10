"""Encrypted durable analysis jobs with leases and atomic result commits."""
import base64
import json
import secrets
import time

from hired import storage
from hired.database import managed_postgres, set_scope

LEASE_SECONDS = 300
MAX_ATTEMPTS = 3


def initialize():
    blob = "BYTEA" if storage.postgres_enabled() else "BLOB"
    with storage._connect() as db:
        if managed_postgres():
            db.execute("SELECT id FROM analysis_jobs WHERE false")
            return
        if storage.postgres_enabled():
            db.execute("SELECT pg_advisory_xact_lock(73419281)")
        db.execute(f"""CREATE TABLE IF NOT EXISTS analysis_jobs (
            id TEXT PRIMARY KEY, user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            payload {blob}, state TEXT NOT NULL DEFAULT 'queued', attempts INTEGER NOT NULL DEFAULT 0,
            lease_token TEXT, lease_until DOUBLE PRECISION NOT NULL DEFAULT 0,
            created_at DOUBLE PRECISION NOT NULL, report_id BIGINT REFERENCES reports(id) ON DELETE SET NULL)""")
        db.execute("CREATE INDEX IF NOT EXISTS jobs_owner ON analysis_jobs(user_id,created_at)")
        db.execute("CREATE INDEX IF NOT EXISTS jobs_claim ON analysis_jobs(state,lease_until)")


def _lock(db):
    # Serialize admission/claim/commit; analysis itself runs outside transactions.
    if storage.postgres_enabled():
        db.execute("SELECT pg_advisory_xact_lock(73419282)")
    else:
        db.execute("BEGIN IMMEDIATE")


def enqueue(user_id, key, filename, raw, cipher):
    job_id = secrets.token_hex(16)
    nonce = secrets.token_bytes(12)
    payload = json.dumps({"key":base64.b64encode(key).decode(), "file":base64.b64encode(raw).decode(), "filename":filename}).encode()
    encrypted = nonce + cipher.encrypt(nonce,payload,f"job:{user_id}:{job_id}".encode())
    with storage._connect() as db:
        _lock(db)
        set_scope(db, owner=user_id)
        if not db.execute("SELECT 1 FROM users WHERE id=?",(user_id,)).fetchone():
            raise ValueError("Sign in again before uploading.")
        count = db.execute("SELECT COUNT(*) FROM analysis_jobs WHERE user_id=? AND state IN ('queued','processing')",(user_id,)).fetchone()[0]
        total_sql = ("SELECT hired_pending_job_count()" if managed_postgres()
                     else "SELECT COUNT(*) FROM analysis_jobs WHERE state IN ('queued','processing')")
        total = db.execute(total_sql).fetchone()[0]
        if count >= 3 or total >= 100:
            raise ValueError("The analysis queue is full. Please try again shortly.")
        db.execute("INSERT INTO analysis_jobs(id,user_id,payload,created_at) VALUES(?,?,?,?)",(job_id,user_id,encrypted,time.time()))
    return job_id


def status(user_id, job_id):
    with storage._connect() as db:
        set_scope(db, owner=user_id)
        row = db.execute("SELECT state,report_id FROM analysis_jobs WHERE id=? AND user_id=?",(job_id,user_id)).fetchone()
    return {"state":row[0],"report_id":row[1]} if row else None


def recent(user_id):
    with storage._connect() as db:
        set_scope(db, owner=user_id)
        return db.execute("SELECT id,state FROM analysis_jobs WHERE user_id=? AND state<>'completed' ORDER BY created_at DESC LIMIT 10",(user_id,)).fetchall()


def claim():
    now = time.time()
    with storage._connect() as db:
        _lock(db)
        if managed_postgres():
            db.execute("DELETE FROM sessions WHERE expires<=?", (now,))
        db.execute("UPDATE analysis_jobs SET state='failed',payload=NULL,lease_token=NULL WHERE state='processing' AND lease_until<? AND attempts>=?",(now,MAX_ATTEMPTS))
        row = db.execute("SELECT id,user_id,payload,attempts FROM analysis_jobs WHERE state='queued' OR (state='processing' AND lease_until<? AND attempts<?) ORDER BY created_at LIMIT 1",(now,MAX_ATTEMPTS)).fetchone()
        if not row:
            return None
        token = secrets.token_hex(16)
        db.execute("UPDATE analysis_jobs SET state='processing',attempts=attempts+1,lease_token=?,lease_until=? WHERE id=?",(token,now+LEASE_SECONDS,row[0]))
        return {"id":row[0],"user_id":row[1],"payload":row[2],"attempts":row[3]+1,"token":token}


def renew(job):
    with storage._connect() as db:
        return db.execute("UPDATE analysis_jobs SET lease_until=? WHERE id=? AND lease_token=? AND state='processing' AND lease_until>?",(time.time()+LEASE_SECONDS,job["id"],job["token"],time.time())).rowcount == 1


def decode(job,cipher):
    payload = job["payload"]
    content = json.loads(cipher.decrypt(payload[:12],payload[12:],f"job:{job['user_id']}:{job['id']}".encode()))
    return base64.b64decode(content["key"]),base64.b64decode(content["file"]),content["filename"]


def complete(job,key,raw,filename,result):
    with storage._connect() as db:
        _lock(db)
        row = db.execute("SELECT id FROM analysis_jobs WHERE id=? AND lease_token=? AND state='processing' AND lease_until>?",(job["id"],job["token"],time.time())).fetchone()
        if not row:
            return False
        rid = storage.save_analysis(job["user_id"],key,*result,raw,filename,"application/octet-stream",_db=db)
        db.execute("UPDATE analysis_jobs SET state='completed',report_id=?,payload=NULL,lease_token=NULL WHERE id=?",(rid,job["id"]))
    return True


def fail(job, permanent=False):
    exhausted = permanent or job["attempts"] >= MAX_ATTEMPTS
    with storage._connect() as db:
        db.execute("UPDATE analysis_jobs SET state=?,payload=CASE WHEN ?=1 THEN NULL ELSE payload END,lease_token=NULL WHERE id=? AND lease_token=? AND state='processing'",
                   ("failed" if exhausted else "queued",int(exhausted),job["id"],job["token"]))
