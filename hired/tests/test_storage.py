import pytest
from cryptography.exceptions import InvalidTag

from hired import storage


@pytest.fixture
def local_db(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "DATA_DIR", tmp_path)
    monkeypatch.setattr(storage, "DB_PATH", tmp_path / "test.sqlite3")
    storage.initialize()


def test_account_password_hash_and_reports_are_scoped(local_db):
    user_id, username = storage.create_user("student_1", "a-long-secure-password")
    assert username == "student_1"
    assert storage.authenticate(username, "wrong-password") is None
    assert storage.authenticate(username, "a-long-secure-password")[0] == user_id
    storage.save_report(user_id, "Resume fit report.", [{"title": "Analyst", "companies": []}])
    other_id, _ = storage.create_user("student_2", "another-secure-password")
    assert len(storage.list_reports(user_id)) == 1
    assert storage.list_reports(other_id) == []
    report_id = storage.list_reports(user_id)[0]["id"]
    assert storage.get_report(other_id, report_id) is None
    assert storage.delete_report(user_id, report_id)
    assert storage.list_reports(user_id) == []


def test_password_policy_duplicate_and_report_limit(local_db, monkeypatch):
    user_id, _ = storage.create_user("sample", "long-password-value")
    with pytest.raises(ValueError, match="12–128"):
        storage.create_user("short", "tiny")
    with pytest.raises(ValueError, match="already registered"):
        storage.create_user("SAMPLE", "another-long-password")
    monkeypatch.setattr(storage, "MAX_REPORTS_PER_ACCOUNT", 1)
    storage.save_report(user_id, "one", [])
    with pytest.raises(ValueError, match="limit reached"):
        storage.save_report(user_id, "two", [])


def test_saved_report_size_and_word_limits(local_db):
    user_id, _ = storage.create_user("sample", "long-password-value")
    with pytest.raises(ValueError, match="too long"):
        storage.save_report(user_id, "word " * 150, [])
    with pytest.raises(ValueError, match="too large"):
        storage.save_report(user_id, "ok", [{"blob": "x" * 100_001}])


def test_account_deletion_requires_password_and_cascades(local_db):
    user_id, username = storage.create_user("delete_me", "long-password-value")
    storage.save_report(user_id, "private report", [])
    assert not storage.delete_user(user_id, "wrong-password")
    assert len(storage.list_reports(user_id)) == 1
    assert storage.delete_user(user_id, "long-password-value")
    assert storage.authenticate(username, "long-password-value") is None
    assert storage.list_reports(user_id) == []


def test_resume_and_analysis_are_encrypted_and_scoped(local_db):
    user_id, _email, key = storage.create_user("student@example.edu", "long-secure-password", return_key=True)
    raw_resume = b"Sensitive resume text: Jordan Example, Python and SQL"
    report_id = storage.save_analysis(
        user_id, key, "Python and SQL detected.",
        [{"title": "Data Analyst", "evidence": ["Python", "SQL"], "companies": []}],
        [{"source": "Project", "text": "Sensitive project statement", "result": True, "measure": False, "method": True}],
        None, raw_resume, "private-resume.pdf", "application/pdf",
    )
    with storage._connect() as db:
        row = db.execute("SELECT report,roles_json,analysis_blob,resume_blob FROM reports WHERE id=?", (report_id,)).fetchone()
    assert row[0] == "" and row[1] == "[]"
    assert raw_resume not in b"".join(path.read_bytes() for path in storage.DB_PATH.parent.glob("test.sqlite3*"))
    assert b"Sensitive project statement" not in row[2]
    saved = storage.get_report(user_id, report_id, key)
    assert saved["report"] == "Python and SQL detected."
    assert saved["findings"][0]["text"] == "Sensitive project statement"
    assert storage.get_resume(user_id, report_id, key) == (raw_resume, "private-resume.pdf", "application/pdf")
    with pytest.raises(InvalidTag):
        storage.get_report(user_id, report_id, b"x" * 32)

    other_id, _ = storage.create_user("other@example.edu", "another-long-secure-password")
    assert storage.get_report(other_id, report_id, key) is None
    assert storage.get_resume(other_id, report_id, key) is None
