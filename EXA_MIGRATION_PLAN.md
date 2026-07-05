# PartFinder — Exa Migration + FastAPI UI: Implementation Plan

**Audience:** Sonnet 5 (implementer). Follow this literally. Do NOT invent parameters, endpoints, or fields not stated here. Where a value is uncertain, this doc says so explicitly — do not guess.

**Author's grounding note:** All Exa behavior below was verified with LIVE API calls on 2026-07-04 against a real `EXA_API_KEY` in `partfinder/.env`. The numbers (latency, cost, response shape) are measured, not assumed. Do not "correct" them from training data.

---

## 0. Decisions already made (do not re-litigate)

| Topic | Decision |
| --- | --- |
| UI pipeline scope | **Full pipeline**: DigiKey/Mouser APIs first, then Exa search → Exa enrich fallback. |
| UI state model | **Stateless synchronous**: the API endpoint runs in-memory and returns JSON. No CSV writes, no disk cache in the request path. |
| Step 2 (locate) via Exa | Use **Exa `/search` with inline `contents.text`** (single call returns links + page text). Confirmed by live test to be ~5x faster and more reliable than search-then-`/contents`. Keep the existing deterministic scoring + Gemini tiebreak to choose the winning URL. |
| Step 3 (enrich) via Exa | **Text + Gemini extraction**: pass Exa page text (markdown) to Gemini to produce the structured `ProductScraper` dict. NOT Exa `summary`/schema mode. |
| **Reuse step-2 text in step-3** | Step 2 requests **full page text** (`text: true`, no `maxCharacters`) and carries the WINNING page's text forward to step 3, which extracts from it directly. **No second Exa `/contents` fetch** for the winner. A fetch happens in step 3 ONLY as a fallback when the carried-over text is missing/empty (e.g. reading a pre-existing `located.csv` that has no text column). |
| Results per query | **5** (`numResults: 5`), everywhere. Not 10. |

---

## 1. Live test evidence (why the design is what it is)

Query: `"2N5551 transistor buy price india"`, 5 results.

**Approach A — `/search` with inline contents (CHOSEN):**
- `POST https://api.exa.ai/search` with body `{"query": ..., "numResults": 5, "contents": {"text": {"maxCharacters": N}}}`
- HTTP 200 in **2.4s**. Cost `$0.007` (single neural-search charge; inline text included).
- All 5 results returned usable product text (950–1500 chars each), including price/stock/package context.

**Approach B — `/search` links, then `/contents` (REJECTED):**
- Two calls, **12.4s** total, cost `$0.007 + $0.004 = $0.011`.
- `statuses` showed 1 of 5 URLs = `"error"` (a 404), so a result was lost.

**Conclusion:** Approach A is faster, cheaper, and loses fewer results. Use it for step 2.

Also confirmed: `"type": "keyword"` search works and returns manufacturer/datasheet pages (good for datasheet lookups); default (neural) is better for Indian distributor buy-pages. Design uses **neural (default) — do not set `type`** unless a later note says so.

**Full-content verification (2026-07-04):** requesting `contents: {"text": true}` (NO `maxCharacters`) returns the ENTIRE page as markdown, not a truncated slice. Proof: with no cap, per-result lengths varied by real page size (950 / 6,779 / 16,741 / 19,856 / 43,286 chars) instead of clamping to one ceiling. Same `$0.007` cost and ~2s latency as the capped call. `verbosity: "full"` returns even more (nav/related/reviews) but that is mostly noise for extraction — **use default verbosity**. Because step 2 already receives full winning-page text this way, step 3 does NOT need a separate `/contents` call for the winner (see §5e).

---

## 2. Exa API contract (VERIFIED — use exactly these shapes)

### 2a. Search with inline content — for step 2

```
POST https://api.exa.ai/search
Headers: {"x-api-key": <EXA_API_KEY>, "Content-Type": "application/json"}
Body:
{
  "query": "<search query string>",
  "numResults": 5,
  "contents": { "text": { "maxCharacters": 2000 } }
}
```

