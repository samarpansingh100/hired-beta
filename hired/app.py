"""Local-only responsive H!red web application."""

from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import argparse
import datetime
import json
import logging
import mimetypes
import re
import secrets
import sqlite3
import time
import threading
from importlib.util import find_spec
from http.cookies import SimpleCookie
from urllib.parse import parse_qs, quote, urlparse

from hired.ingestion import MAX_FILE_BYTES, parse_resume
from hired.ingestion.exceptions import ResumeParsingError
from hired.jobs import suggest_roles
from hired.integrations import BOARDS, COMPANY_PROFILES, find_live_jobs, list_current_jobs
from hired.ml_engine import MODEL_DIR, get_ranker, resume_profile
from hired.preprocessing import extract_structured_info
from hired.report import build_report
from hired.xyz import assess_resume, conclusion as xyz_conclusion
from hired import storage

ROOT = Path(__file__).resolve().parent
PAGE = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
HIRING_PAGE = (ROOT / "web" / "hiring.html").read_text(encoding="utf-8")
LOGO_DIR = ROOT / "web" / "logos"
AVAILABLE_LOGOS = {
    path.stem for path in LOGO_DIR.glob("*.svg")
    if re.fullmatch(r"[a-z0-9-]{1,60}", path.stem) and path.is_file() and path.stat().st_size <= 100_000
}
MAX_REQUEST_BYTES = MAX_FILE_BYTES + 1_000_000
MAX_HEADER_BYTES = 16_384
SESSIONS = {}
SESSIONS_LOCK = threading.Lock()
MAX_SESSIONS = 256
LOGIN_FAILURES = {}
LOGIN_LOCK = threading.Lock()
SESSION_TTL_SECONDS = 12 * 60 * 60
CAREER_HOSTS = {"www.google.com", "jobs.careers.microsoft.com", "www.amazon.jobs", "www.ibm.com", "careers.adobe.com"}


def _account_display_name(username):
    """Turn the local part of the login email into a short greeting name."""
    local_part = (username or "").split("@", 1)[0]
    words = re.findall(r"[^\W_]+", local_part, flags=re.UNICODE)
    return " ".join(word[:1].upper() + word[1:] for word in words) or "there"


