# PartFinder — Build Plan (v3, authoritative spec)

> **READ THIS FIRST — RULES FOR THE IMPLEMENTER (Claude Sonnet 4.6)**
>
> 1. This document is the single source of truth. If something is not specified
>    here, choose the **simplest** option and add a `# NOTE:` comment — do NOT
>    invent APIs, fields, endpoints, or files.
> 2. **Never invent API request/response fields.** Only read fields explicitly
>    listed in this doc. If the real API returns a field not listed, ignore it.
> 3. **Already-built files are FROZEN unless this doc says to edit them:**
>    `config.py`, `normalize.py`, `http_client.py`, `requirements.txt`,
>    `.env.example`. Read them; import from them; do not rewrite them.
> 4. Reuse existing code by **reading** these reference files (do not import from
>    them — they live in sibling projects with different deps):
>    `../stock/digikey.py`, `../stock/mouser.py`, `../scraper/gemini.py`.
> 5. **Do NOT** hardcode any list of distributor sites. **Do NOT** build LCSC,
>    Octopart, or any scraper up front. **Do NOT** add Postgres/Supabase/embeddings.
> 6. Every file listed under "FILES TO CREATE" must be created. Nothing else.
> 7. After building, run the **Verification** section commands and confirm output.

---

## 1. Goal & non-goals

**Goal:** given an electrical component part number, gather all available data.
Three stages: (1) cheap APIs, (2) locate which website lists the part via open-web
search, (3) scrape that site with a site-specific scraper written on demand.

**Non-goals (do not build):** LCSC/Octopart clients, auto-generated scrapers, a
generic schema.org extractor, any database, any embeddings, any web UI.

## 2. Architecture (fixed)

```
stock CSV
  │
  ├ Step 1  step1_apis.py   DigiKey + Mouser
  │           found.csv      (API returned product detail)
  │           not_found.csv  (no API hit; carries mpn/brand/full_material/stock_qty)
  │
  ├ Step 2  step2_locate.py  OPEN-WEB SEARCH (no site allowlist)
  │           reads not_found.csv
  │           per part: search → rank results deterministically →
  │                     AI tiebreak only on near-ties → pick one URL
  │           located.csv    (part + chosen_url + domain + method + score)
  │           unlocated.csv  (no acceptable result)
  │
  └ Step 3  step3_enrich.py  SCRAPE (site-specific)
              reads located.csv, groups rows by domain
              domain in SCRAPERS  → fetch_product(url) → enriched.csv
              domain not in SCRAPERS → needs_scraper.csv (counted per domain)

final.csv = found.csv ⋃ enriched.csv   (built by run.py)
```

**Invariants (must hold):**
- Step 2 only LOCATES (returns a URL). It must NEVER fetch/parse product content.
- Step 3 only SCRAPES (given a URL). It must NEVER call the search API.
- AI (Gemini) is used in exactly ONE place: Step 2 tiebreak. Nowhere else.
- `scrapers/` starts with ZERO site scrapers. They are added later, by humans,
  driven by `needs_scraper.csv`.
- Every step is resumable: re-running skips rows already present in its output CSV,
  matched on the `full_material` column.

---

## 3. FILES — status

**FROZEN (already created — read & import, do not modify):**
- `config.py` — all paths, env vars, rate limits. (Contents summarized in §4.)
- `normalize.py` — `parse_part(particulars) -> dict`. (Signature in §5.)
- `http_client.py` — anti-bot GET + HTML cache. (Signature in §6.)
- `requirements.txt`, `.env.example` — leave as-is.

**TO CREATE (this task):**
- `gemini_client.py`
- `search_client.py`
- `scrapers/__init__.py`
- `scrapers/base.py`
- `step1_apis.py`
- `step2_locate.py`
- `step3_enrich.py`
- `run.py`

> LCSC is intentionally OUT OF SCOPE. `config.LCSC_API_KEY` exists but is unused.
> Do not write an LCSC client.

---

## 4. config.py (FROZEN) — what you may import

Import these names from `config`. Do not redefine them.

Paths (all `pathlib.Path`, parent dirs auto-created on import):
`FOUND_CSV, NOT_FOUND_CSV, LOCATED_CSV, UNLOCATED_CSV, ENRICHED_CSV,`
`NEEDS_SCRAPER_CSV, FINAL_CSV, SEARCH_CACHE_DIR, HTML_CACHE_DIR, OUTPUT_DIR`

