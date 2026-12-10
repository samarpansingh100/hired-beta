"""Fetch public job feeds, then match them locally against resume evidence."""

from concurrent.futures import ThreadPoolExecutor, as_completed
from html import unescape
from html.parser import HTMLParser
import json
from pathlib import Path
import re
import threading
import time
from urllib.request import HTTPRedirectHandler, Request, build_opener, urlopen
from urllib.parse import urlencode, urlparse


CATALOG_PATH = Path(__file__).with_name("data") / "company_catalog.json"
with CATALOG_PATH.open(encoding="utf-8") as _catalog_file:
    COMPANY_CATALOG = json.load(_catalog_file)["companies"]
PROFILE_PATH = Path(__file__).with_name("data") / "company_profiles.json"
with PROFILE_PATH.open(encoding="utf-8") as _profile_file:
    COMPANY_PROFILES = json.load(_profile_file)["profiles"]
if not isinstance(COMPANY_CATALOG, list) or any(
    not isinstance(item, dict)
    or item.get("provider") not in {"greenhouse", "lever"}
    or not isinstance(item.get("board"), str)
    or not re.fullmatch(r"[a-z0-9-]{1,80}", item["board"])
    for item in COMPANY_CATALOG
):
    raise ValueError("Invalid company board catalog.")
BOARDS = tuple((item["name"], item["provider"], item["board"]) for item in COMPANY_CATALOG)
COMPANY_SECTORS = {(item["provider"], item["board"]): item["sector"] for item in COMPANY_CATALOG}
MAX_RESPONSE_BYTES = 3_000_000
MAX_FEED_BYTES = 8_000_000
REQUEST_TIMEOUT_SECONDS = 4
CACHE_TTL_SECONDS = 4 * 60 * 60
FAILED_REFRESH_RETRY_SECONDS = 60
_cache = {"time": 0.0, "jobs": [], "sources": 0, "feed_sources": 0}
_cache_lock = threading.Lock()
_refresh_lock = threading.Lock()
_refresh_running = False


class _TextOnly(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.hidden_depth = 0

    def handle_starttag(self, tag, attrs):
        if tag.lower() in {"script", "style"}:
            self.hidden_depth += 1

    def handle_endtag(self, tag):
        if tag.lower() in {"script", "style"} and self.hidden_depth:
            self.hidden_depth -= 1

    def handle_data(self, data):
        if not self.hidden_depth:
            self.parts.append(data)


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_DEFAULT_URLOPEN = urlopen
_SAFE_OPENER = build_opener(_NoRedirect())


def _plain(value, limit):
    if not isinstance(value, str):
        return ""
    parser = _TextOnly()
    try:
        parser.feed(value)
        text = " ".join(parser.parts)
    except Exception:
        text = re.sub(r"<[^>]*>", " ", value)
    return re.sub(r"\s+", " ", unescape(text)).strip()[:limit]


def _https_url(value, allowed_hosts=None):
    if not isinstance(value, str) or len(value) > 2000:
        return ""
    parsed = urlparse(value)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        return ""
    if allowed_hosts is not None and parsed.hostname.lower() not in allowed_hosts:
        return ""
    return value


def _request_json(url, max_bytes):
    request = Request(url, headers={"Accept": "application/json", "User-Agent": "HiredLocal/1.0"})
    # Preserve the module-level hook for isolated caller tests; normal requests
    # reject redirects so a provider cannot turn this client into an SSRF proxy.
    response_context = (
        urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS)
        if urlopen is not _DEFAULT_URLOPEN
        else _SAFE_OPENER.open(request, timeout=REQUEST_TIMEOUT_SECONDS)
    )
    with response_context as response:
        if response.status != 200:
            return None
        payload = response.read(max_bytes + 1)
    if len(payload) > max_bytes:
        return None
    return json.loads(payload.decode("utf-8"))


