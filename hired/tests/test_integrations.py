import json

from hired import integrations
from hired.app import _render_live_jobs


class FakeResponse:
    status = 200

    def __init__(self, payload):
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self, size=-1):
        return self.payload[:size]


def test_greenhouse_feed_normalizes_and_rejects_external_apply_url(monkeypatch):
    payload = json.dumps({"jobs": [
        {"title": "Software Engineer", "location": {"name": "Remote"}, "content": "Python APIs", "absolute_url": "https://boards.greenhouse.io/acme/jobs/42"},
        {"title": "Unsafe", "location": {"name": "Remote"}, "absolute_url": "https://evil.example/apply"},
    ]}).encode()
    monkeypatch.setattr(integrations, "urlopen", lambda *args, **kwargs: FakeResponse(payload))
    jobs = integrations._fetch_board("Acme", "greenhouse", "acme")
    assert len(jobs) == 1
    assert jobs[0]["company"] == "Acme"
    assert jobs[0]["location"] == "Remote"


def test_lever_feed_matches_locally_without_sending_resume_terms(monkeypatch):
    payload = json.dumps([{
        "text": "Software Engineer",
        "categories": {"location": "Remote"},
        "descriptionPlain": "Build Python software.",
        "hostedUrl": "https://jobs.lever.co/acme/123",
        "createdAt": 123456,
    }]).encode()
    seen = []

    def fake_urlopen(request, timeout):
        seen.append(request.full_url)
        return FakeResponse(payload)

    monkeypatch.setattr(integrations, "urlopen", fake_urlopen)
    monkeypatch.setattr(integrations, "_cache", {"time": 0, "jobs": [], "sources": 0})
    monkeypatch.setattr(integrations, "BOARDS", (("Acme", "lever", "acme"),))
    result = integrations.find_live_jobs([{"title": "Software Developer", "evidence": ["Python"]}])
    assert result["source_count"] == 1
    assert len(result["jobs"]) == 1
    assert result["jobs"][0]["matched_role"]["evidence"] == ["Python"]
    assert all("Python" not in url for url in seen)


def test_feed_fetch_failure_is_nonfatal(monkeypatch):
    def fail(*args, **kwargs):
        raise TimeoutError("offline")

    monkeypatch.setattr(integrations, "urlopen", fail)
    monkeypatch.setattr(integrations, "_cache", {"time": 0, "jobs": [], "sources": 0})
    monkeypatch.setattr(integrations, "BOARDS", (("Acme", "lever", "acme"),))
    result = integrations.find_live_jobs([{"title": "Data Analyst", "evidence": ["SQL"]}])
    assert result["unavailable"] is True
    assert result["jobs"] == []


def test_no_role_means_no_external_request(monkeypatch):
    monkeypatch.setattr(integrations, "urlopen", lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("network called")))
    assert integrations.find_live_jobs([])["jobs"] == []


def test_live_job_output_escapes_feed_content_and_disclaims_probability():
    rendered = _render_live_jobs({
        "jobs": [{
            "title": "<script>alert(1)</script>", "company": "Example",
            "location": "Remote", "url": "https://jobs.lever.co/example/1",
            "matched_role": {"title": "Developer", "evidence": ["Python"]},
        }],
        "source_count": 1, "fetched_at": 0,
    })
    assert "<script>" not in rendered
    assert "&lt;script&gt;" in rendered
    assert "not a hiring probability" in rendered


def test_login_throttle_blocks_repeated_failures(monkeypatch):
    from hired import app
    from hired.app import Handler

    app.LOGIN_FAILURES.clear()
    monkeypatch.setattr("hired.app.storage.authenticate", lambda username, password: None)
    handler = object.__new__(Handler)
    for _ in range(5):
        assert handler._authenticate_limited("student", "bad-password") is None
    import pytest
    with pytest.raises(ValueError, match="Too many attempts"):
        handler._authenticate_limited("student", "bad-password")
    app.LOGIN_FAILURES.clear()
