"""Revocable shared sessions, encrypted at rest and addressed by token hashes."""
import base64
import hashlib
import json
import os
from pathlib import Path
import secrets
import time

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from hired import storage
from hired.database import managed_postgres, set_scope

TTL = 12 * 60 * 60


class SessionStore:
    def __init__(self, key):
        if len(key) != 32:
            raise ValueError("Session encryption key must contain 32 bytes")
        self.cipher = AESGCM(key)

    @classmethod
    def configured(cls):
        encoded = os.environ.get("HIRED_SESSION_KEY_B64")
        if encoded:
            return cls(base64.b64decode(encoded, validate=True))
        configured = os.environ.get("HIRED_SESSION_KEY_FILE")
        if storage.postgres_enabled() and not configured:
            raise RuntimeError("HIRED_SESSION_KEY_FILE is required with PostgreSQL")
        path = Path(configured) if configured else storage.DATA_DIR / "session.key"
        if not configured and not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            # Exclusive creation avoids overwriting keys used by another process.
            try:
                with path.open("xb") as file:
                    file.write(secrets.token_bytes(32))
                path.chmod(0o600)
            except FileExistsError:
                pass
        return cls(path.read_bytes())

    @staticmethod
    def digest(token):
        return hashlib.sha256(token.encode("ascii")).hexdigest()

    def encode(self, token_hash, data):
        value = dict(data)
        value["data_key"] = base64.b64encode(value["data_key"]).decode() if value.get("data_key") else None
        nonce = secrets.token_bytes(12)
        return nonce + self.cipher.encrypt(nonce, json.dumps(value).encode(), token_hash.encode())

    def create(self, data=None):
        token = secrets.token_urlsafe(32)
        value = data or {"user_id": None, "username": None, "data_key": None, "csrf": secrets.token_urlsafe(32)}
        digest = self.digest(token)
        with storage._connect() as db:
            set_scope(db, token=digest)
            if not managed_postgres():
                db.execute("DELETE FROM sessions WHERE expires<=?", (time.time(),))
            db.execute("INSERT INTO sessions(token_hash,user_id,payload,expires,version) VALUES(?,?,?,?,0)",
                       (digest, value.get("user_id"), self.encode(digest, value), time.time()+TTL))
        return token, dict(value), 0

    def load(self, token):
        if not token or len(token) != 43 or not all(c.isascii() and (c.isalnum() or c in "-_") for c in token):
            return None
        digest = self.digest(token)
        with storage._connect() as db:
            set_scope(db, token=digest)
            row = db.execute("SELECT payload,version FROM sessions WHERE token_hash=? AND expires>?", (digest,time.time())).fetchone()
        if not row:
            return None
        payload, version = row
        value = json.loads(self.cipher.decrypt(payload[:12], payload[12:], digest.encode()))
        if value.get("data_key"):
            value["data_key"] = base64.b64decode(value["data_key"])
        return token, value, version

    def save(self, token, value, version):
        digest = self.digest(token)
        with storage._connect() as db:
            set_scope(db, token=digest)
            result = db.execute("UPDATE sessions SET payload=?,expires=?,version=version+1 WHERE token_hash=? AND version=? AND expires>?",
                (self.encode(digest,value),time.time()+TTL,digest,version,time.time()))
        return result.rowcount == 1

    def revoke(self, token):
        with storage._connect() as db:
            set_scope(db, token=self.digest(token))
            db.execute("DELETE FROM sessions WHERE token_hash=?", (self.digest(token),))

    def revoke_user(self, user_id):
        with storage._connect() as db:
            set_scope(db, owner=user_id)
            db.execute("DELETE FROM sessions WHERE user_id=?", (user_id,))