def _fetch_board(company, provider, board):
    if provider == "greenhouse":
        url = f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs?content=true"
    elif provider == "lever":
        url = f"https://api.lever.co/v0/postings/{board}?mode=json"
    else:
        return []
    data = _request_json(url, MAX_RESPONSE_BYTES)
    if data is None:
        return None
    jobs = data.get("jobs", []) if provider == "greenhouse" and isinstance(data, dict) else data
    if not isinstance(jobs, list):
        return []
    normalized = []
    for item in jobs[:1000]:
        if not isinstance(item, dict):
            continue
        if provider == "greenhouse":
            title = item.get("title", "")
            location_data = item.get("location")
            location = location_data.get("name", "") if isinstance(location_data, dict) else ""
            description = item.get("content", "")
            link = item.get("absolute_url", "")
            posted = item.get("updated_at", "")
            work_type = ""
            team = ", ".join(
                _plain(value.get("name", ""), 80)
                for value in (item.get("departments") or [])[:4]
                if isinstance(value, dict)
            )
        else:
            categories = item.get("categories") or {}
            if not isinstance(categories, dict):
                categories = {}
            title = item.get("text", "")
            location = categories.get("location", "")
            description = item.get("descriptionPlain", "")
            link = item.get("hostedUrl", "")
            posted = item.get("createdAt", "")
            work_type = _plain(categories.get("commitment", ""), 80)
            team = _plain(categories.get("team", ""), 100)
        link = _https_url(link, {"boards.greenhouse.io", "job-boards.greenhouse.io", "jobs.lever.co", "jobs.eu.lever.co"})
        if not link:
            continue
        normalized.append({
            "company": _plain(company, 100),
            "industry": COMPANY_SECTORS.get((provider, board), "Unspecified"),
            "title": _plain(title, 200),
            "location": _plain(location, 200),
            "description": _plain(description, 12000),
            "url": link,
            "posted": str(posted)[:40],
            "work_type": work_type,
            "level": "",
            "salary": "",
            "team": team,
            "source": "Official employer career feed",
            "availability": "Published on employer board",
        })
    return normalized


def _jobicy_active_status(ids):
    if not ids:
        return None
    url = "https://jobicy.com/api/jobs/status?" + urlencode({"ids": ",".join(str(value) for value in ids[:100])})
    payload = _request_json(url, 500_000)
    if not isinstance(payload, dict) or not isinstance(payload.get("jobs"), list):
        return None
    return {str(row.get("id")): row.get("status") for row in payload["jobs"] if isinstance(row, dict)}


def _fetch_jobicy():
    payload = _request_json("https://jobicy.com/api/jobs?count=100", MAX_FEED_BYTES)
    if not isinstance(payload, dict) or not isinstance(payload.get("jobs"), list):
        return None
    rows = payload["jobs"][:100]
    ids = [row.get("id") for row in rows if isinstance(row, dict) and str(row.get("id", "")).isdigit()]
    try:
        statuses = _jobicy_active_status(ids)
    except Exception:
        statuses = None
    normalized = []
    for item in rows:
        if not isinstance(item, dict):
            continue
        status = statuses.get(str(item.get("id"))) if statuses else None
        if status == "closed":
            continue
        link = _https_url(item.get("url"))
        if not link:
            continue
        industry = item.get("jobIndustry", [])
        if isinstance(industry, list):
            industry = ", ".join(_plain(value, 80) for value in industry[:4])
        normalized.append({
            "company": _plain(item.get("companyName", ""), 100),
            "industry": _plain(industry, 160),
            "title": _plain(item.get("jobTitle", ""), 200),
            "location": _plain(item.get("jobGeo", "Remote"), 200),
            "description": _plain(item.get("jobDescription", item.get("jobExcerpt", "")), 12000),
            "url": link,
            "posted": _plain(str(item.get("pubDate", item.get("date", ""))), 40),
            "work_type": _plain(", ".join(str(value) for value in item.get("jobType", [])[:4] if isinstance(value, (str, int, float))) if isinstance(item.get("jobType"), list) else item.get("jobType", ""), 100),
            "level": _plain(item.get("jobLevel", ""), 80),
            "salary": _plain(" ".join(str(item.get(key, "")) for key in ("salaryMin", "salaryMax", "salaryCurrency", "salaryPeriod") if item.get(key) not in (None, "")), 120),
            "team": "",
            "source": "Jobicy",
            "availability": "Active in Jobicy status feed" if status == "active" else "Recent feed listing; verify at source",
        })
    return normalized


