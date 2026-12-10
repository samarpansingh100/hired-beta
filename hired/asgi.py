"""Bounded ASGI transport for the existing H!red application handlers.

Migration bridge: Uvicorn owns HTTP parsing and connections. Existing application
handlers run in bounded worker pools without opening a second HTTP server.
Sessions use the configured shared database. Worker limits apply per process.
"""
import asyncio
from contextlib import asynccontextmanager
from email.message import Message
from io import BytesIO
import logging
import secrets
from email.parser import BytesParser
from email.policy import default
from pathlib import Path
from urllib.parse import urlparse
from http.cookies import SimpleCookie, CookieError

import anyio
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import Response, PlainTextResponse
from starlette.routing import Route
from starlette.middleware.trustedhost import TrustedHostMiddleware

from hired import app as legacy, storage, queue, signin_limits
from hired.sessions import SessionStore, TTL


class ApplicationRequest(legacy.Handler):
    def __init__(self, request, body):
        self.secure_cookies = request.app.state.secure_cookies
        self.hosted = request.app.state.hosted
        self.session_store = request.app.state.session_store
        self.path = request.url.path
        if request.url.query:
            self.path += "?" + request.url.query
        self.command = request.method
        self.headers = Message()
        for key, value in request.headers.items():
            self.headers[key] = value
        if "content-length" in self.headers:
            self.headers.replace_header("content-length", str(len(body)))
        else:
            self.headers.add_header("Content-Length", str(len(body)))
        self.rfile, self.wfile = BytesIO(body), BytesIO()
        self.status, self.response_headers = 200, {}
        self.client_address = (request.client.host if request.client else "", 0)

    def _set_session(self, loaded):
        self._session_id, self._session, self._session_version = loaded
        self._cookie = f"hired_session={self._session_id}; HttpOnly; SameSite=Strict; Path=/; Max-Age={TTL}"
        if self.secure_cookies:
            self._cookie += "; Secure"

    def _ensure_session(self):
        try:
            cookie = SimpleCookie(self.headers.get("Cookie", ""))
            token = cookie["hired_session"].value if "hired_session" in cookie else ""
        except CookieError:
            token = ""
        self._set_session(self.session_store.load(token) or self.session_store.create())

    def _login(self, user_id, username, data_key):
        self.session_store.revoke(self._session_id)
        self._set_session(self.session_store.create({"user_id":user_id, "username":username,
            "data_key":data_key, "csrf":secrets.token_urlsafe(32)}))

    def _account_action(self):
        super()._account_action()
        if self.path in {"/logout", "/account/delete"} and self.status == 303:
            self.session_store.revoke(self._session_id)
            self._set_session(self.session_store.create())
            self._session["flash_message"] = "You’re signed out."
            self.response_headers["set-cookie"] = self._cookie

    def _revoke_account_sessions(self, user_id):
        self.session_store.revoke_user(user_id)
        self._session.update(user_id=None, username=None, data_key=None, csrf=secrets.token_urlsafe(32))

    def _authenticate_limited(self, username, password):
        # The peer address comes from the server, never a caller-supplied header.
        if not signin_limits.admit("peer", self.client_address[0], 60):
            raise ValueError("Too many sign-in attempts. Try again in a minute.")
        if not signin_limits.admit("account", username.strip().casefold()[:254], 5):
            raise ValueError("Too many sign-in attempts. Try again in a minute.")
        return storage.authenticate(username, password)

    def _history_panel(self):
        panel = super()._history_panel()
        if self._session.get("user_id"):
            labels = {"queued":"Waiting for analysis", "processing":"Analysis in progress", "failed":"Analysis could not finish"}
            links = ''.join(f'<li><a href="/analysis/{job_id}">{labels[state]}</a></li>' for job_id,state in queue.recent(self._session["user_id"]))
            if links:
                panel = '<section class="result"><h2>Recent uploads</h2><ul>'+links+'</ul></section>'+panel
        return panel

    def _decorate_page(self, page):
        if self.hosted:
            page = page.replace("15 MB", "4.4 MB").replace("15_000_000", "4_400_000")
        return super()._decorate_page(page)

    def _download_resume(self, path):
        return super()._download_resume(path, max_bytes=4_400_000 if self.hosted else None)

    def _analyze(self):
        self._require_user()
        content_type = self.headers.get("Content-Type", "")
        if not content_type.lower().startswith("multipart/form-data;"):
            raise ValueError("Choose a resume file to upload.")
        message = BytesParser(policy=default).parsebytes(("Content-Type: "+content_type+"\r\n\r\n").encode()+self.rfile.read())
        if not message.is_multipart():
            raise ValueError("Invalid upload form.")
        parts = list(message.iter_parts())
        if len(parts) > 8:
            raise ValueError("Invalid upload form.")
        fields = {part.get_param("name",header="content-disposition"):part for part in parts}
        csrf = fields.get("csrf")
        if csrf is None or not secrets.compare_digest(csrf.get_payload(decode=True) or b"",self._session["csrf"].encode()):
            raise ValueError("Session expired. Reload the page and try again.")
        files = [part for part in parts if part.get_filename()]
        if len(files) != 1:
            raise ValueError("Choose one resume file.")
        filename = Path(files[0].get_filename()).name[:200]
        if Path(filename).suffix.lower() not in {".pdf",".docx",".png",".jpg",".jpeg",".tif",".tiff",".bmp",".webp"}:
            raise ValueError("Use PDF, DOCX, or a supported image file.")
        raw = files[0].get_payload(decode=True)
        if not raw or len(raw) > (4_400_000 if self.hosted else legacy.MAX_FILE_BYTES):
            raise ValueError("Choose a file up to 4.4 MB." if self.hosted else "Choose a file up to 15 MB.")
        job_id = queue.enqueue(self._session["user_id"],self._session["data_key"],filename,raw,self.session_store.cipher)
        self.send_response(303)
        self.send_header("Location",f"/analysis/{job_id}")
        self.send_header("Set-Cookie",self._cookie)
        self.end_headers()

    def do_GET(self):
        path = urlparse(self.path).path
        if not path.startswith("/analysis/"):
            return super().do_GET()
        self._ensure_session()
        job = queue.status(self._session.get("user_id"),path.removeprefix("/analysis/"))
        if not job:
            self.send_error(404)
            return
        if job["state"] == "completed":
            self.send_response(303)
            self.send_header("Location","/history")
            self.end_headers()
            return
        heading,description = {
            "queued":("Resume received","Your resume is saved securely and waiting for analysis. You can browse other pages while it runs."),
            "processing":("Reviewing your resume","Your analysis is in progress. This page updates automatically."),
            "failed":("Analysis could not finish","Please check that your file is readable and upload it again."),
        }[job["state"]]
        if job["state"] != "failed":
            self.send_header("Refresh","2")
        self._respond(f'<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>{heading} · H!red</title><style>body{{font:18px system-ui;background:#f8f6f2;color:#20221f;margin:10vh auto;padding:24px;max-width:620px}}main{{background:white;padding:32px;border-radius:20px}}a{{color:#a94316}}p{{line-height:1.6}}</style></head><body><main><p>H!red</p><h1>{heading}</h1><p role="status">{description}</p><p><a href="/history">Saved analyses</a> · <a href="/">Back to home</a></p></main></body></html>',200)

    def send_response(self, code, message=None):
        self.status = code

    def send_header(self, key, value):
        self.response_headers[key.lower()] = str(value)

    def end_headers(self):
        pass

    def send_error(self, code, message=None, explain=None):
        self.status = code
        self.response_headers = {"content-type": "text/plain; charset=utf-8", "cache-control": "no-store"}
        self.wfile = BytesIO(("Not found" if code == 404 else "Request could not be completed").encode())

    def execute(self):
        try:
            if self.command == "POST":
                self.do_POST()
            else:
                self.do_GET()
            if hasattr(self, "_session_version"):
                self.session_store.save(self._session_id, self._session, self._session_version)
        except Exception:
            logging.exception("Application request failed")
            return PlainTextResponse("Request could not be completed. Please try again.", status_code=500,
                                     headers={"Cache-Control": "no-store"})
        self.response_headers.setdefault("cache-control", "no-store")
        self.response_headers.setdefault("x-content-type-options", "nosniff")
        self.response_headers.setdefault("referrer-policy", "no-referrer")
        return Response(self.wfile.getvalue(), status_code=self.status, headers=self.response_headers)


