"""PartFinder orchestrator.

Batch mode:
  python run.py --input ../stock/svb_csv.csv [--part-column NAME] [--limit N]
               [--skip-step1] [--only-step {1,2,3}] [--no-ai]

Single-part mode:
  python run.py --part "2N5401L UTC"
"""

import argparse
import json
import sys

import pandas as pd

import config
from logger import setup_logging, get_module_logger
from normalize import parse_part

logger = get_module_logger("run")


def _run_step1(input_csv: str, part_column: str | None, limit: int | None):
    from step1_apis import main as step1_main
    print("\n" + "=" * 60)
    print("  STEP 1 — DigiKey / Mouser API lookup")
    print("=" * 60)
    step1_main(input_csv=input_csv, part_column=part_column, limit=limit)


def _run_step2(use_ai: bool, limit: int | None):
    from step2_locate import main as step2_main
    print("\n" + "=" * 60)
    print("  STEP 2 — Open-web search (locate)")
    print("=" * 60)
    step2_main(use_ai=use_ai, limit=limit)


def _run_step3(limit: int | None):
    from step3_enrich import main as step3_main
    print("\n" + "=" * 60)
    print("  STEP 3 — Scrape enrichment")
    print("=" * 60)
    step3_main(limit=limit)


def _build_final():
    dfs = []
    if config.FOUND_CSV.exists():
        try:
            dfs.append(pd.read_csv(config.FOUND_CSV, dtype=str))
        except Exception:
            pass
    if config.ENRICHED_CSV.exists():
        try:
            dfs.append(pd.read_csv(config.ENRICHED_CSV, dtype=str))
        except Exception:
            pass

    if not dfs:
        print("[run] No found.csv or enriched.csv to merge into final.csv.")
        return

    final_df = pd.concat(dfs, ignore_index=True, sort=False)
    final_df = final_df.drop_duplicates(subset=["full_material"], keep="first")
    final_df.to_csv(config.FINAL_CSV, index=False)
    print(f"\n[run] final.csv written: {len(final_df)} rows → {config.FINAL_CSV}")


def _try_digikey_mouser(mpn: str) -> bool:
    """Tries DigiKey then Mouser for `mpn`, printing the result. Returns True
    if a match was found (caller should stop), False otherwise."""
    if config.DIGIKEY_CLIENT_ID and config.DIGIKEY_CLIENT_SECRET and config.DIGIKEY_ACCOUNT_ID:
        from step1_apis import DigiKeyClient, RateLimiter, _extract_digikey
        dk_rl = RateLimiter(config.DIGIKEY_REQUESTS_PER_SECOND)
        dk = DigiKeyClient(
            config.DIGIKEY_CLIENT_ID, config.DIGIKEY_CLIENT_SECRET,
            config.DIGIKEY_ACCOUNT_ID, dk_rl,
        )
        try:
            product = dk.get_product_details(mpn)
            if product:
                print(f"[run] Found on DigiKey ('{mpn}'):")
                print(json.dumps(_extract_digikey(product), indent=2, default=str))
                return True
        except Exception as exc:
            print(f"[run] DigiKey lookup failed: {exc}")

    if config.MOUSER_API_KEY:
        from step1_apis import MouserClient, RateLimiter, _extract_mouser
        ms_rl = RateLimiter(config.MOUSER_REQUESTS_PER_SECOND)
        ms = MouserClient(config.MOUSER_API_KEY, ms_rl)
        try:
            product = ms.get_product(mpn)
            if product:
                print(f"[run] Found on Mouser ('{mpn}'):")
                print(json.dumps(_extract_mouser(product), indent=2, default=str))
                return True
        except Exception as exc:
            print(f"[run] Mouser lookup failed: {exc}")

    return False


