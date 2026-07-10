"""Base class for per-product scrapers (Step 3).
Each site-specific scraper implements fetch_product(url) -> dict."""

from abc import ABC, abstractmethod


class ProductScraper(ABC):
    domain: str = "unknown"       # registrable domain, e.g. "utsource.net"
    rate_limit: float = 1.5       # requests/sec for this site

    @abstractmethod
    def fetch_product(
        self,
        url: str,
        page_text: str | None = None,
        mpn: str | None = None,
        brand: str | None = None,
        full_material: str | None = None,
        usage: dict | None = None,
    ) -> dict:
        """Fetch & parse one product page. MUST return a dict with EXACTLY
        these keys (use None / [] / {} for missing values):
            source, source_url, mpn, brand, product_name, description, sku,
            categories, price, price_tiers, is_in_stock, datasheet_url,
            attributes, raw_data

        `page_text` is an optional pre-fetched page text (e.g. carried over
        from step 2's Exa search). Bespoke scrapers that do their own fetch
        may ignore it.

        `mpn` / `brand` / `full_material` identify the part the caller is
        actually looking for. The generic Exa+Gemini scraper uses them to
        (a) target the right item when a page lists several parts, and
        (b) reject a page that does not specifically describe this part
        (rather than silently substituting a different one). Bespoke scrapers
        that fetch a known single-product URL may ignore them.

        `usage`: optional mutable dict; scrapers that call Exa/Gemini should
        accumulate cost/tokens into it in place (usage["exa_cost_usd"],
        usage["gemini_tokens"]). Bespoke scrapers that make no such calls may
        ignore it.
        """
