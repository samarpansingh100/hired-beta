import io
import http.cookiejar
import json
import re
import threading
import zipfile
from http.server import ThreadingHTTPServer
from urllib.request import Request, urlopen
from urllib.error import HTTPError

import pytest

from hired.app import Handler, _extract_file
from hired.ingestion import MAX_FILE_BYTES, parse_resume
from hired.ingestion.docx_parser import _parse_docx
from hired.ingestion.exceptions import ResumeParsingError
from hired.jobs import suggest_roles
from hired.preprocessing.models import ResumeInfo, SkillSet
from hired.report import build_report


def test_rejects_oversized_upload(tmp_path):
    path = tmp_path / "big.pdf"
    path.write_bytes(b"0" * (MAX_FILE_BYTES + 1))
    with pytest.raises(ResumeParsingError, match="15 MB"):
        parse_resume(path)


def test_image_upload_without_optional_ocr_has_actionable_message(tmp_path):
    from hired.ingestion import _parse_image

    path = tmp_path / "resume.png"
    path.write_bytes(b"placeholder")
    try:
        import easyocr  # noqa: F401
        pytest.skip("Optional OCR is installed; missing-dependency path not applicable.")
    except ImportError:
        with pytest.raises(ResumeParsingError, match="Image OCR dependencies are missing"):
            _parse_image(path)


def test_rejects_malformed_docx_without_sensitive_error(tmp_path):
    path = tmp_path / "bad.docx"
    path.write_bytes(b"not a zip archive")
    with pytest.raises(ResumeParsingError) as exc:
        _parse_docx(path)
    assert str(path) not in str(exc.value)


def test_docx_member_limit(tmp_path):
    path = tmp_path / "many.docx"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("word/document.xml", "<doc/>")
        for i in range(257):
            archive.writestr(f"other/{i}", "x")
    with pytest.raises(ResumeParsingError, match="too many"):
        _parse_docx(path)


def test_multipart_filename_and_binary_payload():
    boundary = b"form-boundary"
    body = (
        b"--form-boundary\r\nContent-Disposition: form-data; name=\"resume\"; filename=\"cv.pdf\"\r\n"
        b"Content-Type: application/pdf\r\n\r\n%PDF-data\r\n--form-boundary--\r\n"
    )
    name, data = _extract_file(body, boundary)
    assert name == "cv.pdf"
    assert data == b"%PDF-data"


def test_multipart_filename_path_is_reduced_to_basename():
    body = (
        b'--b\r\nContent-Disposition: form-data; name="resume"; filename="..\\secret\\cv.pdf"\r\n\r\n'
        b'content\r\n--b--\r\n'
    )
    name, _ = _extract_file(body, b"b")
    assert name == "cv.pdf"


def test_projects_and_job_fit_use_resume_evidence():
    from hired.preprocessing import extract_structured_info

    info = extract_structured_info("Skills:\nPython, SQL\nProjects:\n- Built data dashboard")
    assert info.projects == ["Built data dashboard"]
    roles = suggest_roles(info)
    assert any(role["title"] == "Software Developer" for role in roles)
    report = build_report(info, roles)
    assert len(report.split()) < 150
    assert "probability" in report.lower()


def test_project_and_experience_evidence_can_suggest_role():
    from hired.preprocessing.models import WorkEntry

    info = ResumeInfo(work_experience=[WorkEntry(title="Cloud Engineer", description=["Docker and AWS deployments"])])
    assert any(role["title"] == "Cloud / DevOps Engineer" for role in suggest_roles(info))


def test_multiline_resume_sections_flow_into_role_report():
    from hired.preprocessing import extract_structured_info

    resume = "\n".join([
        "Alex Doe", "Skills:", "Python, SQL", "Projects:",
        "- Built Python data dashboard", "EXPERIENCE",
        "Data Analyst - Sample Co (2024 – Present)", "- Used SQL and pandas",
    ])
    info = extract_structured_info(resume)
    roles = suggest_roles(info)
    assert info.skills.skills == ["Python", "SQL"]
    assert info.projects == ["Built Python data dashboard"]
    assert len(info.work_experience) == 1
    assert any(role["title"] == "Data Analyst" for role in roles)
    assert len(build_report(info, roles).split()) < 150


