"""Registry of site scrapers, keyed by registrable domain.

STARTS EMPTY. Add entries only when a bespoke scraper file is written for a
domain that appears in needs_scraper.csv — bespoke scrapers take priority.
Any domain without one falls back to the generic Exa+Gemini scraper.

To register a new bespoke scraper after writing scrapers/<domain>.py:
    from scrapers.<domain_module> import MyScraper
    SCRAPERS["domain.com"] = MyScraper()
"""
from scrapers.base import ProductScraper  # noqa: F401
from scrapers.exa_gemini import ExaGeminiScraper

SCRAPERS: dict[str, ProductScraper] = {}

_EXA_FALLBACK = ExaGeminiScraper()


def get_scraper(domain: str) -> ProductScraper:
    """Return the bespoke ProductScraper for domain if one is registered,
    else the shared Exa+Gemini fallback. Never returns None."""
    return SCRAPERS.get(domain) or _EXA_FALLBACK
