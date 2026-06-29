import pandas as pd
import json
import os
import re
import time
from datetime import datetime
import pytz
import requests
import logging
import sys

# =========================
# LOGGER
# =========================
logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
logger = logging.getLogger(__name__)

# =========================
# CONFIG
# =========================
company = "Naature"
state = "Connecticut"

us_tz = pytz.timezone("America/Phoenix")
today = datetime.now(us_tz).strftime("%Y-%m-%d")

output_folder = "app/output/pending"
csv_folder = os.path.join(output_folder, "csv")
json_folder = os.path.join(output_folder, "json")
os.makedirs(csv_folder, exist_ok=True)
os.makedirs(json_folder, exist_ok=True)
output_file = os.path.join(csv_folder, f"{today}_{company}.csv")
json_file_path = os.path.join(json_folder, f"{today}_{company}.json")

# Dutchie-powered enterprise menu hosted on the dispensary's own domain.
# (Naature is part of the "Awwsom" enterprise.)
API_URL = "https://thenaature.com/api-3/graphql"
OPERATION_NAME = "FilteredProducts"
# Persisted-query hash that the live storefront uses for FilteredProducts.
# If the storefront rotates this, refetch from a network log on
# https://thenaature.com/stores/naature.
PERSISTED_HASH = "0fae0c65b4f7910948ee6bb3ff5dc31e5a437839609b037f7d88a5215c82768d"

PRICING_TYPE = "rec"           # Recreational
PAGE_SIZE = 50
REQUEST_DELAY_S = 0.5
RETRY_ON_FAIL = 1
HTTP_TIMEOUT = 30
MAX_PAGES = 100                # safety cap

# Naature has a single Connecticut store (Hamden). Kept as a list to
# preserve parity with the multi-store scrapers in the same project.
stores = [
    {
        "id": "67194fc04e40d147550900c0",   # Dutchie dispensary _id
        "dispensary_location": "Hamden",
    },
]


def build_headers():
    # Dutchie's Apollo server requires one of these CSRF-defeating headers
    # for read requests, otherwise it returns a CSRF error.
    return {
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/148.0.0.0 Safari/537.36",
        "Accept": "application/json",
        "Origin": "https://thenaature.com",
        "Referer": "https://thenaature.com/stores/naature",
        "apollo-require-preflight": "true",
        "x-apollo-operation-name": OPERATION_NAME,
    }


# =========================
# GLOBAL STORAGE
# =========================
products = []
seen_keys = set()
all_json = []


# =========================
# HELPERS
# =========================
_STRAIN_MAP = {
    "hybrid": "Hybrid",
    "sativa": "Sativa",
    "indica": "Indica",
    "sativa-hybrid": "Sativa-Hybrid",
    "indica-hybrid": "Indica-Hybrid",
    "cbd": "High CBD",
    "high cbd": "High CBD",
    "high_cbd": "High CBD",
}


def resolve_strain_type(product):
    """
    Dutchie exposes the strain type at product.strainType. Observed values
    include 'Sativa', 'Indica', 'Hybrid', 'Sativa-Hybrid'. Normalize through
    the same mapping the ZenLeaf scraper uses so the output CSV is
    consistent across companies.
    """
    raw = product.get("strainType")
    if not raw or not isinstance(raw, str):
        return ""
    key = raw.strip().lower()
    if not key or key in {"not_applicable", "n/a", "none", "no strain"}:
        return ""
    if key in _STRAIN_MAP:
        return _STRAIN_MAP[key]
    for token in ("indica-hybrid", "sativa-hybrid", "indica", "sativa", "hybrid", "high cbd", "cbd"):
        if token in key:
            return _STRAIN_MAP[token]
    return raw.strip()


_UNIT_ABBR = {
    "PERCENTAGE": "%",
    "PERCENT": "%",
    "%": "%",
    "MILLIGRAMS": "mg",
    "MILLIGRAM": "mg",
    "MG": "mg",
    "GRAMS": "g",
    "GRAM": "g",
    "G": "g",
}


