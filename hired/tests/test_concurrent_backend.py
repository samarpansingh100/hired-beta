import asyncio
import time

import httpx
import pytest

from hired import app, storage
from hired.asgi import create_app


@pytest.fixture
def isolated_app(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "DATA_DIR", tmp_path)
    monkeypatch.setattr(storage, "DB_PATH", tmp_path / "load.sqlite3")
    monkeypatch.setattr(app, "SESSIONS", {})
    return create_app()


def test_50_simultaneous_page_requests(isolated_app):
    async def scenario():
        async with isolated_app.router.lifespan_context(isolated_app):
            transport = httpx.ASGITransport(app=isolated_app)
            async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
                started = time.perf_counter()
                responses = await asyncio.gather(*[
                    client.get(["/", "/login", "/register", "/history"][i % 4]) for i in range(50)
                ])
                elapsed = time.perf_counter() - started
                assert all(r.status_code == 200 for r in responses)
                assert (await client.get("/healthz")).status_code == 200
                print(f"50 concurrent page requests completed in {elapsed:.3f}s")
    asyncio.run(scenario())


def test_busy_analysis_preserves_navigation_and_recovers(isolated_app, monkeypatch):
    import threading
    release = threading.Event()
    started = threading.Event()
    def slow_analysis(handler):
        started.set()
        release.wait(timeout=5)
        handler._respond("Completed test analysis", 200)
    from hired.asgi import ApplicationRequest
    monkeypatch.setattr(ApplicationRequest, "_analyze", slow_analysis)

    async def scenario():
        async with isolated_app.router.lifespan_context(isolated_app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=isolated_app), base_url="http://localhost") as client:
                tasks = [asyncio.create_task(client.post("/analyze", content=b"test")) for _ in range(2)]
                try:
                    for _ in range(100):
                        if isolated_app.state.active["analysis"] == 2 and started.is_set():
                            break
                        await asyncio.sleep(.01)
                    assert isolated_app.state.active["analysis"] == 2
                    response = await client.post("/analyze", content=b"test")
                    assert response.status_code == 503 and response.headers["retry-after"] == "3"
                    assert (await client.get("/login")).status_code == 200
                    assert (await client.get("/healthz")).status_code == 200
                finally:
                    release.set()
                    await asyncio.gather(*tasks)
                assert (await client.post("/analyze", content=b"test")).status_code == 200
                assert isolated_app.state.active["analysis"] == 0
    asyncio.run(scenario())