def create_app(*, allowed_hosts=None, secure_cookies=False, hosted=False):
    @asynccontextmanager
    async def lifespan(application):
        await anyio.to_thread.run_sync(storage.initialize)
        await anyio.to_thread.run_sync(queue.initialize)
        await anyio.to_thread.run_sync(signin_limits.initialize)
        application.state.session_store = await anyio.to_thread.run_sync(SessionStore.configured)
        application.state.page_limiter = anyio.CapacityLimiter(24)
        application.state.analysis_limiter = anyio.CapacityLimiter(2)
        application.state.auth_limiter = anyio.CapacityLimiter(4)
        application.state.active = {"page": 0, "analysis": 0, "auth": 0}
        yield

    async def endpoint(request: Request):
        if request.url.path == "/healthz":
            return PlainTextResponse("ok", headers={"Cache-Control": "no-store"})
        group = "analysis" if request.method == "POST" and request.url.path == "/analyze" else (
            "auth" if request.method == "POST" and request.url.path in {"/login", "/register", "/account/delete"} else "page")
        ceiling = {"page": 96, "analysis": 2, "auth": 12}[group]
        state = request.app.state
        # Admission occurs before buffering uploads; counters live on the event loop.
        if state.active[group] >= ceiling:
            return PlainTextResponse("H!red is busy. Please try again shortly.", status_code=503,
                                     headers={"Retry-After": "3", "Cache-Control": "no-store"})
        state.active[group] += 1
        try:
            limit = legacy.MAX_REQUEST_BYTES if group == "analysis" else 200_000
            if hosted and group == "analysis":
                limit = 4_490_000
            body = bytearray()
            async with asyncio.timeout(30):
                async for chunk in request.stream():
                    if len(body) + len(chunk) > limit:
                        return PlainTextResponse("Request is too large.", status_code=413)
                    body.extend(chunk)
            handler = ApplicationRequest(request, bytes(body))
            return await anyio.to_thread.run_sync(handler.execute, limiter=getattr(state, group + "_limiter"))
        except TimeoutError:
            return PlainTextResponse("Upload timed out. Please try again.", status_code=408)
        finally:
            state.active[group] -= 1

    application = Starlette(routes=[Route("/{path:path}", endpoint, methods=["GET", "POST"])], lifespan=lifespan)
    application.state.secure_cookies = secure_cookies
    application.state.hosted = hosted
    application.add_middleware(TrustedHostMiddleware, allowed_hosts=allowed_hosts or ["127.0.0.1", "localhost", "[::1]", "testserver"])
    return application


application = create_app()