Credentials (may be `None` if unset):
`DIGIKEY_CLIENT_ID, DIGIKEY_CLIENT_SECRET, DIGIKEY_ACCOUNT_ID, MOUSER_API_KEY,`
`BRIGHTDATA_API_KEY, BRIGHTDATA_ZONE, GEMINI_API_KEY, GEMINI_CHAT_MODEL,`
`USE_AI_FALLBACK (bool)`

Tuning constants:
`DIGIKEY_REQUESTS_PER_SECOND=1.0, MOUSER_REQUESTS_PER_SECOND=1.0,`
`SEARCH_REQUESTS_PER_SECOND=1.0, DEFAULT_SCRAPER_RATE_LIMIT=1.5,`
`MAX_RETRIES=6, RETRY_BACKOFF=5.0, SAVE_EVERY=10`

---

## 5. normalize.py (FROZEN) — public API

```python
def parse_part(particulars: str) -> dict:
    # returns exactly these keys:
    # {"mpn": str | None, "brand": str, "part_type": str, "full_material": str}
    # mpn is None for passive-generic / invalid tokens.
    # brand is "UNKNOWN" when not derivable.
    # full_material is the cleaned original string (used as the resume key everywhere).
```
Use `parse_part` in Step 1 and Step 2 so the search term is identical across steps.

---

## 6. http_client.py (FROZEN) — public API

```python
class TokenBucket:
    def __init__(self, rate: float): ...
    def acquire(self): ...   # blocks to enforce rate

def get(url: str, params: dict | None = None,
        bucket: TokenBucket | None = None,
        referers: list[str] | None = None,
        max_retries: int = 6,
        use_cache: bool = True) -> str:
    # Returns response BODY TEXT (str), not a Response object.
    # When params is None and use_cache is True, the body is cached to
    # HTML_CACHE_DIR keyed by md5(url); subsequent calls return the cached body
    # with no network hit. Rotates browser fingerprint on 403, backs off on 429/5xx.
```
Step 3 scrapers MUST fetch pages via `http_client.get(url, bucket=self._bucket,
referers=[...])` so they get caching + anti-bot for free.

---

## 7. gemini_client.py (TO CREATE)

Minimal sync wrapper. Reference (do not import): `../scraper/gemini.py`.

```python
"""Thin synchronous Gemini text-generation client for the Step 2 AI tiebreak.
Only one function is needed. Supports comma-separated GEMINI_API_KEY rotation."""
import config
from google import genai
from google.genai import types as gtypes

_keys = [k.strip() for k in (config.GEMINI_API_KEY or "").split(",") if k.strip()]
_clients = [genai.Client(api_key=k) for k in _keys]
_idx = 0  # round-robin pointer

def available() -> bool:
    return len(_clients) > 0

def generate(prompt: str, system: str | None = None, max_tokens: int = 256) -> str:
    """Single-turn generation. Rotates keys on 429/503/quota. Returns text.
    Raises RuntimeError if no keys configured (caller must check available() first)."""
    # Implementation: round-robin _clients; for each attempt call
    #   client.models.generate_content(
    #       model=config.GEMINI_CHAT_MODEL, contents=prompt,
    #       config=gtypes.GenerateContentConfig(
    #           temperature=0.0, max_output_tokens=max_tokens,
    #           system_instruction=system))
    # On exception whose str contains "429"/"503"/"quota": sleep 2**attempt,
    #   advance _idx, retry up to len(_clients)+2 times. Else re-raise.
    # Return resp.text.strip().
```
Do NOT add embeddings, async, batching, or token buckets. One function: `generate`.

---

## 8. search_client.py (TO CREATE) — open-web search + JSON cache

Purpose: given a query string, return a ranked list of generic search results
from the OPEN WEB. No site restriction. Cache every response to disk so re-runs
cost zero quota.

```python
"""Open-web search wrapper (Bright Data SERP API) with on-disk JSON cache.
Returns a normalized list of result dicts."""

class SearchQuotaExceeded(Exception):
    """Raised on HTTP 429 / daily quota so the caller can checkpoint & stop."""

def search(query: str, num: int = 10) -> list[dict]:
    """Return up to `num` results, each EXACTLY:
        {"title": str, "url": str, "snippet": str}
    Cache key = md5("brightdata|" + query + "|" + num); cache file =
    SEARCH_CACHE_DIR / f"{key}.json" storing the normalized list.
    On cache hit: read file, return it, NO network call.
    On cache miss: call provider, normalize, write cache, return.
    Raise SearchQuotaExceeded on 429."""
```

**Provider: Bright Data SERP API — ONLY provider. Use ONLY the fields below.**

This is verified against a real captured response (`../serprespones.json`,
`data_format: "parsed"`). Do not assume any field not listed here.

