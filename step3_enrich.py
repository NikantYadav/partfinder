"""Step 3 — Enrich: dispatch located URLs to site-specific scrapers.

Reads located.csv, groups rows by domain.
- domain in SCRAPERS  → fetch_product(url) → enriched.csv
- domain NOT in SCRAPERS → needs_scraper.csv (with count summary printed to stdout)

CLI: python step3_enrich.py [--limit N]
"""

import argparse
import json
import sys
import threading
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime

import pandas as pd

import config
from http_client import TokenBucket
from logger import get_module_logger
from scrapers import SCRAPERS, get_scraper

logger = get_module_logger("step3")


def _ts() -> str:
    return datetime.now().strftime("%H:%M:%S")


def _load_processed(csv_path) -> set:
    if not csv_path.exists():
        return set()
    try:
        df = pd.read_csv(csv_path, dtype=str)
        if "full_material" in df.columns:
            return set(df["full_material"].str.strip().dropna().tolist())
    except Exception:
        pass
    return set()


def _load_needs_scraper_done(csv_path) -> set:
    """full_materials in needs_scraper.csv that are genuinely done — i.e. they
    have NO error (just awaiting a scraper). Rows with a non-empty error are a
    transient scrape failure and are excluded so they get retried."""
    if not csv_path.exists():
        return set()
    try:
        df = pd.read_csv(csv_path, dtype=str)
        if "full_material" not in df.columns:
            return set()
        if "error" not in df.columns:
            return set(df["full_material"].str.strip().dropna().tolist())
        err = df["error"].fillna("").astype(str).str.strip()
        done = df.loc[err == "", "full_material"].str.strip().dropna()
        return set(done.tolist())
    except Exception:
        pass
    return set()


def _json_safe(val):
    if isinstance(val, (list, dict)):
        return json.dumps(val, ensure_ascii=False)
    return val


def _process_row(row: dict, domain_buckets: dict, domain_buckets_lock: threading.Lock) -> tuple[str, dict]:
    """Returns ("enriched"|"needs_scraper", result_dict)."""
    domain = str(row.get("domain", "")).strip()
    url = str(row.get("chosen_url", "")).strip()
    full_material = str(row.get("full_material", "")).strip()
    mpn = row.get("mpn")
    brand = row.get("brand")
    stock_qty = row.get("stock_qty")
    raw_page_text = row.get("page_text")
    page_text = raw_page_text if isinstance(raw_page_text, str) and raw_page_text.strip() else None

    # Coerce NaN/blank identity fields (dtype=str CSV reads yield NaN floats)
    # to clean strings/None before handing them to the scraper's extraction.
    mpn_s = mpn if isinstance(mpn, str) and mpn.strip() and mpn.strip().lower() != "nan" else None
    brand_s = brand if isinstance(brand, str) and brand.strip() and brand.strip().lower() != "nan" else None

    # get_scraper never returns None now (falls back to the Exa+Gemini generic
    # scraper), so this branch is dead for the CLI. Left in place as a guard.
    scraper = get_scraper(domain)

    if scraper is None:
        return "needs_scraper", {
            "full_material": full_material,
            "mpn": mpn,
            "brand": brand,
            "domain": domain,
            "chosen_url": url,
            "error": "",
        }

    # Get or create a per-domain TokenBucket (thread-safe).
    with domain_buckets_lock:
        if domain not in domain_buckets:
            rate = getattr(scraper, "rate_limit", config.DEFAULT_SCRAPER_RATE_LIMIT)
            domain_buckets[domain] = TokenBucket(rate)
        bucket = domain_buckets[domain]

    try:
        data = scraper.fetch_product(
            url,
            page_text=page_text,
            mpn=mpn_s,
            brand=brand_s,
            full_material=full_material or None,
        )
        # Merge pipeline identity fields (overwrite with located.csv values for consistency).
        data["full_material"] = full_material
        if mpn and not data.get("mpn"):
            data["mpn"] = mpn
        if brand and not data.get("brand"):
            data["brand"] = brand
        if stock_qty is not None:
            data["stock_qty"] = stock_qty
        # JSON-encode list/dict fields for CSV storage.
        for key in ("categories", "price_tiers", "attributes", "raw_data"):
            data[key] = _json_safe(data.get(key, [] if key in ("categories", "price_tiers") else {}))
        return "enriched", data

    except Exception as exc:
        print(f"[{_ts()}] ERROR enriching {url}: {exc}")
        return "needs_scraper", {
            "full_material": full_material,
            "mpn": mpn,
            "brand": brand,
            "domain": domain,
            "chosen_url": url,
            "error": str(exc),
        }


