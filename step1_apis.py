"""Step 1 — APIs: query DigiKey and Mouser for each part in a stock CSV.

Auto-detects the part column (Particulars / VISHAY PART NUMBER / full material number).
Outputs:
  found.csv     — parts with full API detail (source = "digikey" or "mouser")
  not_found.csv — parts with no API hit, ready for Step 2

CLI: python step1_apis.py --input <csv> [--part-column NAME] [--limit N]
"""

import argparse
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime

import pandas as pd
import requests

import config
from logger import setup_logging, get_module_logger
from normalize import parse_part

logger = get_module_logger("step1")


TOKEN_URL = "https://api.digikey.com/v1/oauth2/token"
MOUSER_SEARCH_URL = "https://api.mouser.com/api/v1/search/partnumber"

SITE = "IN"
LANGUAGE = "en"
CURRENCY = "INR"

DAILY_QUOTA_THRESHOLD = 300


def _ts() -> str:
    return datetime.now().strftime("%H:%M:%S")


# ── Rate limiter (from stock/digikey.py) ──────────────────────────────────────

class RateLimiter:
    def __init__(self, calls_per_second: float):
        self._lock = threading.Lock()
        self._min_interval = 1.0 / calls_per_second
        self._last_call: float = 0.0

    def wait(self):
        with self._lock:
            now = time.monotonic()
            wait_time = self._min_interval - (now - self._last_call)
            if wait_time > 0:
                time.sleep(wait_time)
            self._last_call = time.monotonic()


class DailyQuotaExceeded(Exception):
    def __init__(self, retry_after_secs: int):
        self.retry_after_secs = retry_after_secs
        hours = retry_after_secs / 3600
        super().__init__(
            f"Daily quota exhausted — Retry-After: {retry_after_secs}s (~{hours:.1f}h)."
        )


# ── DigiKey client (ported from stock/digikey.py) ────────────────────────────

class DigiKeyClient:
    def __init__(self, client_id, client_secret, account_id, rate_limiter: RateLimiter):
        self.client_id = client_id
        self.client_secret = client_secret
        self.account_id = account_id
        self.access_token = None
        self.token_expiry = 0
        self._token_lock = threading.Lock()
        self._rate_limiter = rate_limiter

    def get_access_token(self):
        logger.debug("Fetching DigiKey access token...")
        resp = requests.post(
            TOKEN_URL,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            data={
                "client_id": self.client_id,
                "client_secret": self.client_secret,
                "grant_type": "client_credentials",
            },
            timeout=30,
        )
        resp.raise_for_status()
        data = resp.json()
        self.access_token = data["access_token"]
        self.token_expiry = time.time() + data.get("expires_in", 600) - 30
        logger.debug("DigiKey access token acquired.")

    def ensure_token(self):
        if self.access_token is None or time.time() >= self.token_expiry:
            with self._token_lock:
                if self.access_token is None or time.time() >= self.token_expiry:
                    self.get_access_token()

    def build_headers(self):
        self.ensure_token()
        return {
            "Authorization": f"Bearer {self.access_token}",
            "X-DIGIKEY-Client-Id": self.client_id,
            "X-DIGIKEY-Account-Id": self.account_id,
            "X-DIGIKEY-Locale-Site": SITE,
            "X-DIGIKEY-Locale-Language": LANGUAGE,
            "X-DIGIKEY-Locale-Currency": CURRENCY,
        }

    @staticmethod
    def _parse_error(response) -> str:
        try:
            body = response.json()
        except Exception:
            return f"HTTP {response.status_code}"
        parts = []
        if body.get("title"):
            parts.append(body["title"])
        if body.get("detail"):
            parts.append(body["detail"])
        retry_after = response.headers.get("Retry-After")
        if retry_after:
            parts.append(f"Retry-After={retry_after}s")
        return " | ".join(parts) if parts else f"HTTP {response.status_code}"

    def get_product_details(self, product_number):
        url = f"https://api.digikey.com/products/v4/search/{product_number}/productdetails"
        for attempt in range(1, config.MAX_RETRIES + 1):
            try:
                self._rate_limiter.wait()
                resp = requests.get(url, headers=self.build_headers(), timeout=30)

                if resp.status_code == 401:
                    with self._token_lock:
                        self.get_access_token()
                    resp = requests.get(url, headers=self.build_headers(), timeout=30)

                if resp.status_code in (400, 404):
                    return None

                if resp.status_code == 429:
                    err = self._parse_error(resp)
                    raw_ra = resp.headers.get("Retry-After", "")
                    try:
                        retry_after_secs = int(raw_ra)
                    except (ValueError, TypeError):
                        retry_after_secs = None
                    if retry_after_secs and retry_after_secs > DAILY_QUOTA_THRESHOLD:
                        raise DailyQuotaExceeded(retry_after_secs)
                    wait = retry_after_secs if retry_after_secs else config.RETRY_BACKOFF * (2 ** (attempt - 1))
                    print(f"[{_ts()}][DigiKey] Rate limited — waiting {wait:.0f}s")
                    time.sleep(wait)
                    continue

                if resp.status_code >= 500:
                    if attempt < config.MAX_RETRIES:
                        wait = config.RETRY_BACKOFF * attempt
                        time.sleep(wait)
                        continue
                    resp.raise_for_status()

                resp.raise_for_status()
                return resp.json().get("Product")

            except requests.exceptions.Timeout:
                if attempt < config.MAX_RETRIES:
                    time.sleep(config.RETRY_BACKOFF * attempt)
                else:
                    raise
            except requests.exceptions.ConnectionError:
                if attempt < config.MAX_RETRIES:
                    time.sleep(config.RETRY_BACKOFF * attempt)
                else:
                    raise

        return None