def _format_potency(content_obj):
    """
    Dutchie potency shape:
        {"unit": "PERCENTAGE" | "MILLIGRAMS", "range": [value] | [low, high] | null}
    Returns 'value unit', or 'low - high unit', or '' when no data.
    """
    if not isinstance(content_obj, dict):
        return ""
    rng = content_obj.get("range")
    unit_raw = (content_obj.get("unit") or "").strip().upper()
    unit = _UNIT_ABBR.get(unit_raw, unit_raw.lower() if unit_raw else "")
    if not rng or not isinstance(rng, list):
        return ""

    def _num(x):
        try:
            return f"{float(x):g}"
        except (TypeError, ValueError):
            return str(x)

    nums = [r for r in rng if r not in (None, "")]
    if not nums:
        return ""
    if len(nums) == 1:
        val_str = _num(nums[0])
    else:
        val_str = f"{_num(nums[0])} - {_num(nums[-1])}"
    return f"{val_str} {unit}".strip()


def resolve_thc(product):
    # Dutchie newer schema: THCContent. Legacy: THC (a number).
    out = _format_potency(product.get("THCContent"))
    if out:
        return out
    legacy = product.get("THC")
    if legacy in (None, "", 0):
        return ""
    try:
        return f"{float(legacy):g} %"
    except (TypeError, ValueError):
        return str(legacy)


def resolve_cbd(product):
    out = _format_potency(product.get("CBDContent"))
    if out:
        return out
    legacy = product.get("CBD")
    if legacy in (None, "", 0):
        return ""
    try:
        return f"{float(legacy):g} %"
    except (TypeError, ValueError):
        return str(legacy)


def resolve_category(product):
    cat = product.get("type")
    return (cat or "").strip().lower()


def resolve_subcategory(product):
    raw = product.get("subcategory") or ""
    raw = raw.strip()
    return raw.upper().replace(" ", "-") if raw else "DEFAULT"


def resolve_brand(product):
    return (product.get("brandName") or "").strip()


def _deal_label(d):
    """Pick the best display string for a sale/bogo special."""
    if not isinstance(d, dict):
        return ""
    for k in ("specialName", "menuDisplayName", "name", "title"):
        v = d.get(k)
        if v and isinstance(v, str) and v.strip():
            return v.strip()
    return ""


def extract_deals(product, option):
    """
    Per-option deal labels. saleSpecials carry an `eligibleProductOptions`
    list -- only emit a named sale when it covers the option we're on (an
    empty/missing list means "all options"). BOGOs are treated as
    product-level (they can have multi-product conditions, so option-level
    filtering would be misleading).
    """
    deals = []
    seen = set()
    sd = product.get("specialData") or {}

    for d in sd.get("saleSpecials") or []:
        eligible = d.get("eligibleProductOptions") or []
        if eligible and option not in eligible:
            continue
        label = _deal_label(d)
        if label and label not in seen:
            seen.add(label)
            deals.append(label)

    for d in sd.get("bogoSpecials") or []:
        label = _deal_label(d)
        if label and label not in seen:
            seen.add(label)
            deals.append(label)

    return deals


def compute_savings_label(rec_prices, sale_prices, idx):
    """
    Build the menu-style '$X.XX off (N%)' label from per-option price
    arrays. Returns '' when there is no usable discount for this option.
    Dutchie's `recSpecialPrices` is index-aligned with `Options` /
    `recPrices`, and is often shorter than recPrices when only some
    options are on sale.
    """
    if idx >= len(rec_prices) or idx >= len(sale_prices):
        return ""
    try:
        orig = float(rec_prices[idx])
        spec = float(sale_prices[idx])
    except (TypeError, ValueError):
        return ""
    if orig <= 0 or spec <= 0 or spec >= orig:
        return ""
    savings = orig - spec
    pct = round(savings / orig * 100)
    return f"${savings:.2f} off ({pct}%)"