def _write_scraper_report(rows: list[dict]):
    """Write a Markdown ranking of domains that need a scraper, sorted by how
    many parts they'd unlock. One example part + URL per domain helps whoever
    writes the scraper. Reflects the FULL accumulated needs_scraper.csv."""
    if not rows:
        # Nothing left to scrape — leave a note rather than a stale ranking.
        config.SCRAPER_REPORT_MD.write_text(
            "# Scraper Build Report\n\n"
            "All located domains have scrapers — `needs_scraper.csv` is empty.\n",
            encoding="utf-8",
        )
        return

    counts: dict[str, int] = defaultdict(int)
    examples: dict[str, str] = {}
    for r in rows:
        domain = r.get("domain") or "unknown"
        counts[domain] += 1
        if domain not in examples:
            examples[domain] = r.get("chosen_url", "")

    total = len(rows)
    ranked = sorted(counts.items(), key=lambda x: (-x[1], x[0]))

    lines = [
        "# Scraper Build Report",
        "",
        f"_Generated by step3_enrich. {total} parts located on "
        f"{len(ranked)} domains that have no scraper yet._",
        "",
        "Build scrapers top-down — the highest-ranked domain unlocks the most parts. "
        "For each: add `scrapers/<domain>.py` (subclass `ProductScraper`), register it "
        "in `scrapers/__init__.py`, then re-run step 3.",
        "",
        "| Rank | Domain | Parts | Share | Example URL |",
        "| ---: | :--- | ---: | ---: | :--- |",
    ]
    for i, (domain, count) in enumerate(ranked, 1):
        share = f"{100 * count / total:.0f}%"
        ex = examples.get(domain, "")
        lines.append(f"| {i} | `{domain}` | {count} | {share} | {ex} |")
    lines.append("")

    config.SCRAPER_REPORT_MD.write_text("\n".join(lines), encoding="utf-8")


def _print_needs_scraper_summary(rows: list[dict]):
    # Always (re)build the report from the full accumulated needs_scraper.csv so
    # the ranking is complete even when this run only processed a few new rows.
    report_rows = rows
    if config.NEEDS_SCRAPER_CSV.exists():
        try:
            report_rows = pd.read_csv(config.NEEDS_SCRAPER_CSV, dtype=str).to_dict("records")
        except Exception:
            pass

    _write_scraper_report(report_rows)

    if not report_rows:
        print("\n[step3] needs_scraper.csv is empty — all domains had scrapers.")
        return

    counts: dict[str, int] = defaultdict(int)
    for r in report_rows:
        counts[r.get("domain") or "unknown"] += 1

    print("\n" + "=" * 60)
    print("  DOMAINS NEEDING SCRAPERS (sorted by impact)")
    print("  Write scrapers/<domain>.py and re-run step3_enrich.py")
    print("=" * 60)
    for domain, count in sorted(counts.items(), key=lambda x: (-x[1], x[0])):
        print(f"  {count:>5} parts  →  {domain}")
    print("=" * 60)
    print(f"  Total unscraped: {len(report_rows)} parts across {len(counts)} domains")
    print(f"  CSV:    {config.NEEDS_SCRAPER_CSV}")
    print(f"  Report: {config.SCRAPER_REPORT_MD}")
    print("=" * 60 + "\n")


