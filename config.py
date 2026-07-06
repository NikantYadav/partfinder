"""
Central configuration for the partfinder pipeline.

Discovery-driven: there is NO predefined distributor allowlist. Step 2 searches
the open web and parses whatever domain each result lives on; Step 3 dispatches
by that domain to a scraper if one exists, else queues the domain for review.
"""

import os
from pathlib import Path

from dotenv import load_dotenv
import logging

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

# ── Paths ──────────────────────────────────────────────────────────────────

# On serverless (Vercel), the project directory is read-only; only /tmp is
# writable. PARTFINDER_STATELESS=1 (set in vercel.json) redirects all cache/
# output dirs there before the mkdir loop. Unset (default) preserves the CLI.
STATELESS = os.getenv("PARTFINDER_STATELESS", "0") == "1"

if STATELESS:
    DATA_DIR = Path("/tmp/partfinder/data")
else:
    DATA_DIR = BASE_DIR / "data"
CACHE_DIR = DATA_DIR / "cache"
OUTPUT_DIR = DATA_DIR / "output"
SEARCH_CACHE_DIR = CACHE_DIR / "search"
HTML_CACHE_DIR = CACHE_DIR / "html"

for d in (DATA_DIR, CACHE_DIR, OUTPUT_DIR, SEARCH_CACHE_DIR, HTML_CACHE_DIR):
    d.mkdir(parents=True, exist_ok=True)

FOUND_CSV = OUTPUT_DIR / "found.csv"
NOT_FOUND_CSV = OUTPUT_DIR / "not_found.csv"
LOCATED_CSV = OUTPUT_DIR / "located.csv"
UNLOCATED_CSV = OUTPUT_DIR / "unlocated.csv"
ENRICHED_CSV = OUTPUT_DIR / "enriched.csv"
NEEDS_SCRAPER_CSV = OUTPUT_DIR / "needs_scraper.csv"
SCRAPER_REPORT_MD = OUTPUT_DIR / "scraper_report.md"
FINAL_CSV = OUTPUT_DIR / "final.csv"

# ── API credentials ────────────────────────────────────────────────────────

DIGIKEY_CLIENT_ID = os.getenv("DIGIKEY_CLIENT_ID")
DIGIKEY_CLIENT_SECRET = os.getenv("DIGIKEY_CLIENT_SECRET")
DIGIKEY_ACCOUNT_ID = os.getenv("DIGIKEY_ACCOUNT_ID")
MOUSER_API_KEY = os.getenv("MOUSER_API_KEY")
LCSC_API_KEY = os.getenv("LCSC_API_KEY")

# Open-web search (Step 2) — Bright Data SERP API. Kept for rollback; step 2 no
# longer calls this (replaced by Exa below).
BRIGHTDATA_API_KEY = os.getenv("BRIGHTDATA_API_KEY")
BRIGHTDATA_ZONE = os.getenv("BRIGHTDATA_ZONE", "serp_api1")

# ── Exa (Step 2 search + Step 3 enrich) ──────────────────────────────────────
EXA_API_KEY = os.getenv("EXA_API_KEY")
EXA_SEARCH_URL = "https://api.exa.ai/search"
EXA_CONTENTS_URL = "https://api.exa.ai/contents"
EXA_NUM_RESULTS = 5                     # 5 results per query, per requirement
EXA_USER_LOCATION = "IN"                # two-letter ISO country code; biases /search results to India
EXA_SEARCH_TEXT_MAXCHARS = None         # None => request FULL page text (text: true), no cap.
                                        # Step 2 carries the winning page's full text into
                                        # step 3, so we do not want it truncated here.
EXA_ENRICH_TEXT_MAXCHARS = 12000        # cap applied ONLY when step 3 must fall back to a
                                        # fresh /contents fetch (winner text missing).
EXA_ENRICH_GEMINI_MAXCHARS = 12000      # hard cap on text length passed to Gemini for
                                        # extraction (protects token budget regardless of source).
EXA_HIGHLIGHTS_MAXCHARS = 8000          # max chars of Exa highlights (query-targeted excerpts)
                                        # requested per URL for step-3 extraction. Highlights skip
                                        # boilerplate (nav menus, category trees) that a blind
                                        # text[:N] slice can get stuck in on some sites — see the
                                        # allelcoelec.nl case where product data started at char
                                        # ~15000, past any reasonable flat truncation.
EXA_REQUESTS_PER_SECOND = 2.0           # Exa allows higher throughput than Bright Data
EXA_MAX_RETRIES = 5
EXA_RETRY_BACKOFF = 3.0
EXA_TIMEOUT = 60                        # seconds

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
GEMINI_CHAT_MODEL = os.getenv("GEMINI_CHAT_MODEL", "gemini-2.5-flash")

USE_AI_FALLBACK = os.getenv("USE_AI_FALLBACK", "true").lower() == "true"

# ── Rate limits / retry tuning ─────────────────────────────────────────────

DIGIKEY_REQUESTS_PER_SECOND = 1.0
MOUSER_REQUESTS_PER_SECOND = 1.0
LCSC_REQUESTS_PER_SECOND = 2.0
SEARCH_REQUESTS_PER_SECOND = 1.0

# Default per-site scrape rate when a scraper does not override it.
# No fixed allowlist — scrapers declare their own rate_limit; this is the fallback.
DEFAULT_SCRAPER_RATE_LIMIT = 1.5

MAX_RETRIES = 6
RETRY_BACKOFF = 5.0
SAVE_EVERY = 10

# Bright Data SERP retry tuning (Step 2). A 429 whose Retry-After exceeds this
# threshold is treated as a daily-quota stop (checkpoint & halt); a smaller one
# is a transient throttle and is retried with backoff.
SEARCH_MAX_RETRIES = 5
SEARCH_RETRY_BACKOFF = 3.0
SEARCH_QUOTA_THRESHOLD = 300