def test_local_account_save_history_export_and_csrf(tmp_path, monkeypatch):
    from urllib.request import build_opener, HTTPCookieProcessor
    from hired import storage

    monkeypatch.setattr(storage, "DATA_DIR", tmp_path)
    monkeypatch.setattr(storage, "DB_PATH", tmp_path / "accounts.sqlite3")
    storage.initialize()
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    opener = build_opener(HTTPCookieProcessor(http.cookiejar.CookieJar()))
    try:
        base = f"http://127.0.0.1:{server.server_port}"
        home = opener.open(base + "/").read().decode()
        token = re.search(r'name="csrf" value="([^"]+)"', home).group(1)

        def post(path, fields):
            body = __import__("urllib.parse", fromlist=["urlencode"]).urlencode(fields).encode()
            return opener.open(Request(base + path, data=body, headers={"Content-Type": "application/x-www-form-urlencoded"}))

        registered = post("/register", {"csrf": token, "username": "phase2student@example.edu", "password": "a-safe-test-password"})
        assert registered.geturl().endswith("/history")
        page = opener.open(base + "/").read().decode()
        token = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
        result = post("/save", {"csrf": token, "report": "Python skills detected.", "roles": json.dumps([{"title": "Software Developer", "evidence": ["Python"], "companies": [{"name": "safe", "url": "https://evil.example/"}]}])})
        assert result.geturl().endswith("/history")
        history = opener.open(base + "/history").read().decode()
        assert "Python skills detected." in history
        assert "https://evil.example" not in history
        export_link = re.search(r'href="(/export/\d+)"', history).group(1)
        exported = json.loads(opener.open(base + export_link).read())
        assert exported["report"] == "Python skills detected."
        assert exported["roles"][0]["companies"] == []
    finally:
        server.shutdown()
        server.server_close()


def test_local_http_ui_and_invalid_upload_headers():
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_port}"
        with urlopen(base + "/") as response:
            assert response.status == 200
            assert response.headers["Content-Security-Policy"]
        boundary = b"test-boundary"
        payload = (
            b"--test-boundary\r\nContent-Disposition: form-data; name=\"resume\"; filename=\"bad.txt\"\r\n"
            b"Content-Type: text/plain\r\n\r\nhello\r\n--test-boundary--\r\n"
        )
        request = Request(base + "/analyze", data=payload, headers={"Content-Type": "multipart/form-data; boundary=test-boundary"})
        with pytest.raises(HTTPError) as exc:
            urlopen(request)
        assert exc.value.code == 400
        assert exc.value.headers["Cache-Control"] == "no-store"
        assert b"Use PDF" in exc.value.read()
    finally:
        server.shutdown()
        server.server_close()


def test_http_upload_closes_temp_file_before_docx_parser(tmp_path, monkeypatch):
    import zipfile
    import http.cookiejar
    from urllib.request import HTTPCookieProcessor, build_opener
    from hired import storage
    monkeypatch.setattr(storage, "DATA_DIR", tmp_path)
    monkeypatch.setattr(storage, "DB_PATH", tmp_path / "upload-account.sqlite3")
    storage.initialize()
    monkeypatch.setattr("hired.app.find_live_jobs", lambda roles, **kwargs: {"jobs": [], "source_count": 0, "fetched_at": None, "unavailable": True})

    xml = (
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body>'
        '<w:p><w:r><w:t>Jordan Student</w:t></w:r></w:p>'
        '<w:p><w:r><w:t>Skills: Python, SQL</w:t></w:r></w:p>'
        '<w:p><w:r><w:t>Projects: Python data app</w:t></w:r></w:p>'
        '</w:body></w:document>'
    )
    docx = tmp_path / "resume.docx"
    with zipfile.ZipFile(docx, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", '<Types/>')
        archive.writestr("_rels/.rels", '<Relationships/>')
        archive.writestr("word/document.xml", xml)
    boundary = b"upload-test-boundary"
    payload = (
        b"--upload-test-boundary\r\nContent-Disposition: form-data; name=\"resume\"; filename=\"resume.docx\"\r\n"
        b"Content-Type: application/vnd.openxmlformats-officedocument.wordprocessingml.document\r\n\r\n"
        + docx.read_bytes()
        + b"\r\n--upload-test-boundary--\r\n"
    )
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_port}"
        opener = build_opener(HTTPCookieProcessor(http.cookiejar.CookieJar()))
        home = opener.open(base + "/").read().decode()
        token = re.search(r'name="csrf" value="([^"]+)"', home).group(1)
        test_password = "safe-test-password-123"
        register_body = __import__("urllib.parse", fromlist=["urlencode"]).urlencode({
            "csrf": token, "username": "resume-test@example.edu", "password": test_password,
        }).encode()
        opener.open(Request(base + "/register", data=register_body, headers={
            "Content-Type": "application/x-www-form-urlencoded",
        }))
        request = Request(
            base + "/analyze",
            data=payload,
            headers={"Content-Type": "multipart/form-data; boundary=upload-test-boundary"},
        )
        with opener.open(request) as response:
            page = response.read().decode()
        assert "YOUR RESUME REVIEW" in page, page
        assert "Resume evidence includes Python, SQL." in page, page
        assert "PermissionError" not in page
        assert "PermissionError" not in page
        account = storage.authenticate("resume-test@example.edu", test_password)
        saved = storage.list_reports(account[0], account[2])
        assert len(saved) == 1 and saved[0]["has_resume"]
        assert storage.get_resume(account[0], saved[0]["id"], account[2])[0] == docx.read_bytes()
    finally:
        server.shutdown()
        server.server_close()


def test_empty_resume_has_no_invented_role_matches():
    assert suggest_roles(ResumeInfo(skills=SkillSet())) == []