def _extract_digikey(product) -> dict:
    if not product:
        return {}
    output = {
        "DK_Manufacturer": product.get("Manufacturer", {}).get("Name"),
        "DK_MPN": product.get("ManufacturerProductNumber"),
        "DK_ProductDescription": product.get("Description", {}).get("ProductDescription"),
        "DK_DetailedDescription": product.get("Description", {}).get("DetailedDescription"),
        "DK_Category": product.get("Category", {}).get("Name"),
        "DK_Series": product.get("Series", {}).get("Name"),
        "DK_ProductStatus": product.get("ProductStatus", {}).get("Status"),
        "DK_UnitPrice": product.get("UnitPrice"),
        "DK_QuantityAvailable": product.get("QuantityAvailable"),
        "DK_ManufacturerPublicQuantity": product.get("ManufacturerPublicQuantity"),
        "DK_LeadWeeks": product.get("ManufacturerLeadWeeks"),
        "DK_NormallyStocking": product.get("NormallyStocking"),
        "DK_Discontinued": product.get("Discontinued"),
        "DK_EndOfLife": product.get("EndOfLife"),
        "DK_ProductURL": product.get("ProductUrl"),
        "DK_DatasheetURL": product.get("DatasheetUrl"),
        "DK_RoHS": product.get("Classifications", {}).get("RohsStatus"),
        "DK_REACH": product.get("Classifications", {}).get("ReachStatus"),
        "DK_MSL": product.get("Classifications", {}).get("MoistureSensitivityLevel"),
    }
    for param in product.get("Parameters", []):
        name = param.get("ParameterText")
        val = param.get("ValueText")
        if name and val:
            safe = name.replace("/", "_").replace("\\", "_").replace(":", "_").replace(",", "_").strip()
            output[f"DK_SPEC_{safe}"] = val
    return output


# ── Mouser client (ported from stock/mouser.py) ──────────────────────────────

class MouserClient:
    def __init__(self, api_key, rate_limiter: RateLimiter):
        self.api_key = api_key
        self._rate_limiter = rate_limiter

    def get_product(self, part_number):
        payload = {
            "SearchByPartRequest": {
                "mouserPartNumber": part_number,
                "partSearchOptions": "",
                "mouserPaysCustomsAndDuties": False,
            }
        }
        for attempt in range(1, config.MAX_RETRIES + 1):
            try:
                self._rate_limiter.wait()
                resp = requests.post(
                    MOUSER_SEARCH_URL,
                    params={"apiKey": self.api_key},
                    json=payload,
                    timeout=30,
                )

                if resp.status_code == 403:
                    wait = config.RETRY_BACKOFF * 2 * (2 ** (attempt - 1))
                    time.sleep(wait)
                    continue

                if resp.status_code == 429:
                    wait = config.RETRY_BACKOFF * (2 ** (attempt - 1))
                    time.sleep(wait)
                    continue

                if resp.status_code >= 500:
                    if attempt < config.MAX_RETRIES:
                        time.sleep(config.RETRY_BACKOFF * attempt)
                        continue
                    resp.raise_for_status()

                resp.raise_for_status()
                data = resp.json()
                errors = data.get("Errors", [])
                if errors:
                    return None
                parts = data.get("SearchResults", {}).get("Parts", [])
                return parts[0] if parts else None

            except requests.exceptions.Timeout:
                if attempt < config.MAX_RETRIES:
                    time.sleep(config.RETRY_BACKOFF * attempt)
                else:
                    raise
            except requests.exceptions.ConnectionError:
                if attempt < config.MAX_RETRIES:
                    time.sleep(config.RETRY_BACKOFF * attempt)
                else:
                    raise

        return None