def _fetch_remoteok():
    payload = _request_json("https://remoteok.com/api", MAX_FEED_BYTES)
    if not isinstance(payload, list):
        return None
    normalized = []
    for item in payload[:200]:
        if not isinstance(item, dict) or not item.get("position"):
            continue
        link = _https_url(item.get("url"))
        if not link:
            continue
        tags = item.get("tags", [])
        industry = ", ".join(_plain(tag, 60) for tag in tags[:8]) if isinstance(tags, list) else ""
        normalized.append({
            "company": _plain(item.get("company", ""), 100),
            "industry": industry or "Remote work",
            "title": _plain(item.get("position", ""), 200),
            "location": _plain(item.get("location", "Remote"), 200),
            "description": _plain(item.get("description", ""), 12000),
            "url": link,
            "posted": _plain(str(item.get("date", "")), 40),
            "work_type": _plain(item.get("employment_type", ""), 100),
            "level": _plain(item.get("seniority", ""), 80),
            "salary": _plain(item.get("salary", ""), 120),
            "team": "",
            "source": "Remote OK",
            "availability": "Listed in current Remote OK feed; verify at source",
        })
    return normalized


def _start_background_refresh():
    global _refresh_running
    with _cache_lock:
        if _refresh_running:
            return
        _refresh_running = True
    try:
        threading.Thread(target=_refresh_in_background, name="hired-job-feed-refresh", daemon=True).start()
    except Exception:
        with _cache_lock:
            _refresh_running = False


def _refresh_in_background():
    global _refresh_running
    try:
        with _refresh_lock:
            _refresh_jobs()
    except Exception:
        pass
    finally:
        with _cache_lock:
            _refresh_running = False


def _all_jobs(wait=True):
    now = time.time()
    with _cache_lock:
        age = now - _cache["time"] if _cache["time"] else float("inf")
        has_sources = _cache["sources"] or _cache.get("feed_sources", 0)
        ttl = CACHE_TTL_SECONDS if has_sources else FAILED_REFRESH_RETRY_SECONDS
        fresh = age < ttl
        snapshot = (list(_cache["jobs"]), bool(_cache["time"]), _cache["sources"], _cache.get("feed_sources", 0))
    if fresh:
        return snapshot
    if not wait:
        _start_background_refresh()
        return snapshot
    # Keep a synchronous option for callers that explicitly need a completed refresh.
    with _refresh_lock:
        now = time.time()
        with _cache_lock:
            age = now - _cache["time"] if _cache["time"] else float("inf")
            has_sources = _cache["sources"] or _cache.get("feed_sources", 0)
            ttl = CACHE_TTL_SECONDS if has_sources else FAILED_REFRESH_RETRY_SECONDS
            if age < ttl:
                return list(_cache["jobs"]), True, _cache["sources"], _cache.get("feed_sources", 0)
        return _refresh_jobs()


def list_current_jobs():
    """Return bounded public listings and source freshness for the local directory UI."""
    try:
        jobs, cached, source_count, feed_sources = _all_jobs(wait=False)
    except Exception:
        return {
            "jobs": [], "source_count": 0, "feed_sources": 0,
            "fetched_at": None, "cached": False, "unavailable": True,
        }
    with _cache_lock:
        fetched_at = int(_cache.get("time", 0)) or None
        refreshing = _refresh_running
    return {
        "jobs": [dict(job) for job in jobs[:5000]],
        "source_count": source_count,
        "feed_sources": feed_sources,
        "fetched_at": fetched_at,
        "cached": cached,
        "unavailable": source_count == 0 and feed_sources == 0 and not refreshing,
        "refreshing": refreshing,
    }


