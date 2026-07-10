"""Step 2 — Locate: find the web URL for each not-found part.

Reads not_found.csv, searches the open web for each part (single query = the
raw full_material text), and has Gemini pick the single best result to buy
from among the raw Exa results. No deterministic scoring/filtering — a prior
exact-substring scorer was rejecting correct listings whenever the extracted
MPN didn't literally appear (e.g. a series prefix like "EV" folded into the
MPN by normalize.py, absent from a distributor's own catalog string), so
picking is left entirely to Gemini.

Outputs:
  located.csv   — parts with a chosen URL and domain
  unlocated.csv — parts where no acceptable result was found

CLI: python step2_locate.py [--no-ai] [--limit N]
"""

import argparse
import json
import sys
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime

import pandas as pd

import config
import gemini_client
import search_client
from logger import get_module_logger
from search_client import SearchQuotaExceeded, extract_domain

logger = get_module_logger("step2")


def _ts() -> str:
    return datetime.now().strftime("%H:%M:%S")


def _clean_str(val) -> str:
    """Coerce a cell to a stripped string. pandas reads empty CSV cells as NaN
    (a float), and `NaN or None` is NaN because NaN is truthy — so guard for it
    explicitly here. Returns "" for NaN/None/empty."""
    if val is None:
        return ""
    # NaN is the only value not equal to itself.
    if isinstance(val, float) and val != val:
        return ""
    s = str(val).strip()
    return "" if s.lower() == "nan" else s


def _ai_pick_best(
    results: list[dict],
    mpn: str | None,
    brand: str,
    full_material: str,
    use_ai: bool,
    usage: dict | None = None,
) -> tuple[dict | None, str | None, str | None]:
    """Ask Gemini to pick the single best result to buy this part from, out of
    the raw Exa search results (title/url/snippet). Also asks Gemini to infer
    the manufacturer part number from the raw part string, so a later
    DigiKey/Mouser retry has a clean MPN to search on even when
    normalize.py's naive pass-through wasn't one.

    Returns (chosen_result_or_None, ai_reason_or_None, ai_mpn_or_None). chosen
    is None if AI is unavailable/fails/rejects all candidates — the caller
    treats that as unlocated. ai_reason carries Gemini's stated reasoning (for
    either a pick or a rejection) so the caller/API/frontend can surface it;
    it's None only when the AI call itself failed before producing a reason.
    ai_mpn is Gemini's best-guess MPN parsed out of full_material, or None if
    it couldn't identify one or the call failed.

    `usage`: optional mutable dict, accumulates this call's Gemini token
    usage into usage["gemini_tokens"] (in place)."""
    if not use_ai or not config.USE_AI_FALLBACK or not gemini_client.available():
        logger.info("AI selection skipped (disabled or Gemini unavailable)")
        return None, None, None

    logger.info(f"AI selection: asking Gemini to pick best of {len(results)} candidates")
    lines = []
    for i, r in enumerate(results, 1):
        snippet = (r.get("snippet") or "").replace("\n", " ").strip()[:300]
        lines.append(f"{i}. {r['url']}\n   Title: {r.get('title', '')}\n   Snippet: {snippet}")

    system = (
        "You are matching an electronic component to the correct product page "
        "and choosing the best one to buy from. Reject pages that do not "
        "specifically describe the TARGET part (e.g. a category/listing page "
        "that only mentions it as one link among many, or a different part). "
        "Treat minor transcription differences (case, I/1/l confusion, missing "
        "hyphens/spaces, OCR-style digit/letter swaps) as the SAME part if the "
        "rest of the identifier matches. "
        "Among pages that DO specifically describe the TARGET part, pick the "
        "best one to buy from regardless of what kind of marketplace, "
        "distributor, reseller, or datasheet aggregator it is — a listing "
        "without visible price/stock is still an acceptable pick if it is "
        "otherwise the best (or only) match. Do not reject a page just "
        "because it lacks price or stock info. "
        "Also extract the manufacturer part number (MPN) for the TARGET part "
        "from its raw description — strip vendor/category labels, lot/date "
        "codes, and packaging suffixes that aren't part of the base part "
        "number. Do this regardless of whether you find a matching page."
    )
    user_prompt = (
        f"TARGET part number: {mpn or 'unknown'}\n"
        f"TARGET brand: {brand}\n"
        f"TARGET full description: {full_material}\n"
        f"Candidate pages:\n"
        + "\n".join(lines)
        + "\nWhich numbered candidate is the best page to buy this exact part from? "
        "Also give your best-guess manufacturer part number for the TARGET part."
    )

    response_schema = {
        "type": "object",
        "properties": {
            "choice": {
                "type": "integer",
                "description": "1-based candidate number to buy from, or 0 if none match.",
            },
            "reason": {
                "type": "string",
                "description": "Brief (<15 words) explanation of the choice, or of why every candidate was rejected.",
            },
            "mpn": {
                "type": "string",
                "description": "Best-guess manufacturer part number extracted from the TARGET full description, or empty string if none can be identified.",
            },
        },
        "required": ["choice", "reason", "mpn"],
    }

    try:
        # thinking=False: Gemini 2.5 spends its token budget on hidden reasoning
        # by default and a short answer can get cut to empty before any visible
        # output is emitted (same failure mode fixed for extraction in
        # scrapers/exa_gemini.py).
        reply = gemini_client.generate(
            user_prompt,
            system=system,
            max_tokens=200,
            thinking=False,
            response_schema=response_schema,
            usage=usage,
        )
        parsed = json.loads(reply)
        choice = int(parsed["choice"])
        reason = str(parsed.get("reason") or "(no reason given)")
        ai_mpn = str(parsed.get("mpn") or "").strip() or None
    except Exception as exc:
        logger.warning(f"AI selection: Gemini call/parse failed: {exc}")
        return None, None, None

    if ai_mpn:
        logger.info(f"AI selection: Gemini's inferred MPN: '{ai_mpn}'")

    if choice == 0:
        titles = [f"{i}. {r.get('title', '')}" for i, r in enumerate(results, 1)]
        logger.info(
            f"AI selection: Gemini rejected all candidates (NONE). Reason: {reason}\n"
            "Candidates were:\n" + "\n".join(titles)
        )
        return None, reason, ai_mpn

    idx = choice - 1
    if 0 <= idx < len(results):
        logger.info(
            f"AI selection: Gemini chose candidate {idx + 1} ({results[idx]['url']}). "
            f"Reason: {reason}"
        )
        return results[idx], reason, ai_mpn

    logger.warning(f"AI selection: Gemini chose out-of-range index {choice}")
    return None, reason, ai_mpn