# =========================
# DUTCHIE FETCHER
# =========================
def dutchie_query(store_id, page):
    """
    Use the persisted-query GET endpoint that the storefront uses.
    Falls back gracefully if Dutchie rotates the hash (caller logs).
    """
    variables = {
        "includeEnterpriseSpecials": False,
        "productsFilter": {
            "dispensaryId": store_id,
            "pricingType": PRICING_TYPE,
            "strainTypes": [],
            "subcategories": [],
            "Status": "Active",
            "types": [],
            "useCache": False,
            "isDefaultSort": True,
            "sortBy": "popular",
            "sortDirection": 1,
            "bypassOnlineThresholds": False,
            "isKioskMenu": False,
            "removeProductsBelowOptionThresholds": True,
            "platformType": "ONLINE_MENU",
            "preOrderType": None,
        },
        "page": page,
        "perPage": PAGE_SIZE,
    }
    extensions = {
        "persistedQuery": {"version": 1, "sha256Hash": PERSISTED_HASH}
    }
    params = {
        "operationName": OPERATION_NAME,
        "variables": json.dumps(variables, separators=(",", ":")),
        "extensions": json.dumps(extensions, separators=(",", ":")),
    }
    headers = build_headers()

    last_err = None
    for attempt in range(RETRY_ON_FAIL + 1):
        try:
            r = requests.get(API_URL, params=params, headers=headers, timeout=HTTP_TIMEOUT)
            r.raise_for_status()
            data = r.json()
            if "errors" in data and data["errors"]:
                # surface GraphQL-level errors (e.g. PersistedQueryNotFound)
                raise RuntimeError(f"GraphQL errors: {data['errors']}")
            return data
        except Exception as e:
            last_err = e
            if attempt < RETRY_ON_FAIL:
                time.sleep(1.0)
    raise RuntimeError(f"Dutchie query failed after retries: {last_err}")


def handle_response(data, store):
    try:
        all_json.append({"store_id": store["id"], "page": data.get("__page"), "data": data})
        fp = (data.get("data") or {}).get("filteredProducts") or {}
        items = fp.get("products") or []
    except Exception as e:
        logger.critical(f"❌ Response parse failed: {e}", exc_info=True)
        sys.exit(1)

    for product in items:
        options = product.get("Options") or []
        rec_prices = product.get("recPrices") or product.get("Prices") or []
        sale_prices = product.get("recSpecialPrices") or []
        if not options:
            logger.warning(f"⚠️ No options for: {product.get('Name')}")
            continue

        category = resolve_category(product)
        subcategory = resolve_subcategory(product)
        brand = resolve_brand(product)
        strain = resolve_strain_type(product)
        thc = resolve_thc(product)
        cbd = resolve_cbd(product)
        name = product.get("Name")

        for idx, option in enumerate(options):
            try:
                weight = (option or "").strip()
                price = rec_prices[idx] if idx < len(rec_prices) else None

                # Per-option deals: named specials filtered by eligibility,
                # plus a price-savings label ('$X.XX off (N%)') derived
                # from rec_prices[idx] vs sale_prices[idx]. This is the
                # red badge users see on the menu cards.
                deals = extract_deals(product, weight)
                savings = compute_savings_label(rec_prices, sale_prices, idx)
                if savings:
                    deals.append(savings)
                deal_columns = {f"deal_{i+1}": d for i, d in enumerate(deals)}

                dedupe_key = (
                    store["id"],
                    product.get("id") or product.get("_id") or name,
                    weight,
                )
                if dedupe_key in seen_keys:
                    continue
                seen_keys.add(dedupe_key)

                row = {
                    "date": today,
                    "location": state,
                    "company": company,
                    "dispensary_location": store["dispensary_location"],
                    "name": name,
                    "category": category,
                    "subcategory": subcategory,
                    "brand": brand,
                    "strain_type": strain,
                    "THC": thc,
                    "CBD": cbd,
                    "weight": weight,
                    "original_price": price,
                }
                row.update(deal_columns)
                products.append(row)
            except Exception as e:
                logger.critical(f"❌ Variant processing failed: {e}", exc_info=True)
                sys.exit(1)