def main(limit: int | None = None):
    if not config.LOCATED_CSV.exists():
        print(f"[step3] {config.LOCATED_CSV} not found. Run step2_locate.py first.")
        sys.exit(1)

    located_df = pd.read_csv(config.LOCATED_CSV, dtype=str)
    if limit:
        located_df = located_df.head(limit)

    processed = _load_processed(config.ENRICHED_CSV)
    needs_processed = _load_needs_scraper_done(config.NEEDS_SCRAPER_CSV)
    already_done = processed | needs_processed

    pending = [
        row for _, row in located_df.iterrows()
        if str(row.get("full_material", "")).strip() not in already_done
    ]

    print(f"[step3] {len(located_df)} located rows; {len(already_done)} already processed; {len(pending)} to process.")

    if not pending:
        print("[step3] Nothing to do.")
        return

    enriched_rows: list[dict] = []
    needs_scraper_rows: list[dict] = []
    results_lock = threading.Lock()
    domain_buckets: dict[str, TokenBucket] = {}
    domain_buckets_lock = threading.Lock()
    completed = 0
    interrupted = False

    # Seed from existing outputs so checkpoint saves append correctly.
    if config.ENRICHED_CSV.exists():
        try:
            enriched_rows = pd.read_csv(config.ENRICHED_CSV, dtype=str).to_dict("records")
        except Exception:
            pass
    if config.NEEDS_SCRAPER_CSV.exists():
        try:
            ndf = pd.read_csv(config.NEEDS_SCRAPER_CSV, dtype=str)
            # Drop errored rows: they're being retried this run, so keeping the
            # old entry would duplicate them in needs_scraper.csv.
            if "error" in ndf.columns:
                err = ndf["error"].fillna("").astype(str).str.strip()
                ndf = ndf.loc[err == ""]
            needs_scraper_rows = ndf.to_dict("records")
        except Exception:
            pass

    def save_checkpoint():
        if enriched_rows:
            pd.DataFrame(enriched_rows).to_csv(config.ENRICHED_CSV, index=False)
        if needs_scraper_rows:
            pd.DataFrame(needs_scraper_rows).to_csv(config.NEEDS_SCRAPER_CSV, index=False)

    max_workers = max(len(SCRAPERS), 1) * 2 if SCRAPERS else 1

    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = {
            executor.submit(_process_row, row.to_dict(), domain_buckets, domain_buckets_lock): row.to_dict()
            for row in pending
        }

        try:
            for future in as_completed(futures):
                try:
                    kind, result = future.result()
                except Exception as exc:
                    row = futures[future]
                    print(f"[{_ts()}] Unhandled exception for {row.get('full_material')}: {exc}")
                    kind = "needs_scraper"
                    result = {
                        "full_material": row.get("full_material", ""),
                        "mpn": row.get("mpn", ""),
                        "brand": row.get("brand", ""),
                        "domain": row.get("domain", ""),
                        "chosen_url": row.get("chosen_url", ""),
                        "error": str(exc),
                    }

                with results_lock:
                    if kind == "enriched":
                        enriched_rows.append(result)
                        print(f"[{_ts()}] enriched: {result.get('full_material')}")
                    else:
                        needs_scraper_rows.append(result)

                    completed += 1
                    if completed % config.SAVE_EVERY == 0:
                        save_checkpoint()
                        print(f"[{_ts()}] Checkpoint: {completed}/{len(pending)}")
        except KeyboardInterrupt:
            interrupted = True
            print(f"\n[{_ts()}] ██ INTERRUPTED (Ctrl+C) — stopping after in-flight work ██")
            for f in futures:
                f.cancel()
            with results_lock:
                save_checkpoint()
            print(f"[{_ts()}] Progress saved ({completed} rows). Re-run to resume.")

    save_checkpoint()
    if interrupted:
        print(f"\n[step3] Interrupted. {completed} rows processed before stop.")
    else:
        print(f"\n[step3] Done. {completed} rows processed.")
    print(f"  enriched.csv   : {len(enriched_rows)} rows")
    print(f"  needs_scraper  : {len(needs_scraper_rows)} rows")

    _print_needs_scraper_summary(needs_scraper_rows)

    if interrupted:
        raise KeyboardInterrupt


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Step 3: enrich located parts via site scrapers.")
    parser.add_argument("--limit", type=int, default=None, help="Process at most N rows.")
    args = parser.parse_args()
    try:
        main(limit=args.limit)
    except KeyboardInterrupt:
        sys.exit(130)
