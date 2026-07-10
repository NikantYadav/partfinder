"""Open-web search wrapper (Exa /search with inline contents) with on-disk
JSON cache. Returns a normalized list of result dicts. Delegates the actual
HTTP transport to exa_client so step 3 can reuse the same rate limiter."""

import hashlib
import json
import urllib.parse

import config
import exa_client
from exa_client import SearchQuotaExceeded  # noqa: F401 (re-exported for callers)


def extract_domain(url: str) -> str:
    """Return the registrable host lowercased, stripping a leading 'www.'."""
    netloc = urllib.parse.urlparse(url).netloc.lower()
    if netloc.startswith("www."):
        netloc = netloc[4:]
    return netloc


def search(query: str, num: int = config.EXA_NUM_RESULTS, usage: dict | None = None) -> list[dict]:
    """Return up to `num` results, each:
        {"title": str, "url": str, "snippet": str, "text": str}

    `snippet` is a short slice of `text` for scoring; `text` is the full page
    markdown, carried forward into step 3 to avoid a second Exa fetch.

    Cache key = md5("exa|" + query + "|" + str(num)); cache file =
    SEARCH_CACHE_DIR / f"{key}.json" storing the normalized list (including
    the full text, so a cache hit still has it for step 3).
    On cache hit: read file, return it, NO network call (so `usage` is left
    untouched — a cache hit is free).
    On cache miss: call Exa, normalize, write cache, return.
    Raises SearchQuotaExceeded on 429.

    `usage`: optional mutable dict, accumulates the Exa call's cost into
    usage["exa_cost_usd"] (in place).
    """
    if not config.EXA_API_KEY:
        raise RuntimeError("EXA_API_KEY is not set. Add it to partfinder/.env")

    cache_key = hashlib.md5(f"exa|{query}|{num}".encode()).hexdigest()
    cache_file = config.SEARCH_CACHE_DIR / f"{cache_key}.json"

    if cache_file.exists():
        return json.loads(cache_file.read_text(encoding="utf-8"))

    raw_results = exa_client.search_with_contents(query, num=num, usage=usage)

    results = []
    for item in raw_results[:num]:
        url = item.get("url")
        if not url:
            continue
        # Exa has no `snippet` field. `_component_matches` (step 2) checks
        # title OR snippet for every token, so this now matches on real page
        # body text rather than a Google meta-description — generally better
        # coverage, may slightly change which results auto-accept.
        full_text = item.get("text") or ""
        results.append({
            "title": item.get("title", ""),
            "url": url,
            "snippet": full_text[:300],
            "text": full_text,
        })

    try:
        cache_file.write_text(json.dumps(results, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass  # best-effort: read-only FS (e.g. serverless) must not fail the request

    return results