def locate_one(row: dict, use_ai: bool, usage: dict | None = None) -> tuple[str, dict]:
    """Returns ("located"|"unlocated", result_dict). Pure — no file I/O — so
    it's reusable by both the CLI (over a CSV) and the stateless API pipeline
    (over a single in-memory row).

    Single search using the raw full_material text as-is (no derived MPN/brand
    query variants — those depend on normalize.py's MPN extraction, which can
    fold in series prefixes, e.g. "EV20D420K" instead of the base "20D420K").
    Gemini picks the single best result directly from the raw Exa results.

    `usage`: optional mutable dict, accumulates this call's Exa cost
    (usage["exa_cost_usd"]) and Gemini tokens (usage["gemini_tokens"]) in
    place, so a caller processing one part across several sub-calls (search +
    AI pick) can report a single running total.
    """
    full_material = _clean_str(row.get("full_material")) or ""
    mpn = _clean_str(row.get("mpn")) or None
    brand = _clean_str(row.get("brand")) or "UNKNOWN"
    stock_qty = row.get("stock_qty")
    query = full_material

    base = {
        "full_material": full_material,
        "mpn": mpn,
        "brand": brand,
        "stock_qty": stock_qty,
        "query": query,
    }

    logger.info(f"Search: querying Exa for '{query}' (num={config.EXA_NUM_RESULTS})")
    try:
        results = search_client.search(query, num=config.EXA_NUM_RESULTS, usage=usage)
    except SearchQuotaExceeded:
        raise
    except Exception as exc:
        logger.warning(f"Search: error for '{query}': {exc}")
        return "unlocated", {**base, "reason": f"search_error: {exc}"}

    if not results:
        logger.info(f"Search: no results for '{query}'")
        return "unlocated", {**base, "reason": "no_search_results"}

    logger.info(f"Search: got {len(results)} candidate(s) for '{query}'")
    chosen, ai_reason, ai_mpn = _ai_pick_best(results, mpn, brand, full_material, use_ai, usage=usage)
    if not chosen:
        candidate_titles = [r.get("title", "") for r in results]
        return "unlocated", {
            **base,
            "reason": "ai_no_match",
            "ai_reason": ai_reason or "(AI call failed)",
            "candidate_titles": candidate_titles,
            "ai_mpn": ai_mpn,
        }

    domain = extract_domain(chosen["url"])
    logger.info(f"Located: '{full_material}' -> {domain} (q='{query}')")
    return "located", {
        "full_material": full_material,
        "mpn": mpn,
        "brand": brand,
        "stock_qty": stock_qty,
        "domain": domain,
        "chosen_url": chosen["url"],
        "method": "ai",
        "query": query,
        "page_text": chosen.get("text", ""),
        "ai_mpn": ai_mpn,
    }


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


# Reasons that represent a transient failure (a crash or a network/API hiccup),
# not a real "we looked and found nothing". These are retried on the next run.
RETRYABLE_REASON_PREFIXES = ("exception", "search_error")


