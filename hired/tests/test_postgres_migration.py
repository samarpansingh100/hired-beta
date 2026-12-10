import os
import sqlite3

import pytest

from hired import storage


def test_migration_preserves_encrypted_reports_and_rejects_overwrite(tmp_path, monkeypatch):
    target = os.environ.get("HIRED_DATABASE_URL")
    if not target:
        pytest.skip("Requires isolated PostgreSQL test schema")
    monkeypatch.delenv("HIRED_DATABASE_URL")
    monkeypatch.setattr(storage,"DATA_DIR",tmp_path)
    monkeypatch.setattr(storage,"DB_PATH",tmp_path/"source.sqlite3")
    storage.initialize()
    uid,email,key = storage.create_user("migration@example.test","long-password-for-migration",return_key=True)
    rid = storage.save_analysis(uid,key,"Private migration report",[],[],None,b"private resume","resume.pdf","application/pdf")
    monkeypatch.setenv("HIRED_DATABASE_URL",target)
    from hired.migrate_postgres import migrate
    assert migrate(storage.DB_PATH,tmp_path/"backup.sqlite3") == {"users":1,"reports":1}
    assert storage.authenticate(email,"long-password-for-migration")[2] == key
    assert storage.get_report(uid,rid,key)["report"] == "Private migration report"
    assert storage.get_resume(uid,rid,key)[0] == b"private resume"
    assert storage.create_user("next@example.test","another-long-password")[0] > uid
    with pytest.raises(ValueError,match="empty"):
        migrate(storage.DB_PATH,tmp_path/"second-backup.sqlite3")
    assert storage.get_report(uid,rid,key) is not None
