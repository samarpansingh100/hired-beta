import os
from pathlib import Path
import secrets
import subprocess
import sys
import time

import pytest

from hired import storage
from hired.sessions import SessionStore


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "DATA_DIR", tmp_path)
    monkeypatch.setattr(storage, "DB_PATH", tmp_path / "hired.sqlite3")
    storage.initialize()
    key_file = tmp_path / "session.key"
    key_file.write_bytes(secrets.token_bytes(32))
    monkeypatch.setenv("HIRED_SESSION_KEY_FILE", str(key_file))
    monkeypatch.setenv("HIRED_DATA_DIR", str(tmp_path))
    return SessionStore.configured()


def test_shared_session_survives_process_restart_and_revoke(store):
    uid, email, key = storage.create_user("session@example.test", "a-long-password-value", return_key=True)
    token, value, version = store.create({"user_id":uid,"username":email,"data_key":key,"csrf":"csrf"})
    # A fresh interpreter loads the same record and decrypts the data key.
    code = "from hired.sessions import SessionStore; import sys; s=SessionStore.configured(); row=s.load(sys.stdin.read()); print(row[1]['username'] if row else 'revoked')"
    def child():
        return subprocess.run([sys.executable, "-c", code], input=token, text=True, capture_output=True, check=True).stdout.strip()
    assert child() == email
    with storage._connect() as db:
        payload = db.execute("SELECT payload FROM sessions WHERE token_hash=?", (store.digest(token),)).fetchone()[0]
    assert key not in payload and email.encode() not in payload and token.encode() not in payload
    store.revoke(token)
    assert not store.save(token, value, version)  # Late request cannot resurrect logout.
    assert child() == "revoked"


def test_expiry_conflicts_and_account_deletion(store):
    uid, email, key = storage.create_user("deleted@example.test", "a-long-password-value", return_key=True)
    token, value, version = store.create({"user_id":uid,"username":email,"data_key":key,"csrf":"csrf"})
    assert store.save(token,value,version)
    assert not store.save(token,value,version)
    assert storage.delete_user(uid,"a-long-password-value")
    assert store.load(token) is None
    token, _, _ = store.create()
    with storage._connect() as db:
        db.execute("UPDATE sessions SET expires=? WHERE token_hash=?", (time.time()-1,store.digest(token)))
    assert store.load(token) is None


def test_no_256_session_eviction(store):
    first, _, _ = store.create()
    for _ in range(260):
        store.create()
    assert store.load(first) is not None
