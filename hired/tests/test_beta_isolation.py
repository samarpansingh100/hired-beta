"""HTTP ownership regression checks using disposable accounts and storage."""
import http.client
import threading
from urllib.parse import urlencode

import pytest

from hired import app, storage


@pytest.fixture(params=["legacy", "asgi"])
def beta_server(tmp_path, monkeypatch, request):
    monkeypatch.setattr(storage, "DATA_DIR", tmp_path)
    monkeypatch.setattr(storage, "DB_PATH", tmp_path / "isolation.sqlite3")
    monkeypatch.setattr(app, "SESSIONS", {})
    monkeypatch.setattr(app, "LOGIN_FAILURES", {})
    storage.initialize()
    owner = storage.create_user("owner@example.test", "owner-password-for-tests", return_key=True)
    other = storage.create_user("other@example.test", "other-password-for-tests", return_key=True)
    report_id = storage.save_analysis(
        owner[0], owner[2], "PRIVATE_REPORT_MARKER", [], [], None,
        b"PRIVATE_RESUME_MARKER", "private.pdf", "application/pdf",
    )
    if request.param == "asgi":
        from starlette.testclient import TestClient
        from hired.asgi import create_app
        client = TestClient(create_app(), follow_redirects=False)
        client.__enter__()
        server = None
    else:
        server = app.ThreadingHTTPServer(("127.0.0.1", 0), app.Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

    def request(method, path, cookie=None, form=None):
        headers = {}
        if cookie:
            headers["Cookie"] = cookie
        body = urlencode(form) if form is not None else None
        if body is not None:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        if server is None:
            client.cookies.clear()
            response = client.request(method, path, content=body, headers=headers)
            return response.status_code, {k.title(): v for k, v in response.headers.items()}, response.content
        connection = http.client.HTTPConnection(*server.server_address, timeout=10)
        try:
            connection.request(method, path, body=body, headers=headers)
            response = connection.getresponse()
            return response.status, dict(response.getheaders()), response.read()
        finally:
            connection.close()

    def login(email, password):
        status, headers, _ = request("GET", "/login")
        assert status == 200
        cookie = headers["Set-Cookie"].split(";", 1)[0]
        csrf = (client.app.state.session_store.load(cookie.split("=",1)[1])[1] if server is None else app.SESSIONS[cookie.split("=", 1)[1]])["csrf"]
        status, headers, _ = request("POST", "/login", cookie, {
            "username": email, "password": password, "csrf": csrf,
        })
        assert status == 303
        cookie = headers["Set-Cookie"].split(";", 1)[0]
        return cookie, (client.app.state.session_store.load(cookie.split("=",1)[1])[1] if server is None else app.SESSIONS[cookie.split("=", 1)[1]])["csrf"]

    try:
        yield request, login, owner, other, report_id
    finally:
        if server is None:
            client.__exit__(None, None, None)
        else:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)


@pytest.mark.parametrize("endpoint,marker", [
    ("export", b"PRIVATE_REPORT_MARKER"),
    ("resume", b"PRIVATE_RESUME_MARKER"),
])
def test_private_downloads_require_owner(beta_server, endpoint, marker):
    request, login, owner, other, report_id = beta_server
    owner_cookie, _ = login(owner[1], "owner-password-for-tests")
    other_cookie, _ = login(other[1], "other-password-for-tests")
    status, headers, body = request("GET", f"/{endpoint}/{report_id}", owner_cookie)
    assert status == 200 and marker in body
    assert headers.get("Cache-Control") == "no-store"
    for cookie in (other_cookie, None):
        status, _, body = request("GET", f"/{endpoint}/{report_id}", cookie)
        assert status != 200
        assert marker not in body
        # Supplying an owner's identity in a query must not change authorization.
        status, _, body = request("GET", f"/{endpoint}/{report_id}?user_id={owner[0]}", cookie)
        assert status != 200 and marker not in body


def test_cross_account_delete_and_history_are_scoped(beta_server):
    request, login, owner, other, report_id = beta_server
    other_cookie, csrf = login(other[1], "other-password-for-tests")
    status, _, body = request("GET", "/history", other_cookie)
    assert status == 200 and b"PRIVATE_REPORT_MARKER" not in body
    status, _, _ = request("POST", "/delete", other_cookie, {
        "csrf": csrf, "report_id": report_id, "user_id": owner[0],
    })
    assert status != 303
    assert storage.get_report(owner[0], report_id, owner[2]) is not None
    owner_cookie, owner_csrf = login(owner[1], "owner-password-for-tests")
    status, _, _ = request("POST", "/delete", owner_cookie, {
        "csrf": "invalid", "report_id": report_id,
    })
    assert status != 303
    assert storage.get_report(owner[0], report_id, owner[2]) is not None
    status, _, _ = request("POST", "/delete", owner_cookie, {
        "csrf": owner_csrf, "report_id": report_id,
    })
    assert status == 303
    assert storage.get_report(owner[0], report_id, owner[2]) is None


def test_signed_out_and_logged_out_sessions_cannot_read_private_data(beta_server):
    request, login, owner, _, report_id = beta_server
    status, headers, body = request("GET", "/history")
    assert status == 200 and b"PRIVATE_REPORT_MARKER" not in body
    status, headers, body = request("GET", "/login")
    anonymous_cookie = headers["Set-Cookie"].split(";", 1)[0]
    import re
    anonymous_csrf = re.search(rb'name="csrf" value="([^"]+)"', body)[1].decode()
    status, _, _ = request("POST", "/delete", anonymous_cookie, {
        "csrf": anonymous_csrf, "report_id": report_id, "user_id": owner[0],
    })
    assert status != 303
    assert storage.get_report(owner[0], report_id, owner[2]) is not None
    cookie, csrf = login(owner[1], "owner-password-for-tests")
    status, _, _ = request("POST", "/logout", cookie, {"csrf": csrf})
    assert status == 303
    for endpoint in ("export", "resume"):
        status, _, body = request("GET", f"/{endpoint}/{report_id}", cookie)
        assert status != 200
        assert b"PRIVATE_REPORT_MARKER" not in body
        assert b"PRIVATE_RESUME_MARKER" not in body
