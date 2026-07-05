"""
Anti-bot HTTP GET with TLS/JA3/HTTP2 browser fingerprint impersonation
(ported from scraper/anti_bot.py), plus on-disk HTML caching keyed by URL —
fetch_product() calls hit the network at most once per URL, ever.
"""

import hashlib
import random
import threading
import time

from curl_cffi import requests as curl_requests

import config

IMPERSONATE_TARGETS = [
    "chrome124",
    "chrome131",
    "chrome133a",
    "chrome136",
    "firefox133",
    "firefox135",
    "edge101",
]

ACCEPT_LANGUAGES = [
    "en-US,en;q=0.9",
    "en-GB,en;q=0.9,en-US;q=0.8",
    "en-US,en;q=0.8",
    "en-IN,en;q=0.9,en-US;q=0.8",
]


class TokenBucket:
    """Thread-safe token bucket for rate limiting."""

    def __init__(self, rate: float):
        self._rate = rate
        self._tokens = rate
        self._last = time.monotonic()
        self._lock = threading.Lock()

    def acquire(self):
        with self._lock:
            now = time.monotonic()
            self._tokens = min(self._rate, self._tokens + (now - self._last) * self._rate)
            self._last = now
            if self._tokens >= 1:
                self._tokens -= 1
                return
            wait = (1 - self._tokens) / self._rate
        time.sleep(wait)
        self.acquire()


_local = threading.local()


def _new_session() -> curl_requests.Session:
    target = random.choice(IMPERSONATE_TARGETS)
    s = curl_requests.Session(impersonate=target)
    s.headers.update({
        "Accept-Language": random.choice(ACCEPT_LANGUAGES),
        "Accept-Encoding": "gzip, deflate",
        "DNT": str(random.randint(0, 1)),
    })
    return s


def _get_session() -> curl_requests.Session:
    if not hasattr(_local, "session"):
        _local.session = _new_session()
        _local.req_count = 0
        _local.recycle_at = random.randint(15, 35)

    _local.req_count += 1
    if _local.req_count >= _local.recycle_at:
        _local.session.close()
        _local.session = _new_session()
        _local.req_count = 0
        _local.recycle_at = random.randint(15, 35)

    return _local.session


def force_recycle():
    if hasattr(_local, "recycle_at"):
        _local.req_count = _local.recycle_at


def jitter(min_s: float = 0.3, max_s: float = 1.2):
    time.sleep(random.uniform(min_s, max_s))


def _cache_path(url: str):
    key = hashlib.md5(url.encode()).hexdigest()
    return config.HTML_CACHE_DIR / f"{key}.html"


def get(
    url: str,
    params: dict | None = None,
    bucket: TokenBucket | None = None,
    referers: list[str] | None = None,
    max_retries: int = 6,
    use_cache: bool = True,
) -> str:
    """
    Rate-limited, anti-bot GET returning response text.
    Caches raw HTML to disk by URL (params-less GETs only) so a re-run of
    Step 3 never re-fetches a page it already has.
    """
    cache_file = _cache_path(url) if (use_cache and not params) else None
    if cache_file and cache_file.exists():
        return cache_file.read_text(encoding="utf-8")

    for attempt in range(1, max_retries + 1):
        if bucket:
            bucket.acquire()
        jitter()

        session = _get_session()
        headers = {}
        if referers:
            headers["Referer"] = random.choice(referers)

        try:
            resp = session.get(url, params=params, headers=headers, timeout=30)
        except Exception:
            wait = 2 ** attempt + random.uniform(0, 1)
            force_recycle()
            time.sleep(wait)
            continue

        if resp.status_code == 403:
            wait = 2 ** attempt + random.uniform(2, 5)
            force_recycle()
            time.sleep(wait)
            continue

        if resp.status_code == 429:
            retry_after = int(resp.headers.get("Retry-After", 2 ** attempt))
            time.sleep(retry_after + random.uniform(1, 4))
            continue

        if resp.status_code >= 500:
            wait = 2 ** attempt + random.uniform(0, 2)
            time.sleep(wait)
            continue

        resp.raise_for_status()

        if cache_file:
            cache_file.write_text(resp.text, encoding="utf-8")

        return resp.text

    raise RuntimeError(f"Failed to GET {url} after {max_retries} retries")