**IMPORTANT — this is the `/search` endpoint, so `text`/`contents` nesting IS correct here.** On `/search`, content options go INSIDE a `contents` object. (This is the opposite of `/contents`, where `text` is top-level. Do not mix them up.)

Response (verified fields; ignore others):
```json
{
  "results": [
    { "title": "...", "url": "...", "text": "markdown page text ...", "publishedDate": "...", "author": "..." }
  ],
  "costDollars": { "total": 0.007 }
}
```
There is NO `snippet` field from Exa. See §4 for how to adapt the existing scorer, which expects `snippet`.

### 2b. Contents-only (fallback, rarely needed)

If you ever have a URL and need its text without searching:
```
POST https://api.exa.ai/contents
Body: { "urls": ["<url>"], "text": { "maxCharacters": 8000 } }
```
On `/contents`, `text` is **top-level** (NOT wrapped in `contents`). Always check the `statuses` array for per-URL `"error"`.

### 2c. Do NOT use these (LLMs hallucinate them)
`useAutoprompt`, `numSentences`, `highlightsPerUrl`, `livecrawl: "always"`, `tokensNum`, `stream`. None exist / all deprecated. To force fresh crawl use `maxAgeHours: 0`. To limit text use `text.maxCharacters`.

---

## 3. Config changes — `partfinder/config.py`

Add (do not remove Bright Data vars yet; step 2 will stop using them but keep the keys for rollback):

```python
# ── Exa (Step 2 search + Step 3 enrich) ──────────────────────────────────────
EXA_API_KEY = os.getenv("EXA_API_KEY")
EXA_SEARCH_URL = "https://api.exa.ai/search"
EXA_CONTENTS_URL = "https://api.exa.ai/contents"
EXA_NUM_RESULTS = 5                     # 5 results per query, per requirement
EXA_SEARCH_TEXT_MAXCHARS = None         # None => request FULL page text (text: true), no cap.
                                        # Step 2 carries the winning page's full text into
                                        # step 3, so we do not want it truncated here.
EXA_ENRICH_TEXT_MAXCHARS = 12000        # cap applied ONLY when step 3 must fall back to a
                                        # fresh /contents fetch (winner text missing).
EXA_ENRICH_GEMINI_MAXCHARS = 12000      # hard cap on text length passed to Gemini for
                                        # extraction (protects token budget regardless of source).
EXA_REQUESTS_PER_SECOND = 2.0           # Exa allows higher throughput than Bright Data
EXA_MAX_RETRIES = 5
EXA_RETRY_BACKOFF = 3.0
EXA_TIMEOUT = 60                        # seconds
```

Keep `SEARCH_QUOTA_THRESHOLD`, `SEARCH_RETRY_BACKOFF`, `SEARCH_MAX_RETRIES` — the new Exa search client reuses the same retry/quota semantics.

---

## 4. Step 2 — replace Bright Data with Exa in `search_client.py`

**Goal:** `search_client.search(query, num=5)` returns the SAME normalized shape it does today PLUS one new key `text` (the full page markdown) so the winner's text can be carried into step 3:

```python
[ {"title": str, "url": str, "snippet": str, "text": str}, ... ]
```
The extra `text` key is additive — the existing scorer ignores keys it doesn't read, so nothing in `step2_locate`'s scoring breaks. `snippet` remains a short slice for scoring; `text` holds the full page for downstream enrichment.