def _extract_mouser(product) -> dict:
    if not product:
        return {}
    output = {
        "MS_Manufacturer": product.get("Manufacturer"),
        "MS_MPN": product.get("ManufacturerPartNumber"),
        "MS_MouserPN": product.get("MouserPartNumber"),
        "MS_Description": product.get("Description"),
        "MS_Category": product.get("Category"),
        "MS_LifecycleStatus": product.get("LifecycleStatus"),
        "MS_LeadTime": product.get("LeadTime"),
        "MS_Availability": product.get("Availability"),
        "MS_AvailabilityInStock": product.get("AvailabilityInStock"),
        "MS_FactoryStock": product.get("FactoryStock"),
        "MS_MinOrderQty": product.get("Min"),
        "MS_ROHSStatus": product.get("ROHSStatus"),
        "MS_ProductDetailURL": product.get("ProductDetailUrl"),
        "MS_DatasheetURL": product.get("DataSheetUrl"),
        "MS_Discontinued": product.get("IsDiscontinued"),
    }
    for idx, pb in enumerate(product.get("PriceBreaks", []), start=1):
        output[f"MS_PriceBreak_{idx}_Qty"] = pb.get("Quantity")
        output[f"MS_PriceBreak_{idx}_Price"] = pb.get("Price")
    for attr in product.get("ProductAttributes", []):
        name = attr.get("AttributeName")
        val = attr.get("AttributeValue")
        if name and val:
            safe = name.replace("/", "_").replace("\\", "_").replace(":", "_").replace(",", "_").strip()
            output[f"MS_SPEC_{safe}"] = val
    return output


# ── Column auto-detection ─────────────────────────────────────────────────────

PART_COLUMN_CANDIDATES = ["Particulars", "VISHAY PART NUMBER", "full material number"]
QTY_COLUMN_CANDIDATES = ["Quantity", "QTY", "Stock Quantity"]


def _detect_column(columns, candidates):
    for col in candidates:
        if col in columns:
            return col
    return None


def _load_processed() -> set:
    done = set()
    for csv_path in (config.FOUND_CSV, config.NOT_FOUND_CSV):
        if csv_path.exists():
            try:
                df = pd.read_csv(csv_path, dtype=str)
                if "full_material" in df.columns:
                    done.update(df["full_material"].str.strip().dropna().tolist())
            except Exception:
                pass
    return done


# ── Per-row worker ────────────────────────────────────────────────────────────

def _process_row(
    dk_client: DigiKeyClient | None,
    ms_client: MouserClient | None,
    part_raw: str,
    stock_qty,
    seq: int,
    total: int,
    stop_event: threading.Event,
) -> tuple[str, dict]:
    """Returns ("found"|"not_found", result_dict)."""
    if stop_event.is_set():
        return None, None

    info = parse_part(part_raw)
    base = {
        "full_material": info["full_material"],
        "mpn": info["mpn"],
        "brand": info["brand"],
        "stock_qty": stock_qty,
    }

    if info["mpn"] is None:
        print(f"[{_ts()}][{seq}/{total}] No MPN: {info['full_material']}")
        return "not_found", {**base, "reason": "no_searchable_mpn"}

    mpn = info["mpn"]
    print(f"[{_ts()}][{seq}/{total}] Searching: {mpn}")

    # Try DigiKey first.
    if dk_client:
        try:
            product = dk_client.get_product_details(mpn)
            if product:
                extracted = _extract_digikey(product)
                return "found", {**base, "source": "digikey", **extracted}
        except DailyQuotaExceeded:
            stop_event.set()
            raise
        except Exception as exc:
            print(f"[{_ts()}][DigiKey] Error on '{mpn}': {exc}")

    # Try Mouser.
    if ms_client:
        try:
            product = ms_client.get_product(mpn)
            if product:
                extracted = _extract_mouser(product)
                return "found", {**base, "source": "mouser", **extracted}
        except Exception as exc:
            print(f"[{_ts()}][Mouser] Error on '{mpn}': {exc}")

    return "not_found", {**base, "reason": "not_found_on_apis"}


