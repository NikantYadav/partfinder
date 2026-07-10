"""Low-level Exa HTTP transport, shared by search_client (step 2) and the
generic Exa+Gemini scraper (step 3 fallback). Rate-limited and retried.

Do NOT nest `text` under `contents` on /contents (top-level there); DO nest it
under `contents` on /search. Getting this backwards is the #1 Exa mistake.
"""

import random
import time

import requests

import config
from http_client import TokenBucket

_bucket = TokenBucket(config.EXA_REQUESTS_PER_SECOND)


class SearchQuotaExceeded(Exception):
    """Raised on HTTP 429 so the caller can checkpoint & stop."""


def _require_key():
    if not config.EXA_API_KEY:
        raise RuntimeError(
            "EXA_API_KEY is not set. Add it to partfinder/.env"
        )


def _post_with_retries(url: str, body: dict) -> dict:
    headers = {"x-api-key": config.EXA_API_KEY, "Content-Type": "application/json"}

    resp = None
    last_error = None
    for attempt in range(1, config.EXA_MAX_RETRIES + 1):
        _bucket.acquire()
        try:
            resp = requests.post(url, json=body, headers=headers, timeout=config.EXA_TIMEOUT)
        except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as exc:
            last_error = exc
            if attempt < config.EXA_MAX_RETRIES:
                wait = config.EXA_RETRY_BACKOFF * (2 ** (attempt - 1)) + random.uniform(0, 1)
                time.sleep(wait)
                continue
            raise RuntimeError(f"Exa API unreachable after {attempt} attempts: {exc}")

        if resp.status_code == 429:
            raw_ra = resp.headers.get("Retry-After", "")
            try:
                retry_after = int(raw_ra)
            except (ValueError, TypeError):
                retry_after = None
            if retry_after and retry_after > config.SEARCH_QUOTA_THRESHOLD:
                raise SearchQuotaExceeded(f"Exa API quota exhausted (429). Retry-After: {retry_after}s")
            if attempt < config.EXA_MAX_RETRIES:
                wait = retry_after if retry_after else config.EXA_RETRY_BACKOFF * (2 ** (attempt - 1))
                time.sleep(wait + random.uniform(0, 1))
                continue
            raise SearchQuotaExceeded(
                f"Exa API rate limit hit (429) and retries exhausted. Retry-After: {raw_ra or 'unknown'}"
            )

        if resp.status_code >= 500:
            last_error = f"HTTP {resp.status_code}: {resp.text[:200]}"
            if attempt < config.EXA_MAX_RETRIES:
                time.sleep(config.EXA_RETRY_BACKOFF * (2 ** (attempt - 1)) + random.uniform(0, 1))
                continue
            raise RuntimeError(f"Exa API {resp.status_code} after retries: {resp.text[:300]}")

        if resp.status_code != 200:
            raise RuntimeError(f"Exa API returned {resp.status_code}: {resp.text[:300]}")

        if not resp.text.strip():
            last_error = "empty 200 response body"
            if attempt < config.EXA_MAX_RETRIES:
                time.sleep(config.EXA_RETRY_BACKOFF * (2 ** (attempt - 1)) + random.uniform(0, 1))
                continue
            raise RuntimeError("Exa API returned empty body after retries")

        try:
            return resp.json()
        except ValueError as exc:
            last_error = f"unparseable JSON: {exc} | body[:200]={resp.text[:200]!r}"
            if attempt < config.EXA_MAX_RETRIES:
                time.sleep(config.EXA_RETRY_BACKOFF * (2 ** (attempt - 1)) + random.uniform(0, 1))
                continue
            raise RuntimeError(f"Exa API JSON parse failed after retries: {exc}")

    raise RuntimeError(f"Exa API failed: {last_error}")


def _accumulate_cost(data: dict, usage: dict | None) -> None:
    """Adds this response's costDollars.total (Exa's estimated per-request
    cost, in USD) into `usage["exa_cost_usd"]`, in place. No-op if `usage`
    is None or the response has no cost data."""
    if usage is None:
        return
    cost = (data.get("costDollars") or {}).get("total")
    if cost is not None:
        usage["exa_cost_usd"] = usage.get("exa_cost_usd", 0.0) + float(cost)


def search_with_contents(
    query: str,
    num: int = config.EXA_NUM_RESULTS,
    text_maxchars: int | None = config.EXA_SEARCH_TEXT_MAXCHARS,
    usage: dict | None = None,
) -> list[dict]:
    """Return raw Exa results: [{title, url, text, publishedDate, author}, ...].
    Rate-limited, retried, raises SearchQuotaExceeded on 429. This is the LOW-LEVEL
    call; search_client.search() wraps it and normalizes to title/url/snippet.

    `usage`: optional mutable dict, accumulates this call's costDollars.total
    into usage["exa_cost_usd"] (in place)."""
    _require_key()

    contents_value = True if text_maxchars is None else {"maxCharacters": text_maxchars}
    body = {
        "query": query,
        "numResults": num,
        "userLocation": config.EXA_USER_LOCATION,
        "contents": {"text": contents_value},
    }
    data = _post_with_retries(config.EXA_SEARCH_URL, body)
    _accumulate_cost(data, usage)
    return data.get("results", []) or []


def fetch_text(
    url: str,
    text_maxchars: int = config.EXA_ENRICH_TEXT_MAXCHARS,
    usage: dict | None = None,
) -> str | None:
    """POST /contents for a single URL, return page text or None on error.
    Checks response 'statuses'[0].status == 'success' before returning text.

    `usage`: optional mutable dict, accumulates this call's costDollars.total
    into usage["exa_cost_usd"] (in place)."""
    _require_key()

    body = {"urls": [url], "text": {"maxCharacters": text_maxchars}}
    data = _post_with_retries(config.EXA_CONTENTS_URL, body)
    _accumulate_cost(data, usage)

    statuses = data.get("statuses") or []
    if statuses and statuses[0].get("status") != "success":
        return None

    results = data.get("results") or []
    if not results:
        return None
    return results[0].get("text") or None


def fetch_highlights(
    url: str,
    query: str,
    max_chars: int = config.EXA_HIGHLIGHTS_MAXCHARS,
    usage: dict | None = None,
) -> str | None:
    """POST /contents with highlights for a single URL, return the
    query-relevant excerpt(s) joined into one string, or None on error.

    Highlights are Exa's own LLM-driven relevance extraction — it returns the
    snippets of the page most related to `query`, regardless of where they
    fall in the raw page (e.g. skipping a large nav/category-menu preamble
    that would otherwise consume a blind text[:N] truncation before the real
    product data is ever reached). Checks 'statuses'[0].status == 'success'
    before returning.

    `usage`: optional mutable dict, accumulates this call's costDollars.total
    into usage["exa_cost_usd"] (in place)."""
    _require_key()

    body = {
        "urls": [url],
        "highlights": {"query": query, "maxCharacters": max_chars},
    }
    data = _post_with_retries(config.EXA_CONTENTS_URL, body)
    _accumulate_cost(data, usage)

    statuses = data.get("statuses") or []
    if statuses and statuses[0].get("status") != "success":
        return None

    results = data.get("results") or []
    if not results:
        return None

    highlights = results[0].get("highlights") or []
    if not highlights:
        return None
    return "\n\n".join(highlights)