- POST `https://api.brightdata.com/request`
- headers: `{"Authorization": f"Bearer {config.BRIGHTDATA_API_KEY}",`
            `"Content-Type": "application/json"}`
- json body — build the Google search URL by URL-encoding the query:
  ```python
  import urllib.parse
  google_url = "https://www.google.com/search?" + urllib.parse.urlencode(
      {"q": query, "num": num, "gl": "in", "hl": "en"})
  body = {
      "zone": config.BRIGHTDATA_ZONE,   # e.g. "serp_api1"
      "url": google_url,
      "format": "json",
      "data_format": "parsed",
  }
  ```
- **Response handling (IMPORTANT — two layers):**
  `resp.json()` returns Bright Data's envelope. The parsed Google SERP is a JSON
  object that may be either (a) the response body directly, OR (b) nested under a
  `"body"` key as a JSON STRING that must be `json.loads`-ed again. Handle both:
  ```python
  outer = resp.json()
  serp = outer
  if isinstance(outer, dict) and isinstance(outer.get("body"), str):
      serp = json.loads(outer["body"])
  elif isinstance(outer, dict) and isinstance(outer.get("body"), dict):
      serp = outer["body"]
  ```
- From `serp`, read top-level `"organic"` (a list). If missing → return `[]`.
- Each organic item has EXACTLY these usable fields (others exist; ignore them):
  `"link"` (the URL), `"title"`, `"description"` (this is the snippet text).
  Map: `url = item["link"]`, `title = item.get("title","")`,
       `snippet = item.get("description","")`.
- Skip items lacking `"link"`. Truncate to `num` results.
- HTTP 429 → raise `SearchQuotaExceeded`. Non-200 other than 429 → raise
  `RuntimeError` with status + first 300 chars of body.

> NOTE for implementer: `../serprespones.json` is a real sample you can open to
> confirm the `organic[i].{link,title,description}` shape. It is truncated at the
> end (cut mid-file) — that's fine, the `organic` array near the top is intact.

Use the `requests` library directly here (NOT http_client — that's for scraping
HTML pages, this is a JSON API). Apply a `TokenBucket(config.SEARCH_REQUESTS_PER_SECOND)`
module-level instance before each network call. Timeout 60s (SERP API is slower
than a direct search API).

`extract_domain(url: str) -> str` helper: return the registrable host lowercased,
stripping a leading `www.`. Use `urllib.parse.urlparse(url).netloc`. Put this in
search_client.py (Step 2 and Step 3 both import it — single source of truth for
how a domain is derived).

---

## 9. scrapers/base.py (TO CREATE)

```python
from abc import ABC, abstractmethod

class ProductScraper(ABC):
    domain: str = "unknown"            # registrable domain, e.g. "utsource.net"
    rate_limit: float = 1.5            # requests/sec for this site

    @abstractmethod
    def fetch_product(self, url: str) -> dict:
        """Fetch & parse one product page. MUST return a dict with EXACTLY the
        keys of the normalized schema in §11 (use None / [] / {} for missing)."""
```

## 9b. scrapers/__init__.py (TO CREATE) — EMPTY registry

```python
"""Registry of site scrapers, keyed by registrable domain.
STARTS EMPTY. Add entries only when a scraper file is written for a domain that
appears in needs_scraper.csv. Do NOT add any scraper now."""
from scrapers.base import ProductScraper  # noqa: F401

SCRAPERS: dict[str, "ProductScraper"] = {}

def get_scraper(domain: str):
    """Return the ProductScraper instance for domain, or None if unsupported."""
    return SCRAPERS.get(domain)
```

> Do not create any `scrapers/<site>.py` files in this task.

---

## 10. step1_apis.py (TO CREATE)

Reference (read, copy logic, adapt): `../stock/digikey.py`, `../stock/mouser.py`.
Those files already contain working `DigiKeyClient` and `MouserClient` with OAuth,
retry, rate-limit, and the exact response field extraction. Port the **client
classes and their `extract_product_data` functions** into this file (or a small
local module). Keep their behavior; only change input/output wiring as below.

**Input:** a stock CSV path + a part-column name.
- Auto-detect the part column if not given, by checking headers in this order:
  `"Particulars"` (svb), `"VISHAY PART NUMBER"` (STOCK), `"full material number"` (Inv).
- Quantity column auto-detect (best-effort, optional): `"Quantity"`, `"QTY"`,
  `"Stock Quantity"`. Missing → `stock_qty = None`.