def _single_part_mode(part_str: str, use_ai: bool):
    """Locate and enrich a single part in memory. Does not write to any CSV.
    Shares the same locate_one() logic as the batch pipeline and the API
    (Exa search + Gemini pick), including the AI-inferred-MPN retry."""
    print(f"\n[run] Single-part mode: '{part_str}'\n")

    info = parse_part(part_str)
    print(f"  Search term : {info['mpn']}")
    print(f"  Brand       : {info['brand']}\n")

    if info["mpn"] is None:
        print("[run] Empty part string — skipping API and search steps.")
        return

    mpn = info["mpn"]
    brand = info["brand"]
    usage = {"gemini_tokens": 0, "exa_cost_usd": 0.0}

    # ── Step 1: try APIs in-memory ────────────────────────────────────────────
    if _try_digikey_mouser(mpn):
        return

    # ── Step 2: open-web search (Exa + Gemini pick) ──────────────────────────
    if not config.EXA_API_KEY:
        print("[run] Not found on APIs. Set EXA_API_KEY to enable web search.")
        return

    from step2_locate import locate_one
    from search_client import SearchQuotaExceeded

    print(f"[run] Not found on APIs. Searching the web for: '{mpn}'")
    row = {"full_material": info["full_material"], "mpn": mpn, "brand": brand, "stock_qty": None}
    try:
        kind, result = locate_one(row, use_ai=use_ai, usage=usage)
    except SearchQuotaExceeded as exc:
        print(f"[run] Search quota exceeded: {exc}")
        return
    except Exception as exc:
        print(f"[run] Search error: {exc}")
        return

    if kind == "unlocated":
        print(f"[run] Could not locate a confident match. Reason: {result.get('reason')}")
        if result.get("ai_reason"):
            print(f"  AI reason: {result['ai_reason']}")

        # Not found on DigiKey, Mouser, or the open web. If Gemini inferred a
        # cleaner MPN than the raw pass-through string, retry the APIs with it.
        ai_mpn = result.get("ai_mpn")
        if ai_mpn and ai_mpn != mpn:
            print(f"\n[run] Retrying DigiKey/Mouser with AI-inferred MPN: '{ai_mpn}'")
            if _try_digikey_mouser(ai_mpn):
                print(f"\n[run] AI tokens: {usage['gemini_tokens']}  Exa cost: ${usage['exa_cost_usd']:.4f}")
                return
            print(f"[run] No match on DigiKey or Mouser for '{ai_mpn}' either.")
        print(f"\n[run] AI tokens: {usage['gemini_tokens']}  Exa cost: ${usage['exa_cost_usd']:.4f}")
        return

    chosen_url = result["chosen_url"]
    domain = result["domain"]
    print(f"\n[run] Located via {result.get('method', 'ai')}: {chosen_url}")
    print(f"  Domain: {domain}")

    # ── Step 3: scrape if scraper exists ─────────────────────────────────────
    from scrapers import get_scraper
    scraper = get_scraper(domain)

    try:
        data = scraper.fetch_product(
            chosen_url,
            page_text=result.get("page_text"),
            mpn=mpn,
            brand=brand if brand != "UNKNOWN" else None,
            full_material=info["full_material"],
            usage=usage,
        )
        print(f"\n[run] Enriched from {domain}:")
        print(json.dumps(data, indent=2, default=str))
    except Exception as exc:
        print(f"[run] Scraper error for {chosen_url}: {exc}")
    finally:
        print(f"\n[run] AI tokens: {usage['gemini_tokens']}  Exa cost: ${usage['exa_cost_usd']:.4f}")


def main():
    parser = argparse.ArgumentParser(
        description="PartFinder — locate and enrich electronic component data.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            "  python run.py --input ../stock/svb_csv.csv\n"
            "  python run.py --input ../stock/svb_csv.csv --only-step 1\n"
            "  python run.py --part '2N5401L UTC'\n"
        ),
    )

    # Modes.
    parser.add_argument("--part", default=None, help="Single-part lookup mode.")
    parser.add_argument("--input", default=None, help="Stock CSV path (batch mode).")
    parser.add_argument("--part-column", default=None, help="Part-number column name.")

    # Step control.
    parser.add_argument("--only-step", type=int, choices=[1, 2, 3], default=None,
                        help="Run only this step (1, 2, or 3).")
    parser.add_argument("--skip-step1", action="store_true", help="Skip Step 1 (APIs).")
    parser.add_argument("--no-ai", action="store_true", help="Disable Gemini AI tiebreak.")
    parser.add_argument("--limit", type=int, default=None, help="Process at most N rows per step.")

    args = parser.parse_args()

    # ── Single-part mode ──────────────────────────────────────────────────────
    if args.part:
        _single_part_mode(args.part, use_ai=not args.no_ai)
        return

    # ── Batch mode ────────────────────────────────────────────────────────────
    if not args.input:
        parser.print_help()
        sys.exit(1)

    use_ai = not args.no_ai
    only = args.only_step

    try:
        if only == 1 or (only is None and not args.skip_step1):
            _run_step1(args.input, args.part_column, args.limit)
            if only:
                return

        if only == 2 or only is None:
            _run_step2(use_ai, args.limit)
            if only:
                return

        if only == 3 or only is None:
            _run_step3(args.limit)
            if only:
                return

        _build_final()
    except KeyboardInterrupt:
        # A step caught Ctrl+C, saved its checkpoint, and re-raised. Stop the
        # whole pipeline; do NOT build final.csv from partial data. Re-running
        # the same command resumes from where each step left off.
        print("\n[run] Pipeline interrupted. Partial progress is saved per step. "
              "Re-run the same command to resume.")
        sys.exit(130)


if __name__ == "__main__":
    setup_logging("partfinder", level="INFO")
    try:
        main()
    except KeyboardInterrupt:
        logger.info("Interrupted.")
        sys.exit(130)