def _load_unlocated_done(csv_path) -> set:
    """full_materials in unlocated.csv that are genuinely done — i.e. their
    reason is NOT a retryable transient failure. Rows with a retryable reason
    are intentionally excluded so the next run reprocesses them."""
    if not csv_path.exists():
        return set()
    try:
        df = pd.read_csv(csv_path, dtype=str)
        if "full_material" not in df.columns:
            return set()
        if "reason" not in df.columns:
            return set(df["full_material"].str.strip().dropna().tolist())
        reason = df["reason"].astype(str).str.strip().str.lower()
        retryable = reason.str.startswith(RETRYABLE_REASON_PREFIXES)
        done = df.loc[~retryable, "full_material"].str.strip().dropna()
        return set(done.tolist())
    except Exception:
        pass
    return set()


def main(use_ai: bool = True, limit: int | None = None):
    if not config.NOT_FOUND_CSV.exists():
        print(f"[step2] {config.NOT_FOUND_CSV} not found. Run step1_apis.py first.")
        sys.exit(1)

    if not config.EXA_API_KEY:
        print("[step2] EXA_API_KEY is not set. Add it to partfinder/.env")
        sys.exit(1)

    df = pd.read_csv(config.NOT_FOUND_CSV, dtype=str)
    if limit:
        df = df.head(limit)

    already_located = _load_processed(config.LOCATED_CSV)
    already_unlocated = _load_unlocated_done(config.UNLOCATED_CSV)
    already_done = already_located | already_unlocated

    pending = [
        row for _, row in df.iterrows()
        if str(row.get("full_material", "")).strip() not in already_done
    ]

    print(f"[step2] {len(df)} not-found rows; {len(already_done)} already processed; {len(pending)} to locate.")

    if not pending:
        print("[step2] Nothing to do.")
        return

    located_rows: list[dict] = []
    unlocated_rows: list[dict] = []
    results_lock = threading.Lock()
    completed = 0
    quota_hit = False
    interrupted = False

    if config.LOCATED_CSV.exists():
        try:
            located_rows = pd.read_csv(config.LOCATED_CSV, dtype=str).to_dict("records")
        except Exception:
            pass
    if config.UNLOCATED_CSV.exists():
        try:
            udf = pd.read_csv(config.UNLOCATED_CSV, dtype=str)
            # Drop retryable-failure rows: they're being reprocessed this run, so
            # keeping the old entry would duplicate them in unlocated.csv.
            if "reason" in udf.columns:
                reason = udf["reason"].astype(str).str.strip().str.lower()
                udf = udf.loc[~reason.str.startswith(RETRYABLE_REASON_PREFIXES)]
            unlocated_rows = udf.to_dict("records")
        except Exception:
            pass

    def save_checkpoint():
        if located_rows:
            pd.DataFrame(located_rows).to_csv(config.LOCATED_CSV, index=False)
        if unlocated_rows:
            pd.DataFrame(unlocated_rows).to_csv(config.UNLOCATED_CSV, index=False)

    # NOTE: Step 2 is I/O-bound on the search API (rate-limited to 1 req/s),
    # so a small thread count is intentional.
    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = {
            executor.submit(locate_one, row.to_dict(), use_ai): row.to_dict()
            for row in pending
        }

        try:
            for future in as_completed(futures):
                try:
                    kind, result = future.result()
                except SearchQuotaExceeded as exc:
                    print(f"\n[{_ts()}] ██ SEARCH QUOTA EXCEEDED ██")
                    print(f"[{_ts()}] {exc}")
                    print(f"[{_ts()}] Progress saved. Re-run after quota resets.")
                    quota_hit = True
                    with results_lock:
                        save_checkpoint()
                    break
                except Exception as exc:
                    row = futures[future]
                    print(f"[{_ts()}] Unhandled error for {row.get('full_material')}: {exc}")
                    kind = "unlocated"
                    result = {
                        "full_material": row.get("full_material", ""),
                        "mpn": row.get("mpn", ""),
                        "brand": row.get("brand", ""),
                        "query": "",
                        "reason": f"exception: {exc}",
                    }

                with results_lock:
                    if kind == "located":
                        located_rows.append(result)
                    else:
                        unlocated_rows.append(result)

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

    if not quota_hit and not interrupted:
        print(f"\n[step2] Done. {completed} rows processed.")
    elif interrupted:
        print(f"\n[step2] Interrupted. {completed} rows processed before stop.")
    print(f"  located.csv   : {len(located_rows)} rows")
    print(f"  unlocated.csv : {len(unlocated_rows)} rows")
    if interrupted:
        raise KeyboardInterrupt


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Step 2: locate parts via open-web search.")
    parser.add_argument(
        "--no-ai", action="store_true",
        help="Disable AI selection. Since there is no deterministic fallback, "
        "every part will be marked unlocated — mainly useful for testing.",
    )
    parser.add_argument("--limit", type=int, default=None, help="Process at most N rows.")
    args = parser.parse_args()
    try:
        main(use_ai=not args.no_ai, limit=args.limit)
    except KeyboardInterrupt:
        sys.exit(130)