def main(input_csv: str, part_column: str | None = None, limit: int | None = None):
    # Credential checks.
    if not config.DIGIKEY_CLIENT_ID and not config.MOUSER_API_KEY:
        logger.error("No API credentials found. Set DIGIKEY_CLIENT_ID / MOUSER_API_KEY in partfinder/.env")
        sys.exit(1)

    df = pd.read_csv(input_csv, dtype=str)
    if limit:
        df = df.head(limit)

    # Auto-detect part column.
    if part_column is None:
        part_column = _detect_column(df.columns.tolist(), PART_COLUMN_CANDIDATES)
    if part_column is None or part_column not in df.columns:
        logger.error(f"Could not find part column. Detected columns: {df.columns.tolist()}")
        logger.error(f"Use --part-column to specify one of: {PART_COLUMN_CANDIDATES}")
        sys.exit(1)

    qty_column = _detect_column(df.columns.tolist(), QTY_COLUMN_CANDIDATES)
    logger.info(f"Part column: '{part_column}', Qty column: '{qty_column or 'none'}'")

    processed = _load_processed()
    pending = [
        (idx + 1, row)
        for idx, (_, row) in enumerate(df.iterrows())
        if parse_part(str(row[part_column]))["full_material"] not in processed
    ]
    logger.info(f"{len(df)} rows; {len(processed)} already done; {len(pending)} to process.")

    if not pending:
        logger.info("Nothing to do.")
        return

    # Build clients only if credentials exist.
    dk_client = None
    if config.DIGIKEY_CLIENT_ID and config.DIGIKEY_CLIENT_SECRET and config.DIGIKEY_ACCOUNT_ID:
        dk_rl = RateLimiter(config.DIGIKEY_REQUESTS_PER_SECOND)
        dk_client = DigiKeyClient(
            config.DIGIKEY_CLIENT_ID,
            config.DIGIKEY_CLIENT_SECRET,
            config.DIGIKEY_ACCOUNT_ID,
            dk_rl,
        )

    ms_client = None
    if config.MOUSER_API_KEY:
        ms_rl = RateLimiter(config.MOUSER_REQUESTS_PER_SECOND)
        ms_client = MouserClient(config.MOUSER_API_KEY, ms_rl)

    found_rows: list[dict] = []
    not_found_rows: list[dict] = []
    results_lock = threading.Lock()
    stop_event = threading.Event()
    completed = 0

    if config.FOUND_CSV.exists():
        try:
            found_rows = pd.read_csv(config.FOUND_CSV, dtype=str).to_dict("records")
        except Exception:
            pass
    if config.NOT_FOUND_CSV.exists():
        try:
            not_found_rows = pd.read_csv(config.NOT_FOUND_CSV, dtype=str).to_dict("records")
        except Exception:
            pass

    def save_checkpoint():
        if found_rows:
            pd.DataFrame(found_rows).to_csv(config.FOUND_CSV, index=False)
        if not_found_rows:
            pd.DataFrame(not_found_rows).to_csv(config.NOT_FOUND_CSV, index=False)

    total = len(df)
    MAX_WORKERS = 2

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
        futures = {
            executor.submit(
                _process_row,
                dk_client,
                ms_client,
                str(row[part_column]),
                row.get(qty_column) if qty_column else None,
                seq,
                total,
                stop_event,
            ): seq
            for seq, row in pending
        }

        quota_hit = None
        interrupted = False

        try:
            for future in as_completed(futures):
                seq = futures[future]
                try:
                    kind, result = future.result()
                except DailyQuotaExceeded as exc:
                    quota_hit = exc
                    stop_event.set()
                    print(f"\n[{_ts()}] ██ DIGIKEY DAILY QUOTA EXHAUSTED ██")
                    print(f"[{_ts()}] {exc}")
                    print(f"[{_ts()}] Progress saved. Re-run after quota resets.")
                    break
                except Exception as exc:
                    print(f"[{_ts()}][{seq}] Unhandled: {exc}")
                    continue

                if kind is None:
                    continue

                with results_lock:
                    if kind == "found":
                        found_rows.append(result)
                    else:
                        not_found_rows.append(result)
                    completed += 1
                    if completed % config.SAVE_EVERY == 0:
                        save_checkpoint()
                        print(f"[{_ts()}] Checkpoint: {completed}/{len(pending)}")
        except KeyboardInterrupt:
            interrupted = True
            stop_event.set()
            print(f"\n[{_ts()}] ██ INTERRUPTED (Ctrl+C) — stopping after in-flight work ██")
            for f in futures:
                f.cancel()
            with results_lock:
                save_checkpoint()
            print(f"[{_ts()}] Progress saved ({completed} rows). Re-run to resume.")

    save_checkpoint()

    if interrupted:
        print(f"\n[step1] Interrupted. {completed} rows processed before stop.")
        raise KeyboardInterrupt
    if not quota_hit:
        print(f"\n[step1] Done. {completed} rows processed.")
    print(f"  found.csv     : {len(found_rows)} rows")
    print(f"  not_found.csv : {len(not_found_rows)} rows")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Step 1: query DigiKey and Mouser for each part.")
    parser.add_argument("--input", required=True, help="Path to stock CSV file.")
    parser.add_argument("--part-column", default=None, help="Name of the part-number column.")
    parser.add_argument("--limit", type=int, default=None, help="Process at most N rows.")
    args = parser.parse_args()
    try:
        main(input_csv=args.input, part_column=args.part_column, limit=args.limit)
    except KeyboardInterrupt:
        sys.exit(130)