def _account_initials(username):
    words = _account_display_name(username).split()
    return "".join(word[0] for word in words[:2]).upper() or "H"


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if urlparse(self.path).path == "/healthz":
            # A public probe must not create a login session or touch private data.
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")
            return
        self._ensure_session()
        request_path = urlparse(self.path)
        path = request_path.path
        if path == "/hiring-refresh.js":
            self._serve_hiring_refresh_script()
            return
        if path == "/hiring-status":
            self._hiring_refresh_status()
            return
        if path.startswith("/logos/"):
            self._serve_logo(path)
            return
        if path.startswith("/export/"):
            try:
                self._export_report()
            except ValueError:
                self.send_response(303)
                self.send_header("Location", "/")
                self.send_header("Set-Cookie", self._cookie)
                self.end_headers()
            return
        if path.startswith("/resume/"):
            try:
                self._download_resume(path)
            except ValueError:
                self.send_error(404)
            return
        if path in {"/login", "/register"}:
            if self._session.get("user_id"):
                self.send_response(303)
                self.send_header("Location", "/history")
                self.send_header("Set-Cookie", self._cookie)
                self.end_headers()
                return
            mode = "register" if path == "/register" else "login"
            self._respond(_render_auth_page(mode, self._session["csrf"]), 200)
            return
        if path == "/hiring":
            params = parse_qs(request_path.query, keep_blank_values=False, max_num_fields=12)
            query = params.get("q", [""])[0][:80]
            sector = params.get("sector", [""])[0][:100]
            city = params.get("city", [""])[0][:100]
            filters = {
                key: params.get(key, [""])[0][:40]
                for key in ("posted", "experience", "employment", "workplace", "sort")
            }
            try:
                page_number = max(1, min(int(params.get("page", ["1"])[0]), 100000))
            except (TypeError, ValueError):
                page_number = 1
            latest_analysis = None
            if self._session.get("user_id"):
                saved = storage.list_reports(self._session["user_id"], self._session["data_key"])
                latest_analysis = next((item for item in saved if item.get("has_resume")), None)
            page = _render_hiring_page(query, sector, city, page_number, latest_analysis, filters)
            page = self._decorate_page(page).replace("<!--STATUS-->", _render_system_status())
            self._respond(page, 200)
            return
        if path not in ("/", "/index.html", "/history"):
            self.send_error(404)
            return
        page = self._decorate_page(PAGE).replace("<!--STATUS-->", _render_system_status())
        if path == "/history":
            page = page.replace("<!--RESULTS-->", self._history_panel())
        self._respond(page, 200)

    def _serve_logo(self, path):
        slug = path.removeprefix("/logos/").removesuffix(".svg")
        if path != f"/logos/{slug}.svg" or slug not in AVAILABLE_LOGOS:
            self.send_error(404)
            return
        logo_path = LOGO_DIR / f"{slug}.svg"
        try:
            payload = logo_path.read_bytes()
        except OSError:
            self.send_error(404)
            return
        if len(payload) > 100_000 or not payload.lstrip().startswith(b"<svg"):
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", "image/svg+xml; charset=utf-8")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "public, max-age=86400")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _serve_hiring_refresh_script(self):
        script_path = ROOT / "web" / "hiring-refresh.js"
        try:
            payload = script_path.read_bytes()
        except OSError:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/javascript; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _hiring_refresh_status(self):
        feed = list_current_jobs()
        payload = json.dumps({
            "refreshing": bool(feed.get("refreshing")),
            "fetched_at": feed.get("fetched_at"),
        }).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_POST(self):
        self._ensure_session()
        try:
            if self.path == "/analyze":
                self._analyze()
                return
            if self.path in {"/register", "/login", "/save", "/delete", "/logout", "/account/delete"}:
                self._account_action()
                return
            self.send_error(404)
            return
        except (ValueError, UnicodeError, ResumeParsingError) as exc:
            if self.path in {"/login", "/register"}:
                mode = "register" if self.path == "/register" else "login"
                page = _render_auth_page(mode, self._session["csrf"], str(exc), getattr(self, "_auth_email", ""))
                self._respond(page, 400)
                return
            page = self._decorate_page(_render_error(str(exc))).replace("<!--STATUS-->", _render_system_status())
            self._respond(page, 400)
        except sqlite3.OperationalError:
            logging.exception("Account database operation failed (%s)", self.path)
            if self.path in {"/login", "/register"}:
                mode = "register" if self.path == "/register" else "login"
                message = "H!red could not access the local account database. Close any other H!red process and try again."
                self._respond(_render_auth_page(mode, self._session["csrf"], message, getattr(self, "_auth_email", "")), 503)
                return
            page = self._decorate_page(_render_error("H!red could not access its local database. Please try again.")).replace("<!--STATUS-->", _render_system_status())
            self._respond(page, 503)
        except OSError:
            logging.exception("Local account storage I/O failed (%s)", self.path)
            if self.path in {"/login", "/register"}:
                mode = "register" if self.path == "/register" else "login"
                message = "H!red could not save account data on this device. Check available disk space and folder permissions, then try again."
                self._respond(_render_auth_page(mode, self._session["csrf"], message, getattr(self, "_auth_email", "")), 503)
                return
            page = self._decorate_page(_render_error("H!red could not access local storage. Please try again.")).replace("<!--STATUS-->", _render_system_status())
            self._respond(page, 503)
        except Exception:
            logging.exception("Unexpected account request failure (%s)", self.path)
            if self.path in {"/login", "/register"}:
                mode = "register" if self.path == "/register" else "login"
                page = _render_auth_page(mode, self._session["csrf"], "H!red hit an unexpected error. Technical details were saved to %LOCALAPPDATA%\\Hired\\hired-server.log.", getattr(self, "_auth_email", ""))
                self._respond(page, 400)
                return
            page = self._decorate_page(_render_error("Could not complete that request. Please try again.")).replace("<!--STATUS-->", _render_system_status())
            self._respond(page, 400)

    def _analyze(self):
        try:
            if len(str(self.headers)) > MAX_HEADER_BYTES:
                raise ValueError("Upload headers are too large.")
            size = int(self.headers.get("Content-Length", "0"))
            if size <= 0 or size > MAX_REQUEST_BYTES:
                raise ValueError("Upload exceeds the 15 MB limit.")
            content_type = self.headers.get("Content-Type", "")
            if not content_type.lower().startswith("multipart/form-data;"):
                raise ValueError("Upload must use multipart form data.")
            boundary = next(
                (part.split("=", 1)[1].strip().strip('"') for part in content_type.split(";") if part.strip().lower().startswith("boundary=")),
                "",
            )
            if not boundary or len(boundary) > 200:
                raise ValueError("Invalid upload form.")
            body = self.rfile.read(size)
            if len(body) != size:
                raise ValueError("Incomplete upload; please try again.")
            try:
                boundary_bytes = boundary.encode("ascii")
            except UnicodeEncodeError as exc:
                raise ValueError("Invalid upload form.") from exc
            filename, data = _extract_file(body, boundary_bytes)
            if len(data) > MAX_FILE_BYTES:
                raise ValueError("Upload exceeds the 15 MB limit.")
            suffix = Path(filename).suffix.lower()
            if suffix not in {".pdf", ".docx", ".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp", ".webp"}:
                raise ValueError("Use PDF, DOCX, or a common image file.")
            self._require_user()
            # On Windows a named temporary file cannot be reopened while its
            # original handle is open. Close it before the path-based parsers run.
            import tempfile
            temp_path = None
            try:
                with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as temp:
                    temp.write(data)
                    temp_path = Path(temp.name)
                text = parse_resume(temp_path)
            finally:
                if temp_path is not None:
                    temp_path.unlink(missing_ok=True)
            info = extract_structured_info(text)
            del text
            ranker = get_ranker(wait=False)
            profile_text = resume_profile(info)
            roles = suggest_roles(info, ranker=ranker)
            report = build_report(info, roles)
            xyz_findings = assess_resume(info)
            live_jobs = (
                find_live_jobs(roles, ranker=ranker, profile_text=profile_text, wait=False)
                if ranker is not None
                else find_live_jobs(roles, wait=False)
            )
            content_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
            saved_id = storage.save_analysis(
                self._session["user_id"], self._session["data_key"], report, _sanitize_roles(roles),
                xyz_findings, _compact_live_jobs(live_jobs), data, filename, content_type,
            )
            del data, body
            response = self._decorate_page(PAGE).replace("<!--STATUS-->", _render_system_status())
            response = _render_results(report, roles, response, self._session, live_jobs, ranker is not None, xyz_findings, saved_id)
            self._respond(response, 200)
        except (ValueError, UnicodeError, ResumeParsingError):
            raise

    def _respond(self, page, status):
        payload = page.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'self' 'unsafe-inline'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Set-Cookie", self._cookie)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _ensure_session(self):
        cookie = SimpleCookie(self.headers.get("Cookie", ""))
        morsel = cookie.get("hired_session")
        session_id = morsel.value if morsel else ""
        now = time.time()
        with SESSIONS_LOCK:
            session = SESSIONS.get(session_id)
            if session and session["expires"] > now:
                session["expires"] = now + SESSION_TTL_SECONDS
                self._session_id = session_id
                self._session = session
            else:
                if session_id:
                    SESSIONS.pop(session_id, None)
                for key in [key for key, value in SESSIONS.items() if value["expires"] <= now]:
                    SESSIONS.pop(key, None)
                while len(SESSIONS) >= MAX_SESSIONS:
                    SESSIONS.pop(next(iter(SESSIONS)))
                self._session_id = secrets.token_urlsafe(32)
                self._session = {"user_id": None, "username": None, "data_key": None, "csrf": secrets.token_urlsafe(32), "expires": now + SESSION_TTL_SECONDS}
                SESSIONS[self._session_id] = self._session
        self._cookie = f"hired_session={self._session_id}; HttpOnly; SameSite=Strict; Path=/; Max-Age={SESSION_TTL_SECONDS}"

    def _decorate_page(self, page):
        page = page.replace("<!--UPLOAD-CSRF-->", '<input type="hidden" name="csrf" value="'+escape(self._session["csrf"],quote=True)+'">')
        page = page.replace("<!--ACCOUNT-->", self._account_panel())
        flash = self._session.pop("flash_message", "")
        feedback = f'<p class="account-feedback" role="status">{escape(flash)}</p>' if flash else ""
        page = page.replace("<!--ACCOUNT-FEEDBACK-->", feedback)
        if self._session.get("user_id"):
            page = (page.replace("<!--ACCOUNT-GATE-->", "")
                    .replace("<!--FILE-DISABLED-->", "")
                    .replace("<!--ANALYZE-DISABLED-->", ""))
        else:
            gate = ('<p class="account-gate" role="status"><a href="/login">Sign in</a> or '
                    '<a href="/register">create an account</a> to analyze a resume. Choosing a file does not upload it. '
                    'Saved resumes and results are encrypted on this device.</p>')
            page = (page.replace("<!--ACCOUNT-GATE-->", gate)
                    .replace("<!--FILE-DISABLED-->", "")
                    .replace("<!--ANALYZE-DISABLED-->", "disabled")
                    .replace('id="analyze-label">Analyze and save securely', 'id="analyze-label">Sign in to analyze'))
        return page

    def _read_form(self):
        size = int(self.headers.get("Content-Length", "0"))
        if size <= 0 or size > 200_000:
            raise ValueError("Invalid request size.")
        body = self.rfile.read(size)
        if len(body) != size:
            raise ValueError("Incomplete request.")
        form = parse_qs(body.decode("utf-8", "strict"), max_num_fields=32)
        return {key: values[-1] for key, values in form.items()}

    def _account_action(self):
        form = self._read_form()
        if self.path in {"/login", "/register"}:
            self._auth_email = form.get("username", "").strip()[:254]
        if not secrets.compare_digest(form.get("csrf", ""), self._session["csrf"]):
            raise ValueError("Session expired. Reload the page and try again.")
        action = self.path
        if action == "/register":
            email = form.get("username", "").strip()
            if not storage.is_valid_email(email):
                raise ValueError("Enter a valid email address. Create a password for H!red; do not enter your email password.")
            if storage.user_exists(email):
                raise ValueError("An account with this email is already registered. Sign in instead.")
            user_id, email, data_key = storage.create_user(email, form.get("password", ""), return_key=True)
            self._login(user_id, email, data_key)
            self._session["flash_message"] = f"Account created. Welcome, {_account_display_name(email)}! You’re signed in."
        elif action == "/login":
            user = self._authenticate_limited(form.get("username", ""), form.get("password", ""))
            if not user:
                raise ValueError("Email or password is incorrect.")
            storage.encrypt_legacy_reports(user[0], user[2])
            self._login(*user)
            self._session["flash_message"] = f"Welcome back, {_account_display_name(user[1])}! You’re signed in."
        elif action == "/logout":
            self._session.update(user_id=None, username=None, data_key=None, csrf=secrets.token_urlsafe(32))
            self._session["flash_message"] = "You’re signed out."
        elif action == "/save":
            self._require_user()
            report = form.get("report", "")
            roles = _sanitize_roles(json.loads(form.get("roles", "[]")))
            storage.save_report(self._session["user_id"], report, roles, self._session["data_key"])
        elif action == "/delete":
            self._require_user()
            try:
                report_id = int(form.get("report_id", ""))
            except ValueError as exc:
                raise ValueError("Invalid report id.") from exc
            if not storage.delete_report(self._session["user_id"], report_id):
                raise ValueError("Saved report not found.")
        elif action == "/account/delete":
            self._require_user()
            if not storage.delete_user(self._session["user_id"], form.get("password", "")):
                raise ValueError("Password did not match; account was not deleted.")
            self._revoke_account_sessions(self._session["user_id"])
        self.send_response(303)
        self.send_header("Location", "/history" if self._session["user_id"] else "/")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Set-Cookie", self._cookie)
        self.end_headers()

    def _revoke_account_sessions(self, user_id):
        with SESSIONS_LOCK:
            for sid, session in list(SESSIONS.items()):
                if session.get("user_id") == user_id:
                    SESSIONS.pop(sid, None)
            self._session.update(user_id=None, username=None, data_key=None, csrf=secrets.token_urlsafe(32))
            SESSIONS[self._session_id] = self._session

    def _login(self, user_id, username, data_key):
        # Rotate the session id after authentication to prevent fixation.
        with SESSIONS_LOCK:
            SESSIONS.pop(self._session_id, None)
            self._session_id = secrets.token_urlsafe(32)
            self._session.update(user_id=user_id, username=username, data_key=data_key, csrf=secrets.token_urlsafe(32))
            SESSIONS[self._session_id] = self._session
        self._cookie = f"hired_session={self._session_id}; HttpOnly; SameSite=Strict; Path=/; Max-Age={SESSION_TTL_SECONDS}"

    def _require_user(self):
        if not self._session["user_id"]:
            raise ValueError("Sign in to use saved reports.")

    def _authenticate_limited(self, username, password):
        key = username.strip().casefold()[:254]
        now = time.time()
        with LOGIN_LOCK:
            failures, blocked_until = LOGIN_FAILURES.get(key, (0, 0.0))
            if blocked_until > now:
                raise ValueError("Too many attempts. Wait a minute before trying again.")
            user = storage.authenticate(username, password)
            if user:
                LOGIN_FAILURES.pop(key, None)
                return user
            failures += 1
            LOGIN_FAILURES[key] = (failures, now + 60 if failures >= 5 else 0.0)
            while len(LOGIN_FAILURES) > 256:
                LOGIN_FAILURES.pop(next(iter(LOGIN_FAILURES)))
            return None

    def _account_panel(self):
        csrf = escape(self._session["csrf"], quote=True)
        if self._session["user_id"]:
            email = escape(self._session["username"])
            display_name = escape(_account_display_name(self._session["username"]))
            initials = escape(_account_initials(self._session["username"]))
            return (
                f'<details class="account-menu"><summary aria-label="Signed in as {display_name}. Open account menu" title="Signed in as {display_name}"><span class="avatar-badge" aria-hidden="true">{initials}</span><span class="account-trigger-label">Welcome, {display_name}</span></summary><div class="account-panel">'
                f'<p class="account-email" role="status">Signed in as <b>{email}</b></p>'
                '<a class="account-link" href="/history">Saved analyses</a>'
                f'<form action="/logout" method="post"><input type="hidden" name="csrf" value="{csrf}"><button>Sign out</button></form>'
                f'<details class="account-delete"><summary>Delete account and saved data</summary><form action="/account/delete" method="post"><input type="hidden" name="csrf" value="{csrf}"><input name="password" type="password" autocomplete="current-password" required placeholder="Confirm H!red password"><button>Delete account and all data</button></form></details>'
                '</div></details>'
            )
        return (
            '<details class="account-menu"><summary aria-label="Signed out. Sign in or create an account" title="Sign in or create an account"><svg class="account-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="8" r="3.2"></circle><path d="M5.5 20c.3-3.7 2.8-6 6.5-6s6.2 2.3 6.5 6"></path></svg><span class="account-trigger-label">Sign in</span></summary><div class="account-panel">'
            '<a class="account-link" href="/login">Sign in to H!red</a>'
            '<a class="account-link" href="/register">Create an account</a>'
            '<p>Use your email address as your H!red login. Create a separate H!red password; we do not connect to your email provider or ask for its password. Email ownership is not verified. Account data stays on this device; saved resumes are encrypted. There is no password reset, so keep your H!red password safe.</p>'
            '</div></details>'
        )

    def _history_panel(self):
        if not self._session["user_id"]:
            return '<section class="result"><h2>Saved reports</h2><p>Sign in from the home page to view your reports.</p><a href="/">Back</a></section>'
        rows = storage.list_reports(self._session["user_id"], self._session["data_key"])
        cards = []
        csrf = escape(self._session["csrf"], quote=True)
        for item in rows:
            resume_link = f'<a href="/resume/{item["id"]}">Download saved resume</a> · ' if item["has_resume"] else ""
            role_rows = []
            for role in item.get("roles", [])[:20]:
                evidence = ", ".join(str(value)[:100] for value in role.get("evidence", [])[:20])
                similarity = role.get("semantic_score")
                score_text = f' · text similarity {float(similarity):.2f}, not a hiring probability' if isinstance(similarity, (int, float)) else " · evidence match, not a hiring probability"
                role_rows.append(f'<li>{escape(role.get("title", "Role"))}: {escape(evidence or "No specific terms detected")}{score_text}</li>')
            roles = "".join(role_rows)
            findings = "".join(
                f'<li>{escape(str(finding.get("source", "Resume statement")))}: {escape(str(finding.get("text", "")))}'
                f' · result {"detected" if finding.get("result") else "not detected"}, measure {"detected" if finding.get("measure") else "not detected"}, method {"detected" if finding.get("method") else "not detected"}</li>'
                for finding in item.get("findings", [])[:40]
            )
            filename = escape(item.get("filename") or "Resume")
            historical_jobs = _render_live_jobs(item["live_jobs"]) if item.get("live_jobs") else ""
            cards.append(
                f'<article class="role"><h3>{filename} · {escape(item["created_at"])}</h3>'
                f'<p>{escape(item["report"])}</p>{"<h4>Suggested job directions</h4><ul>" + roles + "</ul>" if roles else ""}'
                f'{"<h4>XYZ impact check</h4><ul>" + findings + "</ul>" if findings else ""}{historical_jobs}'
                f'{resume_link}<a href="/export/{item["id"]}">Download analysis JSON</a> '
                f'<form action="/delete" method="post"><input type="hidden" name="csrf" value="{csrf}"><input type="hidden" name="report_id" value="{item["id"]}"><button>Delete analysis and resume</button></form></article>'
            )
        return '<section class="result"><h2>Saved analyses</h2><p>Resume files and analysis details are encrypted on this device. Deleting an analysis removes both from the app database.</p>' + ("".join(cards) or "<p>No saved analyses yet.</p>") + '<a href="/">Analyze another resume</a></section>'

    def _export_report(self):
        self._require_user()
        try:
            report_id = int(self.path.removeprefix("/export/"))
        except ValueError:
            self.send_error(404)
            return
        item = storage.get_report(self._session["user_id"], report_id, self._session["data_key"])
        if not item:
            self.send_error(404)
            return
        payload = json.dumps(item, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Disposition", f"attachment; filename=hired-report-{report_id}.json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Set-Cookie", self._cookie)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _download_resume(self, path, *, max_bytes=None):
        self._require_user()
        try:
            report_id = int(path.removeprefix("/resume/"))
        except ValueError as exc:
            raise ValueError("Invalid saved resume.") from exc
        item = storage.get_resume(self._session["user_id"], report_id, self._session["data_key"])
        if not item:
            raise ValueError("Saved resume not found.")
        payload, filename, _content_type = item
        if max_bytes is not None and len(payload) > max_bytes:
            self.send_error(413)
            return
        encoded_filename = quote(filename, safe="")
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Disposition", f"attachment; filename=resume; filename*=UTF-8''{encoded_filename}")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, format, *args):
        # Default HTTP logs include the request line. Keep request data private.
        return


def _extract_file(body, boundary):
    marker = b"--" + boundary
    for part in body.split(marker):
        if b"content-disposition:" not in part.lower():
            continue
        headers, separator, data = part.partition(b"\r\n\r\n")
        if not separator:
            continue
        disposition = next((line for line in headers.split(b"\r\n") if line.lower().startswith(b"content-disposition:")), b"")
        if b"filename=" not in disposition.lower():
            continue
        raw_filename = disposition.split(b"filename=", 1)[1].strip().strip(b'"; ')
        filename = Path(raw_filename.decode("utf-8", "strict").replace("\\", "/")).name
        if not filename or filename in {".", ".."}:
            raise ValueError("Invalid filename.")
        data = data.removesuffix(b"\r\n").removesuffix(b"--\r\n")
        if not data:
            raise ValueError("Selected file is empty.")
        return filename, data
    raise ValueError("Choose a resume file to analyze.")


def _render_auth_page(mode, csrf, error="", email=""):
    is_register = mode == "register"
    title = "Create your H!red account" if is_register else "Sign in to H!red"
    eyebrow = "Create account" if is_register else "Welcome back"
    action = "/register" if is_register else "/login"
    password_label = "Create H!red password" if is_register else "H!red password"
    password_hint = ' minlength="12" autocomplete="new-password" placeholder="12 or more characters"' if is_register else ' autocomplete="current-password"'
    button_label = "Create account" if is_register else "Sign in"
    switch = (
        '<p class="switch">Already have an account? <a href="/login">Sign in</a></p>'
        if is_register else
        '<p class="switch">New to H!red? <a href="/register">Create an account</a></p>'
    )
    feedback = f'<p class="auth-error" role="alert">{escape(error)}</p>' if error else ""
    return f'''<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="light"><title>{escape(title)} · H!red</title>
<style>
:root{{--ink:#171a18;--muted:#62665f;--orange:#f47738;--orange-dark:#a34822;--paper:#fffefa;--line:#e4ded4}}
*{{box-sizing:border-box}}body{{margin:0;background:#f8f6f2;color:var(--ink);font:15px/1.55 system-ui,-apple-system,"Segoe UI",sans-serif}}
.top{{height:72px;width:min(960px,calc(100% - 40px));margin:auto;display:flex;align-items:center;justify-content:space-between}}
.brand{{color:var(--ink);font-size:23px;font-weight:850;letter-spacing:-1px;text-decoration:none}}.brand-mark{{display:inline-block;width:10px;height:10px;margin-left:7px;border-radius:3px 50% 50%;background:var(--orange);transform:rotate(-35deg)}}
.back{{color:var(--orange-dark);font-size:13px;font-weight:700;text-decoration:none}}.wrap{{width:min(440px,calc(100% - 36px));margin:56px auto 80px}}
.card{{padding:30px;border:1px solid var(--line);border-radius:16px;background:var(--paper);box-shadow:0 20px 56px #2820140b}}
.eyebrow{{margin:0;color:var(--orange-dark);font-size:11px;font-weight:800;letter-spacing:.16em;text-transform:uppercase}}h1{{margin:8px 0 4px;font-size:30px;line-height:1.15;letter-spacing:-.045em}}.intro{{margin:0 0 24px;color:var(--muted);font-size:13px}}
form{{display:grid;gap:14px}}label{{display:grid;gap:6px;color:#4d514b;font-size:12px;font-weight:650}}input{{width:100%;min-height:46px;padding:10px 12px;border:1px solid #dcd6cc;border-radius:8px;background:white;color:var(--ink);font:inherit}}input:focus-visible,button:focus-visible,a:focus-visible{{outline:3px solid #f47a3b88;outline-offset:3px}}
button{{min-height:48px;margin-top:2px;border:0;border-radius:8px;background:var(--orange);color:#181a18;font:inherit;font-weight:750;cursor:pointer}}button:hover{{background:#f5844b}}.auth-error{{margin:0 0 18px;padding:11px 13px;border:1px solid #e6b9ae;border-radius:8px;background:#fff3f1;color:#8b291f;font-size:13px}}.switch{{margin:20px 0 0;color:var(--muted);font-size:13px}}.switch a{{color:var(--orange-dark);font-weight:750}}.privacy{{margin:18px 0 0;padding-top:16px;border-top:1px solid #eeeae3;color:#71756e;font-size:11px;line-height:1.55}}
@media(max-width:480px){{.wrap{{margin-top:28px}}.card{{padding:23px}}}}
</style></head><body>
<header class="top"><a class="brand" href="/" aria-label="H!red home">H!red<span class="brand-mark" aria-hidden="true"></span></a><a class="back" href="/">Back to H!red</a></header>
<main class="wrap"><section class="card" aria-labelledby="auth-title"><p class="eyebrow">{eyebrow}</p><h1 id="auth-title">{escape(title)}</h1>
<p class="intro">{'Use your email and create a separate H!red password.' if is_register else 'Use the email and H!red password you registered with.'}</p>
{feedback}<form action="{action}" method="post"><input type="hidden" name="csrf" value="{escape(csrf, quote=True)}">
<label>Email address<input name="username" type="email" inputmode="email" required maxlength="254" placeholder="you@example.com" autocomplete="username" value="{escape(email, quote=True)}"></label>
<label>{password_label}<input name="password" type="password" required maxlength="128"{password_hint}></label>
<button type="submit">{button_label}</button></form>{switch}
<p class="privacy">H!red accounts stay on this device. Use a password created for H!red; do not enter your email account password. H!red does not connect to Gmail or verify email ownership.</p>
</section></main></body></html>'''


def _render_error(message):
    return PAGE.replace("<!--RESULTS-->", f'<section class="result error" role="alert">{escape(message)}</section>')


def _render_system_status():
    ml_ready = MODEL_DIR.is_dir() and find_spec("sentence_transformers") is not None
    ocr_ready = find_spec("easyocr") is not None
    ml_label = "Local neural model available" if ml_ready else "Neural model optional; keyword matching remains available"
    ocr_label = "Local OCR available" if ocr_ready else "OCR not installed; scanned PDFs and images may need OCR setup"
    return (
        '<div class="status-grid">'
        '<div class="status-item"><b>Resume privacy</b>Saved files and results are encrypted in the local account database.</div>'
        f'<div class="status-item"><b>Resume matching</b>{escape(ml_label)}.</div>'
        f'<div class="status-item"><b>PDF/image OCR</b>{escape(ocr_label)}.</div>'
        f'<div class="status-item"><b>Job sources</b>{len(BOARDS)} employer boards plus two public remote feeds. Coverage is not exhaustive.</div>'
        '</div><p class="status-note">Use an email address as your H!red login; no email provider is connected. Job feeds receive no resume text. Similarity and XYZ checks describe resume evidence; neither predicts hiring outcomes.</p>'
    )


def _company_key(value):
    return re.sub(r"[^a-z0-9]", "", str(value).casefold())[:160]


def _job_posted_at(job):
    value = str(job.get("posted", "")).strip()
    if not value:
        return None
    if value.isdigit():
        try:
            stamp = int(value)
            stamp = stamp / 1000 if stamp > 10_000_000_000 else stamp
            return datetime.datetime.fromtimestamp(stamp, datetime.timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    try:
        parsed = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.replace(tzinfo=datetime.timezone.utc) if parsed.tzinfo is None else parsed.astimezone(datetime.timezone.utc)


def _job_relevance(job, terms):
    if not terms:
        return 0
    title = str(job.get("title", "")).casefold()
    company = str(job.get("company", "")).casefold()
    other = " ".join(str(job.get(key, "")) for key in ("industry", "team", "location", "work_type", "level", "description")).casefold()
    score = 0
    for term in terms:
        if term in title:
            score += 5
        elif term in company:
            score += 3
        elif term in other:
            score += 1
    phrase = " ".join(terms)
    if phrase and phrase in title:
        score += 8
    return score


def _contains_any(text, terms):
    return any(re.search(r"(?<![a-z])" + re.escape(term) + r"(?![a-z])", text) for term in terms)


def _job_matches_facets(job, filters, now):
    posted_after = {"day": 1, "week": 7, "month": 30}.get(filters.get("posted", ""))
    if posted_after is not None:
        posted = _job_posted_at(job)
        if posted is None or (now - posted).total_seconds() > posted_after * 86400 or posted > now:
            return False

    title = str(job.get("title", "")).casefold()
    level = str(job.get("level", "")).casefold()
    work_type = str(job.get("work_type", "")).casefold().replace("_", " ")
    if filters.get("experience"):
        experience = level + " " + title
        terms = {
            "internship": ("intern",),
            "entry": ("entry", "junior", "graduate", "new grad"),
            "associate": ("associate",),
            "mid": ("mid", "middle"),
            "senior": ("senior", "lead", "principal", "staff", "director", "head"),
        }.get(filters["experience"], ())
        if not terms or not _contains_any(experience, terms):
            return False

    if filters.get("employment"):
        employment = work_type + " " + title
        terms = {
            "full-time": ("full-time", "full time"),
            "part-time": ("part-time", "part time"),
            "contract": ("contract",),
            "internship": ("intern",),
            "temporary": ("temporary", "temp"),
        }.get(filters["employment"], ())
        if not terms or not _contains_any(employment, terms):
            return False

    if filters.get("workplace"):
        location = str(job.get("location", "")).casefold()
        combined = location + " " + work_type
        terms = {
            "remote": ("remote", "anywhere"),
            "hybrid": ("hybrid",),
            "onsite": ("on-site", "onsite", "on site", "in person"),
        }.get(filters["workplace"], ())
        if not terms or not _contains_any(combined, terms):
            return False
    return True


def _render_hiring_page(query="", sector="", city="", page_number=1, latest_analysis=None, filters=None):
    allowed_filters = {
        "posted": {"day", "week", "month"},
        "experience": {"internship", "entry", "associate", "mid", "senior"},
        "employment": {"full-time", "part-time", "contract", "internship", "temporary"},
        "workplace": {"remote", "hybrid", "onsite"},
        "sort": {"relevance", "recent"},
    }
    filters = {
        key: value for key, value in (filters or {}).items()
        if value in allowed_filters.get(key, set())
    }
    now = datetime.datetime.now(datetime.timezone.utc)
    stop_words = {"a", "an", "and", "at", "for", "find", "in", "job", "jobs", "me", "near", "of", "or", "position", "role", "the", "to", "with"}
    terms = [term for term in re.findall(r"[a-z0-9+#.]+", query.casefold()) if term not in stop_words]
    feed = list_current_jobs()
    personalized = latest_analysis is not None
    if personalized:
        feed = find_live_jobs(latest_analysis.get("roles", []), wait=False)
    companies = {}
    profile_map = {}
    for profile in COMPANY_PROFILES:
        for candidate in [profile.get("name", "")] + profile.get("aliases", []):
            profile_map[_company_key(candidate)] = profile

    for job in feed.get("jobs", []):
        company_name = str(job.get("company", "")).strip()[:100]
        if not company_name:
            continue
        profile = profile_map.get(_company_key(company_name))
        display_name = profile.get("name") if profile else company_name
        key = _company_key(display_name)
        entry = companies.setdefault(key, {
            "name": display_name,
            "profile": profile,
            "sector": (profile or {}).get("sector") or str(job.get("industry", "")).strip()[:100] or "Other",
            "jobs": [],
        })
        job_url = str(job.get("url", ""))
        if not any(existing.get("url") == job_url for existing in entry["jobs"]):
            entry["jobs"].append(job)

    # Keep the directory useful when a network request to a live feed fails.
    # These profiles are not evidence of open roles; cards clearly direct the
    # user to the employer's careers page until a live listing is available.
    if (feed.get("unavailable") or feed.get("refreshing")) and not personalized and not feed.get("jobs"):
        for profile in COMPANY_PROFILES:
            display_name = str(profile.get("name", "")).strip()[:100]
            if display_name:
                companies.setdefault(_company_key(display_name), {
                    "name": display_name,
                    "profile": profile,
                    "sector": str(profile.get("sector", "Other")),
                    "jobs": [],
                })

    all_companies = list(companies.values())
    sectors = sorted({entry["sector"] for entry in all_companies if entry["sector"]}, key=str.casefold)
    cities = sorted({
        value
        for entry in all_companies
        for value in ((entry.get("profile") or {}).get("office_cities") or [])
    }, key=str.casefold)

    filtered = []
    for entry in all_companies:
        profile = entry.get("profile") or {}
        office_cities = profile.get("office_cities") or []
        if sector and entry["sector"].casefold() != sector.casefold():
            continue
        if city and not any(city.casefold() == office.casefold() for office in office_cities):
            continue
        profile_search = " ".join([
            entry["name"], entry["sector"], profile.get("about", ""),
            " ".join(profile.get("aliases", [])), " ".join(profile.get("products", [])),
            " ".join(office_cities),
        ]).casefold()
        profile_match = bool(terms) and all(term in profile_search for term in terms)
        matching_jobs = []
        for job in entry["jobs"]:
            if not _job_matches_facets(job, filters, now):
                continue
            job_search = " ".join(
                str(job.get(key, ""))[:3000]
                for key in ("title", "company", "location", "industry", "team", "work_type", "level", "description")
            ).casefold()
            if terms and not profile_match and not all(term in job_search for term in terms):
                continue
            matching_jobs.append(job | {"_search_score": _job_relevance(job, terms)})
        has_job_filter = any(key in filters for key in ("posted", "experience", "employment", "workplace"))
        if terms and not profile_match and not matching_jobs:
            continue
        if has_job_filter and not matching_jobs:
            continue
        entry["jobs"] = matching_jobs if terms or has_job_filter else entry["jobs"]
        if filters.get("sort") == "recent":
            entry["jobs"].sort(key=lambda item: _job_posted_at(item) or datetime.datetime.min.replace(tzinfo=datetime.timezone.utc), reverse=True)
        elif terms:
            entry["jobs"].sort(key=lambda item: (-item.get("_search_score", 0), str(item.get("title", "")).casefold()))
        else:
            entry["jobs"].sort(key=lambda item: (str(item.get("title", "")).casefold(), str(item.get("location", "")).casefold()))
        entry["search_score"] = max(10 if profile_match else 0, max((job.get("_search_score", 0) for job in entry["jobs"]), default=0))
        filtered.append(entry)

    if filters.get("sort") == "recent":
        filtered.sort(key=lambda item: max((_job_posted_at(job) or datetime.datetime.min.replace(tzinfo=datetime.timezone.utc) for job in item["jobs"]), default=datetime.datetime.min.replace(tzinfo=datetime.timezone.utc)), reverse=True)
    elif terms:
        filtered.sort(key=lambda item: (-item.get("search_score", 0), item["sector"].casefold(), item["name"].casefold()))
    else:
        filtered.sort(key=lambda item: (item["sector"].casefold(), item["name"].casefold()))
    total_companies = len(filtered)
    page_size = 24
    total_pages = max(1, (total_companies + page_size - 1) // page_size)
    page_number = min(max(1, page_number), total_pages)
    start = (page_number - 1) * page_size
    page_companies = filtered[start:start + page_size]
    visible_jobs = sum(len(item["jobs"]) for item in page_companies)

    def option_items(values, selected, label):
        options = [f'<option value="">{escape(label)}</option>']
        for item in values:
            value, display = item if isinstance(item, tuple) else (item, item)
            selected_attr = " selected" if value.casefold() == selected.casefold() else ""
            options.append(f'<option value="{escape(value, quote=True)}"{selected_attr}>{escape(display)}</option>')
        return "".join(options)

    page = HIRING_PAGE.replace("<!--QUERY-->", escape(query, quote=True))
    page = page.replace("<!--REFRESHING-->", "true" if feed.get("refreshing") else "false")
    personal_note = (
        '<p class="search-note" role="status">Showing live roles that match evidence in your latest saved resume. Fit signals are not a hiring probability; no 80% hiring estimate is available.</p>'
        if personalized else ""
    )
    page = page.replace("<!--PERSONALIZATION-NOTE-->", personal_note)
    page = page.replace("<!--SECTORS-->", option_items(sectors, sector, "All work areas"))
    page = page.replace("<!--CITIES-->", option_items(cities, city, "All office cities"))
    page = page.replace("<!--POSTED-->", option_items([("day", "Past 24 hours"), ("week", "Past week"), ("month", "Past month")], filters.get("posted", ""), "Any date"))
    page = page.replace("<!--EXPERIENCE-->", option_items([("internship", "Internship"), ("entry", "Entry level"), ("associate", "Associate"), ("mid", "Mid-senior"), ("senior", "Senior")], filters.get("experience", ""), "Any experience"))
    page = page.replace("<!--EMPLOYMENT-->", option_items([("full-time", "Full-time"), ("part-time", "Part-time"), ("contract", "Contract"), ("internship", "Internship"), ("temporary", "Temporary")], filters.get("employment", ""), "Any type"))
    page = page.replace("<!--WORKPLACE-->", option_items([("remote", "Remote"), ("hybrid", "Hybrid"), ("onsite", "On-site")], filters.get("workplace", ""), "Any workplace"))
    page = page.replace("<!--SORT-->", option_items([("relevance", "Most relevant"), ("recent", "Most recent")], filters.get("sort", "relevance"), "Sort: relevance"))

    stamp = feed.get("fetched_at")
    if stamp:
        fetched = datetime.datetime.fromtimestamp(stamp, datetime.timezone.utc).strftime("%d %b %Y · %H:%M UTC")
        freshness_text = (
            "Updating feeds in the background; showing the latest snapshot."
            if feed.get("refreshing") else
            "Cached listings; check the source posting for current status."
            if feed.get("cached") else "New listings fetched from public job feeds."
        )
        freshness = f'<aside class="fresh"><b>Feed snapshot · {escape(fetched)}</b>{escape(freshness_text)} Open the source posting to confirm it is still active.</aside>'
    elif feed.get("refreshing"):
        freshness = '<aside class="fresh"><b>Checking live job feeds</b>Company profiles are ready now; current listings will appear as soon as the feeds finish updating.</aside>'
    else:
        freshness = '<aside class="fresh"><b>Job feeds are temporarily unavailable</b>Try again later. No resume content is sent to job providers.</aside>'
    page = page.replace("<!--FRESHNESS-->", freshness)

    if feed.get("unavailable") or (feed.get("refreshing") and not feed.get("jobs")):
        notice = (
            '<section class="unavailable" role="status">Live job feeds are refreshing in the background. '
            'Company profiles are available now; the page will update when listings arrive. Open official careers pages to check current roles.</section>'
            if feed.get("refreshing") else
            '<section class="unavailable" role="status">Live job feeds could not be reached. '
            'The company directory is shown below, but current openings and role titles are not verified. '
            'Use each official careers page to check availability. Your resume content is not used on this page.</section>'
        )
        if personalized:
            results = (
                '<section class="unavailable" role="status">Live job feeds are refreshing. Resume-matched openings will appear automatically when the update finishes. Your resume is not sent to job providers.</section>'
                if feed.get("refreshing") else
                '<section class="unavailable" role="status">Live job feeds could not be reached, so no resume-matched openings can be shown right now. Your resume is not sent to job providers.</section>'
            )
        elif not filtered:
            results = notice + '<section class="empty" role="status">No company profiles match these filters.</section>'
        else:
            groups = {}
            for entry in page_companies:
                groups.setdefault(entry["sector"], []).append(entry)
            group_html = []
            for group_name, entries in groups.items():
                group_html.append(
                    f'<section class="sector-group"><h2 class="sector-title">{escape(group_name)} '
                    f'<span>{len(entries)}</span></h2><div class="company-grid">'
                )
                group_html.extend(_render_hiring_company(entry) for entry in entries)
                group_html.append("</div></section>")
            results = notice + f'<div class="results-head"><h2>{total_companies} company profiles</h2>' \
                '<p>No current role data is available in this session.</p></div>' + "".join(group_html)
    elif not filtered:
        empty_message = (
            "No live listings matched the roles and evidence in your latest saved resume. This does not estimate hiring probability."
            if personalized else "No currently listed companies match these filters. Clear a filter or try another search."
        )
        results = f'<section class="empty" role="status">{empty_message}</section>'
    else:
        groups = {}
        for entry in page_companies:
            groups.setdefault(entry["sector"], []).append(entry)
        group_html = []
        for group_name, entries in groups.items():
            group_html.append(
                f'<section class="sector-group"><h2 class="sector-title">{escape(group_name)} '
                f'<span>{len(entries)}</span></h2><div class="company-grid">'
            )
            group_html.extend(_render_hiring_company(entry) for entry in entries)
            group_html.append("</div></section>")
        summary = (
            f'<div class="results-head"><h2>{total_companies} '
            f'{"company" if total_companies == 1 else "companies"} with {"resume-matched " if personalized else ""}listed openings</h2>'
            f'<p>{visible_jobs} roles on this page · {feed.get("source_count", 0)} employer boards + '
            f'{feed.get("feed_sources", 0)} public feeds checked</p></div>'
        )
        pagination = ""
        if total_pages > 1:
            params = {"q": query, "sector": sector, "city": city} | filters
            controls = []
            if page_number > 1:
                previous = escape(urlencode(params | {"page": page_number - 1}), quote=True)
                controls.append(f'<a href="/hiring?{previous}">← Previous</a>')
            controls.append(f"<span>Page {page_number} of {total_pages}</span>")
            if page_number < total_pages:
                following = escape(urlencode(params | {"page": page_number + 1}), quote=True)
                controls.append(f'<a href="/hiring?{following}">Next →</a>')
            pagination = '<nav class="pagination" aria-label="Company pages">' + "".join(controls) + "</nav>"
        results = summary + "".join(group_html) + pagination
    return page.replace("<!--HIRING-RESULTS-->", results)


def _render_hiring_company(entry):
    profile = entry.get("profile") or {}
    name = escape(entry["name"])
    logo_slug = profile.get("logo", "")
    if logo_slug in AVAILABLE_LOGOS:
        logo = (
            f'<span class="logo"><img src="/logos/{escape(logo_slug, quote=True)}.svg" '
            f'alt="" loading="lazy" width="26" height="26"></span>'
        )
    else:
        initials = "".join(
            part[0] for part in entry["name"].replace("&", " ").split()[:2] if part
        )[:3].upper() or "•"
        logo = f'<span class="logo" aria-hidden="true">{escape(initials)}</span>'
    jobs = entry["jobs"]
    office_cities = profile.get("office_cities") or []
    offices = ", ".join(office_cities) if office_cities else "Not included in the job feed"
    about = profile.get("about") or (
        "H!red has not verified a company profile for this feed listing yet. "
        "Use the original job post to learn about the employer."
    )
    products = profile.get("products") or []
    products_html = "".join(
        f'<span class="product">{escape(value)}</span>' for value in products
    ) or '<span class="product">Not listed in feed</span>'

    website = profile.get("website", "")
    parsed_website = urlparse(website)
    company_link = (
        f'<a class="company-link" href="{escape(website, quote=True)}" target="_blank" '
        'rel="noopener noreferrer">Company website ↗</a>'
        if parsed_website.scheme == "https" and parsed_website.hostname else ""
    )
    careers = profile.get("careers", "")
    parsed_careers = urlparse(careers)
    careers_link = (
        f'<a class="company-link" href="{escape(careers, quote=True)}" target="_blank" '
        'rel="noopener noreferrer">Check current openings ↗</a>'
        if parsed_careers.scheme == "https" and parsed_careers.hostname else ""
    )

    job_rows = []
    role_preview = "".join(
        f'<span class="role-pill">{escape(str(job.get("title", "Role") or "Role")[:200])}</span>'
        for job in jobs[:3]
    )
    role_preview_html = (
        f'<div class="role-preview"><span class="meta-label">Hiring for</span><div>{role_preview}</div></div>'
        if role_preview else ""
    )
    for job in jobs[:40]:
        title = escape(str(job.get("title", "Role") or "Role")[:200])
        location = escape(str(job.get("location", "Location not specified") or "Location not specified")[:200])
        source = escape(str(job.get("source", "Public job feed"))[:80])
        availability = escape(str(job.get("availability", "Verify listing at source"))[:120])
        work_type = escape(str(job.get("work_type", ""))[:100])
        level = escape(str(job.get("level", ""))[:80])
        salary = escape(str(job.get("salary", ""))[:120])
        posted_raw = str(job.get("posted", ""))[:40]
        posted_at = _job_posted_at(job)
        posted = posted_at.strftime("%d %b %Y") if posted_at else (posted_raw if posted_raw and not posted_raw.isdigit() else "Date not supplied")
        job_url = str(job.get("url", ""))
        parsed = urlparse(job_url)
        link = (
            f'<a class="job-link" href="{escape(job_url, quote=True)}" target="_blank" '
            'rel="noopener noreferrer">Open original listing ↗</a>'
            if parsed.scheme == "https" and parsed.hostname else ""
        )
        tags = [value for value in (work_type, level, salary, source, availability) if value]
        tags_html = "".join(f'<span class="job-tag">{value}</span>' for value in tags)
        job_rows.append(
            f'<article class="job"><h4>{title}</h4><p class="job-meta">{location} · posted {escape(posted)}</p>'
            f'<div class="job-tags">{tags_html}</div>{link}</article>'
        )
    additional = (
        f'<p class="job-meta">Showing the first 40 of {len(jobs)} listings for this company.</p>'
        if len(jobs) > 40 else ""
    )
    no_live_roles = (
        '<p class="job-meta">Current roles could not be verified from live feeds. Check the official careers page.</p>'
        if not jobs else ""
    )
    return (
        f'<article class="company"><div class="company-head">{logo}<div class="company-name"><h3>{name}</h3>'
        f'<p>{escape(entry["sector"])}</p></div><span class="open-count">{len(jobs)} '
        f'{"role" if len(jobs) == 1 else "roles"}</span></div>'
        f'<p class="company-about">{escape(about)}</p><div class="meta">'
        f'{role_preview_html}'
        f'<div class="meta-line"><span class="meta-label">Office cities</span><span>{escape(offices)}</span></div>'
        f'<div class="meta-line"><span class="meta-label">Products</span><span class="products">{products_html}</span></div>'
        f'</div>{company_link}{careers_link}<details class="roles"><summary>Open roles and details</summary>'
        f'{no_live_roles}{"".join(job_rows)}{additional}</details></article>'
    )


def _sanitize_roles(roles):
    if not isinstance(roles, list) or len(roles) > 20:
        raise ValueError("Invalid saved role data.")
    clean = []
    for role in roles:
        if not isinstance(role, dict):
            raise ValueError("Invalid saved role data.")
        title = str(role.get("title", ""))[:100]
        evidence = role.get("evidence", [])
        companies = role.get("companies", [])
        if not title or not isinstance(evidence, list) or not isinstance(companies, list):
            raise ValueError("Invalid saved role data.")
        safe_companies = []
        for company in companies[:10]:
            if not isinstance(company, dict):
                continue
            name = str(company.get("name", ""))[:80]
            url = str(company.get("url", ""))[:2000]
            parsed = urlparse(url)
            if name and parsed.scheme == "https" and parsed.hostname in CAREER_HOSTS:
                safe_companies.append({"name": name, "url": url})
        clean_role = {"title": title, "evidence": [str(x)[:100] for x in evidence[:30]], "companies": safe_companies}
        score = role.get("semantic_score")
        if isinstance(score, (int, float)) and -1 <= score <= 1:
            clean_role["semantic_score"] = round(float(score), 4)
        clean.append(clean_role)
    return clean


def _compact_live_jobs(result):
    if not isinstance(result, dict):
        return None
    clean = {key: result.get(key) for key in ("unavailable", "source_count", "feed_sources", "company_count", "fetched_at", "ml_ranked")}
    clean["jobs"] = []
    for job in result.get("jobs", [])[:30]:
        if not isinstance(job, dict):
            continue
        url = str(job.get("url", ""))[:2000]
        parsed = urlparse(url)
        matched = job.get("matched_role") if isinstance(job.get("matched_role"), dict) else {}
        clean["jobs"].append({
            "title": str(job.get("title", ""))[:200],
            "company": str(job.get("company", ""))[:100],
            "location": str(job.get("location", ""))[:200],
            "posted": str(job.get("posted", ""))[:40],
            "url": url if parsed.scheme == "https" and parsed.hostname else "",
            "industry": str(job.get("industry", ""))[:160],
            "work_type": str(job.get("work_type", ""))[:100],
            "level": str(job.get("level", ""))[:80],
            "salary": str(job.get("salary", ""))[:120],
            "source": str(job.get("source", ""))[:80],
            "availability": str(job.get("availability", ""))[:120],
            "matched_role": {
                "title": str(matched.get("title", ""))[:100],
                "evidence": [str(value)[:100] for value in matched.get("evidence", [])[:20]],
            },
            "semantic_score": job.get("semantic_score") if isinstance(job.get("semantic_score"), (int, float)) else None,
        })
    return clean


def _render_results(report, roles, page=None, session=None, live_jobs=None, ml_active=False, xyz_findings=None, saved_id=None):
    page = page or PAGE
    cards = []
    for role in roles:
        links = " ".join(
            f'<a href="{escape(company["url"], quote=True)}" target="_blank" rel="noopener noreferrer">{escape(company["name"])} careers ↗</a>'
            for company in role["companies"]
        )
        evidence = ", ".join(role["evidence"]) or ("Semantic match to resume content" if role.get("semantic_score") is not None else "")
        score = f'<p>Neural text similarity: {role["semantic_score"]:.2f} <span class="note">(not a hiring probability)</span></p>' if role.get("semantic_score") is not None else ""
        cards.append(f'<article class="role"><h3>{escape(role["title"])}</h3><p>Resume evidence: {escape(evidence)}</p>{score}<div class="links">{links}</div></article>')
    saved_message = (
        f'<p class="saved-confirmation" role="status">This resume and its results were saved encrypted on this device. '
        f'<a href="/resume/{saved_id}">Download your saved resume</a> · <a href="/history">View saved analyses</a></p>'
        if saved_id else ""
    )
    engine = "Pretrained neural semantic ranking is active." if ml_active else "Neural model not installed; transparent keyword rules are active."
    xyz_findings = xyz_findings or []
    xyz_rows = []
    for item in xyz_findings:
        dimensions = " · ".join(
            f'{label}: {"detected" if item[key] else "not detected"}'
            for label, key in (("Result (X)", "result"), ("Measure (Y)", "measure"), ("Method (Z)", "method"))
        )
        xyz_rows.append(f'<article class="role"><h3>{escape(item["source"])}</h3><p>{escape(item["text"])}</p><p class="note">{escape(dimensions)}</p></article>')
    xyz_rows_html = "".join(xyz_rows) or '<p class="note">No experience or project statements were detected to check.</p>'
    xyz_panel = (
        '<section class="result xyz"><p class="eyebrow">XYZ IMPACT CHECK</p>'
        f'<p>{escape(xyz_conclusion(xyz_findings))}</p>'
        '<p class="note">This transparent text check looks for an outcome (X), a measure (Y), and how it was done (Z). It does not verify the truth of resume claims or predict hiring. Never invent metrics.</p>'
        f'{xyz_rows_html}</section>'
    )
    result = f'<section class="result"><p class="eyebrow">YOUR RESUME REVIEW</p><p class="report">{escape(report)}</p><p class="note">{engine} Similarity scores measure text relevance, not a hiring probability. Links open official company career searches.</p><h2>Potential job directions</h2>{"".join(cards) or "<p>No role matches could be confidently identified from this resume.</p>"}{saved_message}<p class="privacy">Your uploaded file was processed locally; its temporary working copy was removed after analysis.</p></section>{xyz_panel}'
    if live_jobs is not None:
        result = result.replace("<h2>Potential job directions</h2>", "<h2>Potential job directions</h2>" + _render_live_jobs(live_jobs))
    return page.replace("<!--RESULTS-->", result)


def _render_live_jobs(result):
    if result.get("refreshing") and not result.get("jobs"):
        return '<div class="live" role="status"><h3>Live openings</h3><p>Job feeds are updating in the background. Resume analysis is complete; matched postings will appear after the next page visit. Your resume text is never sent to job providers.</p></div>'
    if result.get("unavailable"):
        return '<p class="note">Live listings are temporarily unavailable. Your resume was not sent to the job providers; try again later.</p>'
    jobs = result.get("jobs", [])
    stamp = result.get("fetched_at")
    import datetime
    fetched = datetime.datetime.fromtimestamp(stamp, datetime.timezone.utc).strftime("%Y-%m-%d %H:%M UTC") if stamp else ""
    if not jobs:
        return f'<div class="live"><h3>Live openings</h3><p>No matching listings were found. Checked {result.get("source_count", 0)} employer boards and {result.get("feed_sources", 0)} public remote feeds · {escape(fetched)}. Matching ran locally using resume evidence.</p></div>'
    cards = []
    for job in jobs:
        evidence = ", ".join(job["matched_role"].get("evidence", [])) or job["matched_role"]["title"]
        score = f' · neural similarity {job["semantic_score"]:.2f}' if job.get("semantic_score") is not None else ""
        source = escape(job.get("source", "Public job feed"))
        industry = escape(job.get("industry", ""))
        availability = escape(job.get("availability", "Verify this listing at its source."))
        cards.append(f'<article class="role livejob"><h3>{escape(job["title"])}</h3><p>{escape(job["company"])} · {escape(job["location"])} · resume match: {escape(job["matched_role"]["title"])}{escape(score)}</p><p>Evidence: {escape(evidence)} · {industry}</p><p class="note">{source} · {availability}</p><a href="{escape(job["url"], quote=True)}" target="_blank" rel="noopener noreferrer">View original posting ↗</a></article>')
    ranking = "Pretrained neural ranking ran locally; score is text similarity only." if result.get("ml_ranked") else "Rule-based ranking ran locally; relevance is not a hiring probability."
    return f'<div class="live"><h3>Live openings</h3><p class="note">Checked {result.get("source_count", 0)} employer boards and {result.get("feed_sources", 0)} public remote feeds · {result.get("company_count", 0)} company names in source data · {escape(fetched)}. Recent listings can expire; verify before applying. {ranking}</p>{"".join(cards)}</div>'


def main():
    parser = argparse.ArgumentParser(description="Run H!red locally")
    parser.add_argument("--host", default="127.0.0.1", help="Keep loopback binding; accounts use local HTTP without TLS")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    if args.host not in {"127.0.0.1", "localhost", "::1"}:
        parser.error("Accounts require loopback-only access; remote/LAN binding is disabled.")
    storage.initialize()
    storage.DATA_DIR.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        filename=str(storage.DATA_DIR / "hired-server.log"),
        level=logging.ERROR,
        format="%(asctime)s %(levelname)s %(message)s",
        encoding="utf-8",
    )
    if MODEL_DIR.is_dir():
        threading.Thread(target=get_ranker, name="hired-model-warmup", daemon=True).start()
    import uvicorn
    from hired.asgi import application
    print(f"H!red runs at http://{args.host}:{args.port}")
    uvicorn.run(application, host=args.host, port=args.port, workers=1,
                access_log=False, proxy_headers=False, limit_concurrency=128,
                timeout_keep_alive=5)


if __name__ == "__main__":
    main()
