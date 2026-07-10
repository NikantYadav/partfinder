"""Generic fallback scraper (Step 3): uses Exa page text + Gemini extraction
for any domain without a bespoke scraper. Registered via scrapers/__init__.py,
NOT via the SCRAPERS dict (see §5d of EXA_MIGRATION_PLAN.md)."""

import json

import config
import exa_client
import gemini_client
from logger import get_module_logger
from scrapers.base import ProductScraper
from search_client import extract_domain

logger = get_module_logger("scraper.exa_gemini")

_SYSTEM_PROMPT = (
    "You extract structured data about ONE specific electronic component from a "
    "product/listing web page.\n"
    "You are given the TARGET part the user is looking for. The page may be a "
    "single-product page, or a category/listing page containing MANY different "
    "parts.\n"
    "Your job: find the data for the TARGET part ONLY.\n"
    "- If the page specifically describes the TARGET part, set \"found\": true "
    "and fill the fields from that part's data.\n"
    "- If the page does NOT specifically describe the TARGET part (e.g. it only "
    "lists it as one link among many, or describes different parts), set "
    "\"found\": false and leave the other fields null/empty. Do NOT substitute a "
    "different, similar-looking part.\n"
    "Return ONLY a single JSON object, no markdown fences, no commentary.\n"
    "Use null for unknown fields. Do not invent values not supported by the "
    "page text."
)

_USER_TEMPLATE = """\
TARGET part number: {mpn}
TARGET brand: {brand}
TARGET full description: {full_material}
Relevant excerpts from the page (may be non-contiguous snippets joined with "...",
not necessarily the full page):
---
{page_text}
---
Return JSON with exactly these keys:
{{
  "found": true|false,           // true ONLY if the page specifically describes the TARGET part
  "mpn": string|null,
  "brand": string|null,
  "product_name": string|null,
  "description": string|null,
  "sku": string|null,
  "categories": string[],
  "price": number|null,          // numeric unit price in the page's currency, no symbol
  "price_tiers": [{{"qty": number, "price": number}}],
  "is_in_stock": true|false|null,
  "datasheet_url": string|null,
  "attributes": object            // spec name -> value, e.g. {{"Package":"TO-92","Vce":"160V"}}
}}"""

_CONTRACT_DEFAULTS = {
    "mpn": None,
    "brand": None,
    "product_name": None,
    "description": None,
    "sku": None,
    "categories": [],
    "price": None,
    "price_tiers": [],
    "is_in_stock": None,
    "datasheet_url": None,
    "attributes": {},
}


def _strip_code_fence(text: str) -> str:
    t = text.strip()
    if t.startswith("```"):
        t = t.split("\n", 1)[1] if "\n" in t else t[3:]
        if t.rstrip().endswith("```"):
            t = t.rstrip()[:-3]
        t = t.strip()
        if t.lower().startswith("json"):
            t = t[4:].strip()
    return t


def _extract_json(
    mpn: str | None,
    brand: str | None,
    full_material: str | None,
    page_text: str,
    usage: dict | None = None,
) -> dict:
    user_prompt = _USER_TEMPLATE.format(
        mpn=mpn or "unknown",
        brand=brand or "unknown",
        full_material=full_material or "unknown",
        page_text=page_text,
    )

    last_exc = None
    for _ in range(2):  # one retry on parse failure
        # thinking=False so the full JSON completes within budget (Gemini 2.5
        # otherwise spends the token budget on hidden reasoning and truncates
        # the visible output -> unparseable JSON).
        reply = gemini_client.generate(
            user_prompt, system=_SYSTEM_PROMPT, max_tokens=2048, thinking=False, usage=usage
        )
        cleaned = _strip_code_fence(reply)
        try:
            return json.loads(cleaned)
        except json.JSONDecodeError as exc:
            last_exc = exc
            logger.warning(f"Extraction: Gemini reply not valid JSON, retrying: {exc}")
            continue
    raise RuntimeError(f"Gemini extraction returned unparseable JSON: {last_exc}")


class ExaGeminiScraper(ProductScraper):
    domain = "exa-generic"
    rate_limit = config.EXA_REQUESTS_PER_SECOND

    def fetch_product(
        self,
        url: str,
        page_text: str | None = None,
        mpn: str | None = None,
        brand: str | None = None,
        full_material: str | None = None,
        usage: dict | None = None,
    ) -> dict:
        # Full page text (from step 2's carry-over, or a refetch) still backs
        # `raw_data.text_len`/`text_source`, but is no longer what we hand to
        # Gemini directly. On pages with a large boilerplate preamble (nav
        # menus, category trees), a blind text[:N] slice can consume the whole
        # budget before ever reaching the real product data (observed on
        # allelcoelec.nl: product data started at char ~15000). Instead we
        # always ask Exa for query-targeted highlights, which extract the
        # page's most relevant snippets regardless of position.
        text_source = "step2"
        text = page_text if (isinstance(page_text, str) and page_text.strip()) else None
        if text is None:
            logger.info(f"Enrich: no carried-over page text, refetching {url}")
            text = exa_client.fetch_text(url, config.EXA_ENRICH_TEXT_MAXCHARS, usage=usage)
            text_source = "refetch"

        if not text:
            raise RuntimeError(f"no page text for {url}")

        highlight_query = " ".join(p for p in (mpn, brand, full_material) if p) or "product price stock specifications"
        logger.info(f"Enrich: fetching highlights for {url} (query='{highlight_query}')")
        text_for_llm = exa_client.fetch_highlights(
            url, query=highlight_query, max_chars=config.EXA_HIGHLIGHTS_MAXCHARS, usage=usage
        )
        highlights_used = bool(text_for_llm)
        if not text_for_llm:
            # Highlights unavailable (e.g. transient error) — fall back to the
            # blind slice rather than failing the whole enrichment.
            logger.warning(f"Enrich: highlights unavailable for {url}, falling back to blind text slice")
            text_for_llm = text[: config.EXA_ENRICH_GEMINI_MAXCHARS]

        logger.info(f"Enrich: extracting product data via Gemini for {url}")
        raw = _extract_json(mpn, brand, full_material, text_for_llm, usage=usage)

        # Reject a page that does not specifically describe the target part
        # (e.g. a category/listing page). Raising turns this into a retryable /
        # located_only outcome instead of a false "enriched" hit with a
        # substituted, wrong part. `found` defaults to True for backward
        # compatibility if the model omits it.
        if raw.get("found") is False:
            target = mpn or full_material or url
            logger.warning(f"Enrich: page does not specifically describe target part: {target} ({url})")
            raise RuntimeError(f"page does not specifically describe target part: {target} ({url})")

        logger.info(f"Enrich: extraction succeeded for {url}")

        result = dict(_CONTRACT_DEFAULTS)
        for key in result:
            val = raw.get(key)
            if val is not None:
                result[key] = val

        # Coerce types to the exact contract.
        if not isinstance(result["categories"], list):
            result["categories"] = []
        if not isinstance(result["price_tiers"], list):
            result["price_tiers"] = []
        if not isinstance(result["attributes"], dict):
            result["attributes"] = {}
        if result["is_in_stock"] not in (True, False, None):
            result["is_in_stock"] = None

        result["source"] = extract_domain(url)
        result["source_url"] = url
        result["raw_data"] = {
            "text_len": len(text),
            "text_source": text_source,
            "extraction_input": "highlights" if highlights_used else "blind_slice_fallback",
            "model": config.GEMINI_CHAT_MODEL,
        }
        return result