**Per row:**
1. `info = normalize.parse_part(<part cell>)`.
2. If `info["mpn"]` is None → treat as not-found (reason "no_searchable_mpn"),
   write to not_found.csv, skip API calls.
3. Else query DigiKey by `info["mpn"]`; if no match, query Mouser by `info["mpn"]`.
4. If either returns a product → row goes to found.csv with all extracted fields
   plus a `source` column ("digikey" or "mouser") and the base columns below.
5. Else → not_found.csv.

**found.csv columns (minimum):** `full_material, mpn, brand, stock_qty, source,`
then whatever fields the ported `extract_product_data` produced (keep DigiKey's
and Mouser's existing field names; differing schemas across sources is fine — CSV
union is acceptable; use pandas to write).

**not_found.csv columns (EXACT, Step 2 depends on these):**
`full_material, mpn, brand, stock_qty, reason`

**Resume:** before processing, load existing found.csv + not_found.csv (if present),
collect their `full_material` values into a set, skip those rows. Append new results;
checkpoint every `config.SAVE_EVERY` rows. Use `config.DIGIKEY_REQUESTS_PER_SECOND` /
`config.MOUSER_REQUESTS_PER_SECOND` for rate limiting (reuse the RateLimiter from
the reference files).

CLI: `python step1_apis.py --input <csv> [--part-column NAME] [--limit N]`.

---

## 11. step3_enrich.py (TO CREATE)  *(build before Step 2 — easier to verify)*

**Input:** located.csv (schema in §12). **Reads** `scrapers.get_scraper(domain)`.

Per row:
- `scraper = get_scraper(row["domain"])`.
- If scraper is None → append `{full_material, mpn, brand, domain, chosen_url}`
  to the needs_scraper accumulator.
- Else → `data = scraper.fetch_product(row["chosen_url"])`; merge with
  `{full_material, mpn (from located), brand (from located), stock_qty?}`; append
  to enriched accumulator. Wrap in try/except: on error, record the row in
  needs_scraper with an `error` note (do not crash the run).

**Normalized enriched schema (EXACT keys every scraper must return):**
```
source            str   # the domain
source_url        str   # the product URL scraped
mpn               str | None
brand             str | None
product_name      str | None
description       str | None
sku               str | None
categories        list[str]
price             float | None
price_tiers       list[dict]      # [{min_qty:int, max_qty:int|None, price:float}]
is_in_stock       bool | None
datasheet_url     str | None
attributes        dict            # spec name -> value
raw_data          dict            # anything site-specific
```
When writing to CSV, JSON-encode `categories`, `price_tiers`, `attributes`,
`raw_data` with `json.dumps`.

**needs_scraper.csv:** write the accumulated rows, and ALSO print a summary table
to stdout: each domain with its row count, sorted descending — this is the human's
to-do list. Columns: `full_material, mpn, brand, domain, chosen_url, error`.

**Concurrency:** ThreadPoolExecutor; per-domain `TokenBucket` reused across rows of
the same domain (use scraper.rate_limit, else `config.DEFAULT_SCRAPER_RATE_LIMIT`).
Resume on enriched.csv `full_material`. Checkpoint every `config.SAVE_EVERY`.

CLI: `python step3_enrich.py [--limit N]`.

**Verification before moving on:** hand-create
`data/output/located.csv` with one row whose `domain` has no scraper, run Step 3,
confirm it lands in needs_scraper.csv and prints the summary (no crash).

---

## 12. step2_locate.py (TO CREATE)

**Input:** not_found.csv. **Uses:** `search_client.search`, `search_client.extract_domain`,
and `gemini_client` (only if `config.USE_AI_FALLBACK and gemini_client.available()`).

Per row:
1. Build query: if `mpn` truthy → `f"{mpn} {brand}"` (omit brand if brand=="UNKNOWN");
   else use `full_material`.
2. `results = search_client.search(query, num=10)`. If empty → unlocated (reason
   "no_search_results").
3. **Deterministic score** each result (compute an int score):
   - `mpn` (uppercased, non-empty) appears in result URL path → +5
   - `mpn` appears in title → +3
   - `mpn` appears in snippet → +2
   - URL path contains any of `/product`, `/products/`, `/p/`, `/item` → +2
   - snippet/title contains a price-ish or stock-ish word
     (`₹`, `price`, `in stock`, `buy`, `add to cart`) → +1
   - result is a PDF (url ends `.pdf`) → -3
   - host is a known non-shop (`youtube.com`, `facebook.com`, `reddit.com`,
     `quora.com`, `wikipedia.org`) → -5  (this short list is allowed; it is a
     NEGATIVE filter, NOT a site allowlist)
