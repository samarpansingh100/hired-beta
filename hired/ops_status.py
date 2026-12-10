"""Read-only local health board for H!red; no application data is queried."""
import argparse
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import subprocess
import threading
import time
from urllib.request import ProxyHandler, build_opener

HOST = "127.0.0.1"
APP = "http://127.0.0.1:8770"
PG = Path("D:/HiredDev/Postgres/pgsql/bin/pg_isready.exe")
ROOT = Path(__file__).with_name("ops_board")
_lock = threading.Lock()
_last = 0
_snapshot = {}
_events = []
_ps = r"""$ErrorActionPreference='Stop'; try {$found=Get-CimInstance Win32_Process -Filter "Name='python.exe' OR Name='python3.13.exe'" | Where-Object { $_.CommandLine -match '(?i)D:\\H!red\\' -and $_.CommandLine -match ' -m hired\.worker(\s|$)' }; if (@($found).Count -gt 0) {exit 0} else {exit 1}} catch {exit 2}"""


def probe(command):
    try:
        return subprocess.run(command, timeout=3, capture_output=True,
                              creationflags=subprocess.CREATE_NO_WINDOW).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return None


def snapshot():
    global _last, _snapshot
    with _lock:
        now = time.monotonic()
        if now - _last < 5 and _snapshot:
            return _snapshot
        start = time.perf_counter()
        try:
            with build_opener(ProxyHandler({})).open(APP + "/healthz", timeout=1) as response:
                app = response.status == 200 and response.read(32).strip() == b"ok"
            latency = round((time.perf_counter() - start) * 1000)
        except OSError:
            app, latency = False, None
        pg = probe([str(PG), "-q", "-h", HOST, "-p", "55432", "-t", "2"])
        worker = probe(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", _ps])
        state = {"app": app, "postgres": pg, "worker": worker}
        stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
        old = _snapshot.get("state", {})
        for service, value in state.items():
            if service not in old or old[service] != value:
                _events.insert(0, {"service": service, "value": value, "at": stamp})
        del _events[12:]
        _snapshot = {"state": state, "checked": stamp, "app_ms": latency, "events": list(_events)}
        _last = time.monotonic()
        return _snapshot


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def setup(self):
        super().setup()
        self.connection.settimeout(4)

    def do_GET(self):
        if self.headers.get("Host") != f"{HOST}:{self.server.server_port}":
            self.send_error(403)
            return
        if self.path == "/status.json":
            payload, kind = json.dumps(snapshot()).encode(), "application/json"
        elif self.path == "/":
            payload, kind = (ROOT / "index.html").read_bytes(), "text/html; charset=utf-8"
        elif self.path == "/board.js":
            payload, kind = (ROOT / "board.js").read_bytes(), "text/javascript; charset=utf-8"
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'self'; style-src 'unsafe-inline'; connect-src 'self'; base-uri 'none'; frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(payload)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port",type=int,default=8772)
    args = parser.parse_args()
    with HTTPServer((HOST,args.port),Handler) as server:
        print(f"H!red Live Status: http://{HOST}:{server.server_port}/",flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