**Rules:**
1. Keep the function signature `search(query: str, num: int = 5) -> list[dict]`. Change the DEFAULT from 10 to **5**. Also update the two call sites in `step2_locate.py` (`search_client.search(q, num=10)` → `num=config.EXA_NUM_RESULTS`).
2. Keep the on-disk JSON cache exactly as-is (same `SEARCH_CACHE_DIR`, same "hit = no network" behavior). Change ONLY the cache key prefix from `"brightdata|"` to `"exa|"` so old Bright Data cache entries are not mistakenly reused. Key = `md5("exa|{query}|{num}")`.
3. Keep the `TokenBucket` rate limiter but construct it from `config.EXA_REQUESTS_PER_SECOND`.
4. Keep `SearchQuotaExceeded` and raise it on HTTP 429 (Exa returns 429 on rate limit). Keep `extract_domain` unchanged.
5. **Map Exa → normalized:** Exa has no `snippet`. From each result's full `text`:
   - `text` (new key) = the FULL page markdown as returned (used by step 3 for extraction).
   - `snippet` = `text[:300]` (the scorer only scans snippet for the MPN and commerce words; a short slice suffices).
   ```python
   full_text = (item.get("text") or "")
   result = {"title": ..., "url": ..., "snippet": full_text[:300], "text": full_text}
   ```
   **Cache the full `text`** now (the winner's text is reused in step 3, so it must survive a cache hit). This makes cache files larger than before — that is intended and acceptable.
6. Request body: exactly §2a. Build the `contents.text` value from `config.EXA_SEARCH_TEXT_MAXCHARS`: if it is `None`, send `"contents": {"text": true}` (full page); otherwise `"contents": {"text": {"maxCharacters": <value>}}`. Default is `None` → full text. Do NOT set `verbosity`.
7. Auth header is `x-api-key` (NOT `Authorization: Bearer`). Endpoint is `config.EXA_SEARCH_URL`.
8. Retry/backoff: reuse the existing loop structure (timeout/conn-error retry, 429 → `SearchQuotaExceeded` on long back-off else retry, ≥500 retry, empty/garbled JSON retry). Use `config.EXA_MAX_RETRIES` / `config.EXA_RETRY_BACKOFF`.
9. Error/quota check: raise `RuntimeError` if `config.EXA_API_KEY` is unset, with message pointing to `partfinder/.env`.

**Do NOT** touch scoring, `_build_queries`, `_component_matches`, or the AI tiebreak logic in `step2_locate.py`. Change in `step2_locate.py`:
- The two `num=10` literals → `num=config.EXA_NUM_RESULTS`.
- The credential-check message and early check: `if not config.BRIGHTDATA_API_KEY` → `if not config.EXA_API_KEY` (in `main()`).
- **Carry winner text forward (§5e):** `_score_result` / `ScoredResult` must also retain the result's `text`. Add a `page_text: str = ""` field to the `ScoredResult` dataclass and populate it from `result.get("text", "")` in `_score_result`. In `_located(...)`, add `"page_text": chosen.page_text` to the emitted dict so it lands in `located.csv`. This adds one column (`page_text`) to `located.csv`. The `title_match`, `deterministic`, and `ai` paths all go through `_located`, so all carry text. (For the AI path, the chosen `ScoredResult` already carries its own `page_text` — no extra work.)

**`located.csv` size note:** adding `page_text` makes this CSV substantially larger (full page markdown per row). That is the intended trade for skipping a step-3 refetch. If this is a concern for very large runs, a later optimization could gzip the column — NOT in scope now.

**Caveat to encode as a code comment:** Exa's snippet is derived from page body text, so `_component_matches` (which checks title OR snippet contains every token) will now match on body content, not a Google meta-description. This is generally BETTER (more text to match) but may slightly change which results auto-accept. That is acceptable.

---

## 5. Step 3 — Exa text + Gemini extraction

The current `step3_enrich.py` dispatches by domain to hand-written scrapers in `SCRAPERS` (which is empty), sending everything else to `needs_scraper.csv`. **New behavior:** add a GENERIC Exa+Gemini scraper used as the fallback for ANY domain without a bespoke scraper. `needs_scraper.csv` effectively goes away for the common case.

### 5a. New module: `partfinder/exa_client.py`

A thin, rate-limited Exa HTTP client shared by step 3 and the API. Functions:

```python
def search_with_contents(query: str, num: int = config.EXA_NUM_RESULTS,
                         text_maxchars: int = config.EXA_SEARCH_TEXT_MAXCHARS) -> list[dict]:
    """Return raw Exa results: [{title, url, text, publishedDate, author}, ...].
    Rate-limited, retried, raises SearchQuotaExceeded on 429. This is the LOW-LEVEL
    call; search_client.search() wraps it and normalizes to title/url/snippet."""

def fetch_text(url: str, text_maxchars: int = config.EXA_ENRICH_TEXT_MAXCHARS) -> str | None:
    """POST /contents for a single URL, return page text or None on error.
    MUST check response 'statuses'[0].status == 'success' before returning text."""
```

**Refactor:** `search_client.search()` should call `exa_client.search_with_contents()` internally and do the normalization (§4). Put the shared `TokenBucket`, retry loop, and `SearchQuotaExceeded` in `exa_client.py` so both step 2's normalizer and step 3 reuse ONE Exa transport. Keep `search_client.search()` and `search_client.extract_domain()` as the public names step 2 imports (backward compat), delegating to `exa_client`.

### 5b. New scraper: `partfinder/scrapers/exa_gemini.py`

Subclass `ProductScraper` (from `scrapers/base.py`). It must return the EXACT dict contract from `base.py`:
```
source, source_url, mpn, brand, product_name, description, sku,
categories (list), price, price_tiers (list), is_in_stock (bool|None),
datasheet_url, attributes (dict), raw_data (dict)
```

**Signature change (extend the base contract):** update `ProductScraper.fetch_product` in `scrapers/base.py` to accept an OPTIONAL pre-fetched text:
```python
def fetch_product(self, url: str, page_text: str | None = None) -> dict:
```
This is backward-compatible (existing/future bespoke scrapers can ignore `page_text`). The Exa scraper uses it to skip a redundant network fetch.

`fetch_product(url, page_text=None)` steps:
1. **Reuse first:** `text = page_text` if it is a non-empty string, else `text = exa_client.fetch_text(url, config.EXA_ENRICH_TEXT_MAXCHARS)` (the FALLBACK path — only hit when step 2's text wasn't carried, e.g. an old `located.csv` with no `page_text` column).
2. If `text` is None/empty → raise an exception (step3's caller turns exceptions into a retryable row). Message: `f"no page text for {url}"`.
3. Truncate for the model: `text_for_llm = text[:config.EXA_ENRICH_GEMINI_MAXCHARS]`.
4. Call Gemini with the STRICT extraction prompt (§5c) on `text_for_llm` to produce a JSON object.
5. Parse the JSON. Coerce to the exact contract:
   - Set `source = extract_domain(url)`, `source_url = url`.
   - Ensure list fields are lists, `attributes` is a dict, `raw_data = {"text_len": len(text), "text_source": "step2" if page_text else "refetch", "model": config.GEMINI_CHAT_MODEL}` (do NOT stuff the full page text into raw_data — keep CSV small).
   - `is_in_stock`: map to `True`/`False`/`None` only.
   - Any missing field → contract default (`None`, `[]`, or `{}`).
6. Return the dict. Do NOT print the full text.

Set `domain = "exa-generic"` and `rate_limit = config.EXA_REQUESTS_PER_SECOND`. Register via the dispatcher change in §5d, NOT via the `SCRAPERS` dict.

### 5c. Gemini extraction prompt (use `gemini_client.generate`)

System:
```
You extract structured data about ONE electronic component from a product/listing web page.
Return ONLY a single JSON object, no markdown fences, no commentary.
Use null for unknown fields. Do not invent values not supported by the page text.
```
User (fill in `{mpn}`, `{brand}`, `{page_text}`):
```
Known part number: {mpn}
Known brand: {brand}
Page text (markdown):
---
{page_text}
---
Return JSON with exactly these keys:
{
  "mpn": string|null,
  "brand": string|null,
  "product_name": string|null,
  "description": string|null,
  "sku": string|null,
  "categories": string[],
  "price": number|null,          // numeric unit price in the page's currency, no symbol
  "price_tiers": [{"qty": number, "price": number}],
  "is_in_stock": true|false|null,
  "datasheet_url": string|null,
  "attributes": object            // spec name -> value, e.g. {"Package":"TO-92","Vce":"160V"}
}
```
**Robust JSON parse:** Gemini may wrap in ```json fences. Strip a leading/trailing code fence before `json.loads`. On parse failure, retry the Gemini call ONCE; if it still fails, raise (row becomes retryable). Do NOT crash the whole run.

### 5d. Wire the fallback in `scrapers/__init__.py`

Change `get_scraper(domain)` so that when `SCRAPERS.get(domain)` is None, it returns the shared `ExaGeminiScraper()` instance instead of `None`. Add a module-level singleton:
```python
from scrapers.exa_gemini import ExaGeminiScraper
_EXA_FALLBACK = ExaGeminiScraper()

def get_scraper(domain: str) -> ProductScraper:
    return SCRAPERS.get(domain) or _EXA_FALLBACK
```
Because `get_scraper` now never returns None, `step3_enrich._process_row`'s `if scraper is None:` branch becomes dead for the CLI. LEAVE that branch in place (harmless) but note in a comment that with the Exa fallback it won't trigger. `needs_scraper.csv` will now only collect genuine Exa/Gemini failures via the existing exception path — that's fine.

**Rate limiting:** step3 builds a per-domain `TokenBucket` from `scraper.rate_limit`. Set `ExaGeminiScraper.rate_limit = config.EXA_REQUESTS_PER_SECOND`. But note: real throughput is also bounded by Exa's own client bucket inside `exa_client`. That double-limiting is acceptable (conservative). **Note:** when `page_text` is reused (no refetch), the Exa transport bucket isn't touched at all — so the effective step-3 rate for reused rows is bounded only by Gemini, which is faster. That's fine.

### 5e. Pass carried-over text through `step3_enrich._process_row`

In `_process_row`, read the new column and pass it to the scraper:
```python
page_text = row.get("page_text")          # present when located.csv came from the new step 2
...
data = scraper.fetch_product(url, page_text=page_text if page_text else None)
```
- `pd.read_csv(..., dtype=str)` yields `NaN` for empty cells; guard with the existing `_clean_str`-style check (or `page_text if isinstance(page_text, str) and page_text.strip() else None`) so a missing column/blank cell becomes `None`, triggering the refetch fallback in the scraper.
- Do NOT write `page_text` into `enriched.csv` output — it's an input-only column. `_process_row`'s returned `data` dict already excludes it (the scraper builds a fresh contract dict). Confirm no code copies `row["page_text"]` into the enriched result.
- **Bespoke scrapers:** they now receive a `page_text` kwarg they may ignore. Since the dispatcher only supplies `page_text` for the Exa fallback path, and bespoke scrapers do their own fetch, this is harmless. (The call site always passes it; a bespoke scraper's `fetch_product(self, url, page_text=None)` simply doesn't use it.)

**Net effect:** in the normal flow (step 2 → step 3 same run / same `located.csv`), step 3 makes **zero** Exa `/contents` calls — it extracts directly from the text step 2 already paid for. The refetch path exists only for backward compatibility with a `located.csv` produced before this change.

---

## 6. FastAPI UI (stateless, Vercel-ready)

### 6a. Layout (new files, do not disturb the CLI)
```
partfinder/
  api/
    __init__.py
    main.py            # FastAPI app + routes
    pipeline.py        # in-memory single-part pipeline (no CSV, no disk cache)
    static/
      index.html       # the simple UI (single file, no build step)
  vercel.json          # Vercel routing config
  requirements.txt     # add: fastapi, (mangum NOT needed on Vercel Python runtime)
```

### 6b. `api/pipeline.py` — the in-memory full pipeline
One function:
```python
def lookup_part(part_raw: str, brand: str | None = None, stock_qty=None) -> dict:
```
Steps (mirror the CLI logic but return a dict, never touch disk):
1. `info = normalize.parse_part(part_raw)` → `full_material, mpn, brand`.
2. **Step 1 (APIs):** if `info["mpn"]` and DigiKey creds present, build a `DigiKeyClient` (reuse the class from `step1_apis.py` — import it) and call `get_product_details(mpn)`; if hit, return `{"stage": "api", "source": "digikey", "data": _extract_digikey(product), ...}`. Else try Mouser the same way. Reuse `_extract_digikey`/`_extract_mouser`.
   - IMPORTANT: those clients take a `RateLimiter`; construct a fresh one per request (rate limiting matters less for a single lookup, but keep the interface). Wrap API calls in try/except; on any exception, fall through to step 2 (do not fail the request).
3. **Step 2 (locate):** call `step2_locate._build_queries(mpn, brand, full_material)` to get queries, then for each query call `search_client.search(q, num=5)`, run the SAME scoring/`_component_matches`/tiebreak logic to pick a winning URL. **Refactor:** extract step2's per-part selection into a reusable function `step2_locate.locate_one_row(row_dict, use_ai)` that returns `("located"|"unlocated", result_dict)` WITHOUT any file I/O (the current `_locate_one` already is pure — just make it importable / rename to public `locate_one`). The API calls that. The returned `located` dict now includes `page_text` (§4 carry-forward), so it's available in-memory here.
4. **Step 3 (enrich):** if located, `scraper = scrapers.get_scraper(domain)`; pass the carried text so NO second Exa call happens: `data = scraper.fetch_product(chosen_url, page_text=located_result.get("page_text"))`. Return `{"stage": "enriched", "source": domain, "data": data, "chosen_url": ...}`. (In the API path the text is always present from step 2, so the request makes exactly ONE Exa search call + one Gemini call — no `/contents` call.)
5. If unlocated → return `{"stage": "unlocated", "reason": ...}`. If enrich fails → return `{"stage": "located_only", "chosen_url": ..., "error": ...}`.

Return a single JSON-serializable dict. Coerce list/dict fields with the existing `_json_safe`-style logic ONLY if needed for the response (JSON can hold lists/dicts natively — prefer returning them raw for the UI).

**Disk-cache guard for serverless:** `config.py` currently does `d.mkdir(...)` for cache dirs at import time. On Vercel the only writable path is `/tmp`. Add to `config.py`: if env var `PARTFINDER_STATELESS=1` (set in `vercel.json`), point `DATA_DIR`/`CACHE_DIR`/etc. at `/tmp/partfinder/...` before the `mkdir` loop, and make `search_client`'s cache writes best-effort (wrap `cache_file.write_text` in try/except so a read-only FS never 500s the request). Reads that miss simply hit the network. Do this WITHOUT breaking the CLI (default unset → current behavior).

### 6c. `api/main.py`
```python
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from api.pipeline import lookup_part

app = FastAPI(title="PartFinder")

class LookupReq(BaseModel):
    part: str
    brand: str | None = None
    stock_qty: str | None = None

@app.post("/api/lookup")
def lookup(req: LookupReq):
    try:
        return lookup_part(req.part, req.brand, req.stock_qty)
    except Exception as e:
        return JSONResponse(status_code=500, content={"error": str(e)})

@app.get("/", response_class=HTMLResponse)
def index():
    return (Path(__file__).parent / "static/index.html").read_text()
```
Import paths: the app is imported as `api.main:app`. Ensure `partfinder/` is on `sys.path` OR use relative imports consistently. Simplest: run/deploy with working dir = `partfinder/`, imports like `import config`, `import search_client` resolve. On Vercel set the project root to `partfinder/`.

### 6d. `api/static/index.html` — the simple UI
Single self-contained HTML file (inline CSS + vanilla JS, no framework, no external CDN — Vercel serves it directly). Requirements:
- One text input for the part number/particulars, optional brand input, a "Look up" button.
- On submit → `fetch("/api/lookup", {method:"POST", headers:{'Content-Type':'application/json'}, body: JSON.stringify({part, brand})})`.
- Render the returned JSON as a clean key/value card: show `stage`, `source`, `chosen_url` (as a link), then the `data` fields (price, is_in_stock, datasheet_url as link, product_name, description, and an attributes table). Show a spinner while loading and the raw JSON in a collapsible `<details>` for debugging.
- Handle the three outcome shapes (api / enriched / located_only / unlocated) gracefully.
- No build step, no npm. Keep it under ~200 lines.

### 6e. `vercel.json`
```json
{
  "version": 2,
  "builds": [{ "src": "api/main.py", "use": "@vercel/python" }],
  "routes": [{ "src": "/(.*)", "dest": "api/main.py" }],
  "env": { "PARTFINDER_STATELESS": "1" }
}
```
Secrets (`EXA_API_KEY`, `GEMINI_API_KEY`, `DIGIKEY_*`, `MOUSER_API_KEY`) are set in the Vercel dashboard (Project → Settings → Environment Variables), NOT committed. `config.py` already reads them via `os.getenv`; `load_dotenv` is a no-op on Vercel (no `.env`), which is fine.

**Vercel Python note (verify at implement time, do not assume):** `@vercel/python` expects an ASGI/WSGI `app` object or a handler. FastAPI's `app` works with `@vercel/python` when exposed as module-level `app`. If the deploy fails, the fallback is a `api/index.py` with `from api.main import app as app`. Do NOT add `mangum` (that's for AWS Lambda, not needed here). Confirm current Vercel Python runtime docs before finalizing.

---

## 7. requirements.txt additions

Append (keep existing pins):
```
fastapi
uvicorn            # local dev only
```
`requests`, `pandas`, `python-dotenv`, `google-genai` (whatever `gemini_client` uses) are already present. Do NOT add `exa-py` — we call the HTTP API directly with `requests` (matches the existing Bright Data pattern and avoids an SDK dependency).

---

## 8. Testing / acceptance (do all before declaring done)

1. **Exa search client unit check:** `python -c "import search_client; print([{k:(v[:60] if k=='text' else v) for k,v in r.items()} for r in search_client.search('2N5551 buy india', 5)])"` → prints 5 dicts each with non-empty `snippet` AND a non-empty `text` key, no exception. Confirm cache file written under `data/cache/search/` with an `exa|`-prefixed key, and that the cached JSON contains the full `text` (not just snippet).
2. **Step 2 end-to-end (small):** run `python step2_locate.py --limit 3` against an existing `not_found.csv` → produces `located.csv` with a `page_text` column populated for located rows, no Bright Data calls.
3. **Step 3 reuse (primary path):** run `python step3_enrich.py --limit 3` on the `located.csv` from test 2 → `ExaGeminiScraper` runs, `enriched.csv` gets structured rows (price/is_in_stock/attributes where present), and **each enriched row's `raw_data.text_source == "step2"`** (proving no refetch). `needs_scraper.csv` only gets genuine failures.
   - **Refetch fallback check:** delete/blank the `page_text` column in a copy of `located.csv`, run step 3 → rows still enrich, `raw_data.text_source == "refetch"`. Confirms the fallback `/contents` path works.
4. **API local:** `cd partfinder && uvicorn api.main:app --reload`, open `http://localhost:8000/`, look up `2N5551` → UI shows enriched card end-to-end.
5. **Stateless guard:** run the API with `PARTFINDER_STATELESS=1` and a read-only project dir simulation (or just confirm cache writes are wrapped in try/except and a write failure does not 500 the request).
6. Verify NO code path still calls `api.brightdata.com` in step 2 (grep). Bright Data config vars may remain for rollback but must be unused by step 2.

---

## 9. Explicit non-goals / guardrails for the implementer

- Do NOT change step 1 (`step1_apis.py`) logic except to make `DigiKeyClient`, `MouserClient`, `_extract_digikey`, `_extract_mouser` importable (they already are — no change likely needed).
- Do NOT delete Bright Data code/keys; just stop step 2 from using them.
- Do NOT use Exa `summary`/`schema` mode (decision: Gemini does extraction).
- Do NOT re-fetch the winning page in step 3 when step-2 `page_text` is present — reuse it. The `/contents` fetch is a FALLBACK only (missing/blank `page_text`). Enforced/observable via `raw_data.text_source`.
- Do NOT set `numResults`/`num` to anything but 5.
- Do NOT nest `text` under `contents` on the `/contents` endpoint, and DO nest it under `contents` on the `/search` endpoint (§2). These are different — getting it wrong is the #1 Exa mistake.
- Do NOT add heavyweight deps (no exa-py, no mangum, no frontend framework).
- Preserve every existing CLI behavior: checkpointing, resume, rate limiting, `SearchQuotaExceeded` handling.
- If any Vercel/ASGI detail is uncertain at implement time, VERIFY against live docs — do not guess and ship.