def paginate(store):
    """
    Page through FilteredProducts until queryInfo.totalCount is reached
    (or an empty page comes back). We deliberately do NOT short-circuit
    on a smaller-than-PAGE_SIZE page -- Dutchie occasionally returns
    short pages mid-way through a category sweep.
    """
    page_idx = 0
    collected = 0
    total = None
    while page_idx < MAX_PAGES:
        data = dutchie_query(store["id"], page_idx)
        data["__page"] = page_idx
        fp = (data.get("data") or {}).get("filteredProducts") or {}
        items = fp.get("products") or []
        qi = fp.get("queryInfo") or {}
        total = qi.get("totalCount", total or 0) or 0
        handle_response(data, store)
        collected += len(items)
        logger.info(f"  page {page_idx}: +{len(items)} (collected {collected}/{total})")

        if not items or (total and collected >= total):
            break
        page_idx += 1
        time.sleep(REQUEST_DELAY_S)

    if page_idx >= MAX_PAGES:
        logger.warning(f"  hit MAX_PAGES safety cap ({MAX_PAGES})")
    return collected


# =========================
# FETCH LOOP
# =========================
try:
    logger.info(f"Starting Naature scrape | pricing={PRICING_TYPE} | stores={len(stores)}")

    for store in stores:
        logger.info(f"--- {store['dispensary_location']} (id={store['id']}) ---")
        rows_before = len(products)
        paginate(store)
        rows_added = len(products) - rows_before
        logger.info(f"=> {store['dispensary_location']}: {rows_added} rows added")

except Exception as e:
    logger.critical(f"❌ Dutchie fetch failed: {e}", exc_info=True)
    sys.exit(1)


# =========================
# SAVE JSON
# =========================
try:
    if not all_json:
        logger.critical("❌ No API responses captured (JSON empty)")
        sys.exit(1)
    with open(json_file_path, "w", encoding="utf-8") as f:
        json.dump(all_json, f, indent=2)
    logger.info(f"JSON saved: {json_file_path}")
except Exception as e:
    logger.critical(f"❌ JSON save failed: {e}", exc_info=True)
    sys.exit(1)


# =========================
# SAVE CSV
# =========================
try:
    df = pd.DataFrame(products).drop_duplicates(subset=["location", "name", "weight"])
    if df.empty or len(df) < 10:
        logger.critical(f"❌ Invalid CSV output. Rows: {len(df)}")
        sys.exit(1)

    fixed_cols = [
        "date", "location", "company", "dispensary_location", "name",
        "category", "subcategory", "brand", "strain_type",
        "THC", "CBD", "weight", "original_price",
    ]
    deal_cols = sorted(
        [c for c in df.columns if c.startswith("deal_")],
        key=lambda x: int(x.split("_")[1]),
    )
    df = df[fixed_cols + deal_cols]

    df.to_csv(output_file, index=False, na_rep="")
    per_store = df.groupby("dispensary_location").size().to_dict()
    cat_counts = df.groupby("category").size().to_dict()
    logger.info(f"CSV saved: {output_file} | Rows: {len(df)} | Deal columns: {len(deal_cols)}")
    logger.info(f"Rows per dispensary: {per_store}")
    logger.info(f"Rows per category: {cat_counts}")
except Exception as e:
    logger.critical(f"❌ CSV save failed: {e}", exc_info=True)
    sys.exit(1)

logger.info("✅ Naature scraper completed successfully")
sys.exit(0)