4. Sort by score desc. Let `top` = best, `second` = next.
5. **Accept** `top` if `top.score >= ACCEPT_THRESHOLD` (define `ACCEPT_THRESHOLD = 5`)
   AND (`second is None` OR `top.score - second.score >= CLEAR_MARGIN`)
   (`CLEAR_MARGIN = 3`). method = "deterministic".
6. **AI tiebreak** else, only if AI available AND there are >=2 candidates with
   `score >= ACCEPT_THRESHOLD - 2`: build a prompt listing those candidate URLs +
   titles; ask Gemini to return the single best-matching URL for `mpn`/`brand`, or
   `NONE`. Parse: if the reply contains one of the candidate URLs, accept it
   (method = "ai"); if `NONE` → unlocated (reason "ai_no_match").
7. If neither accepts → unlocated (reason "low_confidence").

**Gemini tiebreak prompt (use this template verbatim):**
```
system: You are matching an electronic component to the correct product page.
        Reply with ONLY one URL from the list, or the word NONE. No other text.
user:   Part number: {mpn}
        Brand: {brand}
        Candidate pages:
        1. {title_1} — {url_1}
        2. {title_2} — {url_2}
        ...
        Which URL is the exact product page for this part number? Reply with the
        URL only, or NONE.
```

**located.csv columns (EXACT — Step 3 depends on these):**
`full_material, mpn, brand, stock_qty, domain, chosen_url, method, score`
(`domain = extract_domain(chosen_url)`.)

**unlocated.csv columns:** `full_material, mpn, brand, query, reason`

**Quota handling:** wrap the search call; on `SearchQuotaExceeded`, checkpoint both
CSVs and exit cleanly with a printed message (mirrors DigiKey daily-quota pattern in
`../stock/digikey.py`). Resume on located.csv + unlocated.csv `full_material`.
Checkpoint every `config.SAVE_EVERY`.

CLI: `python step2_locate.py [--no-ai] [--limit N]`.

---

## 13. run.py (TO CREATE) — orchestrator

```
python run.py --input ../stock/svb_csv.csv [--part-column NAME] [--limit N]
              [--skip-step1] [--only-step {1,2,3}] [--no-ai]
python run.py --part "2N5401L UTC"     # single-part mode, prints all gathered data
```

Batch mode: run Step 1 → Step 2 → Step 3 in order (respecting `--only-step` /
`--skip-step1`), then build final.csv = pandas concat of found.csv + enriched.csv
(outer union of columns), de-duplicated on `full_material`.

Single-part mode (`--part`): do NOT touch the CSVs. In memory:
`parse_part` → try DigiKey then Mouser → if found print the dict; else
`search_client.search` + the Step 2 ranking → if a URL is located and a scraper
exists, `fetch_product` and print; else print the located URL + "no scraper for
<domain> yet". Pretty-print with `json.dumps(..., indent=2, default=str)`.

run.py must import the step modules and call a `main(...)`-style function in each
(so give each stepN file a callable entrypoint, not only `if __name__`).

---

## 14. Build order (strict)
1. `gemini_client.py`
2. `search_client.py`  (includes `extract_domain`)
3. `scrapers/base.py`, `scrapers/__init__.py` (empty registry)
4. `step3_enrich.py`  → verify with hand-written located.csv (§11 verification)
5. `step2_locate.py`
6. `step1_apis.py`    (port clients from ../stock/)
7. `run.py`

## 15. Verification (run after building; report results)
```bash
cd partfinder
python -c "import config, normalize, http_client, gemini_client, search_client, scrapers, step1_apis, step2_locate, step3_enrich, run"  # all import cleanly
# Step 3 dispatch sanity (no network, no scraper registered):
printf 'full_material,mpn,brand,stock_qty,domain,chosen_url,method,score\nTEST123 ACME,TEST123,ACME,100,example.com,https://example.com/product/test123,deterministic,7\n' > data/output/located.csv
python step3_enrich.py
# EXPECT: data/output/needs_scraper.csv contains the example.com row + a printed
#         per-domain summary. enriched.csv empty/absent. No traceback.
```
If `BRIGHTDATA_API_KEY` / DigiKey / `GEMINI_API_KEY` are unset, the relevant step
must fail with a clear message (not a traceback) — guard for missing creds and
print exactly which env var to set.

## 16. Definition of done
- All 8 files created; all imports succeed.
- §15 Step-3 sanity check passes.
- No site scrapers exist; `SCRAPERS == {}`.
- No LCSC/DB/embeddings code anywhere.
- Each stepN.py runs standalone via its CLI and via run.py.