def _refresh_jobs():
    jobs = []
    source_count = 0
    feed_sources = 0
    tasks = [("board", board) for board in BOARDS] + [("public", _fetch_jobicy), ("public", _fetch_remoteok)]
    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = [pool.submit(_fetch_board, *value) if kind == "board" else pool.submit(value) for kind, value in tasks]
        wait_limit = REQUEST_TIMEOUT_SECONDS * ((len(tasks) + 7) // 8) + REQUEST_TIMEOUT_SECONDS + 2
        for future in as_completed(futures, timeout=wait_limit):
            try:
                result = future.result()
                if result is not None:
                    task = tasks[futures.index(future)]
                    if task[0] == "board":
                        source_count += 1
                    else:
                        feed_sources += 1
                    jobs.extend(result)
            except Exception:
                continue
    # Keep the in-memory listing cache bounded; resumes and match results are never cached here.
    jobs = jobs[:5000]
    with _cache_lock:
        _cache.update(time=time.time(), jobs=jobs, sources=source_count, feed_sources=feed_sources)
    return jobs, False, source_count, feed_sources


def find_live_jobs(roles, limit=20, ranker=None, profile_text="", wait=True):
    """Fetch current public postings and rank them locally against resume evidence."""
    if not roles:
        return {"jobs": [], "source_count": 0, "feed_sources": 0, "fetched_at": None, "cached": False}
    try:
        jobs, cached, source_count, feed_sources = _all_jobs(wait=wait)
    except Exception:
        return {"jobs": [], "source_count": 0, "feed_sources": 0, "fetched_at": None, "cached": False, "unavailable": True}

    role_terms = {
        "software developer": {"software engineer", "software developer", "developer", "programmer", "backend", "frontend", "full stack"},
        "data analyst": {"data analyst", "business analyst", "analytics", "data scientist"},
        "machine learning engineer": {"machine learning", "ml engineer", "ai engineer", "research engineer"},
        "cloud / devops engineer": {"devops", "cloud engineer", "site reliability", "infrastructure"},
        "product / ux designer": {"product designer", "ux designer", "ui designer"},
    }
    ranked = []
    for job in jobs:
        title = job["title"].lower()
        blob = (title + " " + job["description"]).lower()
        best = None
        for role in roles:
            title_terms = role_terms.get(role["title"].lower(), {role["title"].lower()})
            title_hit = any(term in title for term in title_terms)
            evidence = [term for term in role.get("evidence", []) if term.lower() in blob]
            if title_hit or evidence:
                candidate = {"title": role["title"], "evidence": evidence[:8], "title_related": title_hit}
                if best is None or (candidate["title_related"], len(candidate["evidence"])) > (best["title_related"], len(best["evidence"])):
                    best = candidate
        if best:
            ranked.append(job | {"matched_role": best})
    ranked.sort(key=lambda job: (job["matched_role"]["title_related"], len(job["matched_role"]["evidence"])), reverse=True)
    if ranker is not None and profile_text.strip() and ranked:
        candidates = ranked[:40]
        texts = [f"{job['title']}\n{job['industry']}\n{job['location']}\n{job['description']}" for job in candidates]
        scores = ranker.similarities(profile_text, texts)
        for job, score in zip(candidates, scores):
            job["semantic_score"] = round(float(score), 4)
        ranked = sorted(candidates, key=lambda job: job["semantic_score"], reverse=True)
    ranked = [{key: value for key, value in job.items() if key != "description"} for job in ranked[:limit]]
    with _cache_lock:
        refreshing = _refresh_running
    return {
        "jobs": ranked,
        "source_count": source_count,
        "feed_sources": feed_sources,
        "company_count": len({job["company"] for job in jobs if job.get("company")}),
        "fetched_at": int(time.time()),
        "cached": cached,
        "unavailable": source_count == 0 and feed_sources == 0 and not refreshing,
        "refreshing": refreshing,
        "ml_ranked": ranker is not None,
    }
