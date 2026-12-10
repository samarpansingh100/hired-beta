"""Actual HTTP requests against two independent Uvicorn processes."""
import os
import re
import secrets
import socket
import subprocess
import sys
import time

import httpx


def test_login_restart_and_cross_process_logout(tmp_path):
    env = os.environ.copy()
    env["HIRED_DATA_DIR"] = str(tmp_path)
    keyfile = tmp_path / "session.key"
    keyfile.write_bytes(secrets.token_bytes(32))
    env["HIRED_SESSION_KEY_FILE"] = str(keyfile)
    processes = []

    def start(port=None):
        if port is None:
            with socket.socket() as sock:
                sock.bind(("127.0.0.1",0))
                port = sock.getsockname()[1]
        process = subprocess.Popen([sys.executable,"-m","uvicorn","hired.asgi:application","--host","127.0.0.1","--port",str(port),"--no-access-log"],env=env,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        processes.append(process)
        url = f"http://127.0.0.1:{port}"
        for _ in range(100):
            try:
                if httpx.get(url+"/healthz",timeout=.5).status_code == 200:
                    return process,port,url
            except httpx.HTTPError:
                pass
            assert process.poll() is None, "Child server exited during startup"
            time.sleep(.05)
        raise AssertionError("Child server did not start")

    def csrf(response):
        return re.search(r'name="csrf" value="([^"]+)"',response.text)[1]

    try:
        first,port,url_a = start()
        second,_,url_b = start()
        with httpx.Client(follow_redirects=False) as browser:
            token = csrf(browser.get(url_a+"/register"))
            response = browser.post(url_a+"/register",data={"csrf":token,"username":"restart@example.test","password":"long-test-password-value"})
            assert response.status_code == 303
            assert "Restart" in browser.get(url_b+"/history").text
            first.terminate(); first.wait(timeout=10)
            _,_,url_a = start(port)
            history = browser.get(url_a+"/history")
            assert "Restart" in history.text
            old_cookie = browser.cookies.get("hired_session")
            assert browser.post(url_b+"/logout",data={"csrf":csrf(history)}).status_code == 303
            response = httpx.get(url_a+"/history",headers={"Cookie":"hired_session="+old_cookie})
            assert "Sign in from the home page" in response.text
    finally:
        for process in processes:
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=10)
