"""In-memory, stateless single-part lookup pipeline for the FastAPI UI.
Mirrors the CLI's step1 -> step2 -> step3 logic but never touches disk (aside
from search_client's best-effort cache, which fails open on read-only FS)."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import config
import normalize
import search_client
import step1_apis
import step2_locate
from scrapers import get_scraper


def _normalize_digikey(mpn: str, brand: str, raw: dict) -> dict:
    """Map _extract_digikey's DK_* keys onto the same contract the Exa/Gemini
    enrichment stage uses, so the UI's field table works for both sources."""
    attributes = {
        k[len("DK_SPEC_"):]: v
        for k, v in raw.items()
        if k.startswith("DK_SPEC_") and v not in (None, "")
    }
    is_in_stock = None
    qty = raw.get("DK_QuantityAvailable")
    if qty is not None:
        try:
            is_in_stock = float(qty) > 0
        except (TypeError, ValueError):
            is_in_stock = None

    return {
        "mpn": raw.get("DK_MPN") or mpn,
        "brand": raw.get("DK_Manufacturer") or brand,
        "product_name": raw.get("DK_ProductDescription"),
        "description": raw.get("DK_DetailedDescription") or raw.get("DK_ProductDescription"),
        "sku": None,
        "categories": [c for c in (raw.get("DK_Category"), raw.get("DK_Series")) if c],
        "price": raw.get("DK_UnitPrice"),
        "price_tiers": [],
        "is_in_stock": is_in_stock,
        "datasheet_url": raw.get("DK_DatasheetURL"),
        "attributes": attributes,
        "source": "digikey",
        "source_url": raw.get("DK_ProductURL"),
        "raw_data": raw,
    }


def _normalize_mouser(mpn: str, brand: str, raw: dict) -> dict:
    """Map _extract_mouser's MS_* keys onto the same contract the Exa/Gemini
    enrichment stage uses, so the UI's field table works for both sources."""
    attributes = {
        k[len("MS_SPEC_"):]: v
        for k, v in raw.items()
        if k.startswith("MS_SPEC_") and v not in (None, "")
    }
    price_tiers = []
    i = 1
    while f"MS_PriceBreak_{i}_Qty" in raw:
        qty = raw.get(f"MS_PriceBreak_{i}_Qty")
        price = raw.get(f"MS_PriceBreak_{i}_Price")
        if qty is not None and price is not None:
            price_tiers.append({"qty": qty, "price": price})
        i += 1

    is_in_stock = None
    in_stock_qty = raw.get("MS_AvailabilityInStock")
    if in_stock_qty is not None:
        try:
            is_in_stock = float(in_stock_qty) > 0
        except (TypeError, ValueError):
            is_in_stock = None

    return {
        "mpn": raw.get("MS_MPN") or mpn,
        "brand": raw.get("MS_Manufacturer") or brand,
        "product_name": raw.get("MS_Description"),
        "description": raw.get("MS_Description"),
        "sku": raw.get("MS_MouserPN"),
        "categories": [c for c in (raw.get("MS_Category"),) if c],
        "price": price_tiers[0]["price"] if price_tiers else None,
        "price_tiers": price_tiers,
        "is_in_stock": is_in_stock,
        "datasheet_url": raw.get("MS_DatasheetURL"),
        "attributes": attributes,
        "source": "mouser",
        "source_url": raw.get("MS_ProductDetailURL"),
        "raw_data": raw,
    }


def _try_digikey(mpn: str) -> dict | None:
    if not (config.DIGIKEY_CLIENT_ID and config.DIGIKEY_CLIENT_SECRET and config.DIGIKEY_ACCOUNT_ID):
        return None
    try:
        rl = step1_apis.RateLimiter(config.DIGIKEY_REQUESTS_PER_SECOND)
        client = step1_apis.DigiKeyClient(
            config.DIGIKEY_CLIENT_ID, config.DIGIKEY_CLIENT_SECRET, config.DIGIKEY_ACCOUNT_ID, rl
        )
        product = client.get_product_details(mpn)
        if product:
            return step1_apis._extract_digikey(product)
    except Exception:
        return None
    return None


def _try_mouser(mpn: str) -> dict | None:
    if not config.MOUSER_API_KEY:
        return None
    try:
        rl = step1_apis.RateLimiter(config.MOUSER_REQUESTS_PER_SECOND)
        client = step1_apis.MouserClient(config.MOUSER_API_KEY, rl)
        product = client.get_product(mpn)
        if product:
            return step1_apis._extract_mouser(product)
    except Exception:
        return None
    return None


def lookup_part(part_raw: str, brand: str | None = None, stock_qty=None) -> dict:
    """Run the full pipeline for one part, in memory. Returns a JSON-safe dict
    shaped as one of:
      {"stage": "api", "source": "digikey"|"mouser", "data": {...}}
      {"stage": "enriched", "source": domain, "data": {...}, "chosen_url": ...}
      {"stage": "located_only", "chosen_url": ..., "error": ...}
      {"stage": "unlocated", "reason": ...}
    """
    info = normalize.parse_part(part_raw)
    mpn = info["mpn"]
    full_material = info["full_material"]
    part_brand = brand or info["brand"]

    # Step 1 — DigiKey / Mouser APIs.
    if mpn:
        dk_data = _try_digikey(mpn)
        if dk_data:
            return {"stage": "api", "source": "digikey", "data": _normalize_digikey(mpn, part_brand, dk_data)}

        ms_data = _try_mouser(mpn)
        if ms_data:
            return {"stage": "api", "source": "mouser", "data": _normalize_mouser(mpn, part_brand, ms_data)}

    # Step 2 — locate via Exa search.
    row = {
        "full_material": full_material,
        "mpn": mpn,
        "brand": part_brand,
        "stock_qty": stock_qty,
    }
    try:
        kind, result = step2_locate.locate_one(row, use_ai=True)
    except search_client.SearchQuotaExceeded as exc:
        return {"stage": "unlocated", "reason": f"search_quota_exceeded: {exc}"}
    except Exception as exc:
        return {"stage": "unlocated", "reason": f"exception: {exc}"}

    if kind == "unlocated":
        return {"stage": "unlocated", "reason": result.get("reason", "unknown")}

    chosen_url = result["chosen_url"]
    domain = result["domain"]
    page_text = result.get("page_text")

    # Step 3 — enrich via the domain's scraper (bespoke or Exa+Gemini fallback).
    # page_text is carried over from step 2, so this makes no second Exa call.
    scraper = get_scraper(domain)
    try:
        data = scraper.fetch_product(
            chosen_url,
            page_text=page_text,
            mpn=mpn,
            brand=part_brand if part_brand != "UNKNOWN" else None,
            full_material=full_material,
        )
        return {"stage": "enriched", "source": domain, "data": data, "chosen_url": chosen_url}
    except Exception as exc:
        return {"stage": "located_only", "chosen_url": chosen_url, "error": str(exc)}
