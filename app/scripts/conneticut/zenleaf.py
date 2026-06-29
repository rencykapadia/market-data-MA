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
company = "ZenLeaf"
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

API_URL = "https://web-ui-production.sweedpos.com/_api/proxy/Products/GetProductList"
SALE_TYPE = "Recreational"
PAGE_SIZE = 100
REQUEST_DELAY_S = 0.5
RETRY_ON_FAIL = 1
HTTP_TIMEOUT = 30
MAX_PAGES = 100  # hard safety cap so a bad `total` can't loop forever

stores = [
    {"id": "598", "dispensary_location": "Newington"},
    {"id": "596", "dispensary_location": "Enfield"},
    {"id": "597", "dispensary_location": "Meriden"},
    {"id": "600", "dispensary_location": "Waterbury"},
    {"id": "599", "dispensary_location": "Norwich"},
]


def build_headers(store_id):
    return {
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/148.0.0.0 Safari/537.36",
        "Content-Type": "application/json",
        "Origin": "https://zenleafdispensaries.com",
        "Referer": "https://zenleafdispensaries.com/",
        "StoreId": store_id,
        "SaleType": SALE_TYPE,
    }


# =========================
# GLOBAL STORAGE
# =========================
products = []
seen_keys = set()
all_json = []
promo_lookup = {}   # keyed by (store_id, promo_id) -> {"name": ..., "shortName": ...}


# =========================
# HELPERS
# =========================
_STRAIN_MAP = {
    "hybrid": "Hybrid",
    "sativa": "Sativa",
    "indica": "Indica",
    "cbd": "High CBD",
    "high cbd": "High CBD",
    "high_cbd": "High CBD",
    "thc": "THC",
}

_NAME_TYPE_SUFFIX_RE = re.compile(r"\((H|I|S|CBD)\)\s*\d*\s*$", re.IGNORECASE)
_SUFFIX_TO_TYPE = {"H": "Hybrid", "I": "Indica", "S": "Sativa", "CBD": "High CBD"}


def resolve_strain_type(product):
    """
    Zen Leaf / Sweed exposes the strain type at strain.prevalence.name.
    Confirmed values: 'Sativa', 'Indica', 'Hybrid'. (strain.name holds the
    strain *name* like 'Glitter Bomb', not the type.) Fall back to suffix
    parsing for any CBD products that use (CBD)-style labels.
    """
    strain = product.get("strain") or {}
    candidates = []
    if isinstance(strain, dict):
        prev = strain.get("prevalence") or {}
        if isinstance(prev, dict):
            candidates.append(prev.get("name"))
        candidates.append(strain.get("type"))

    for raw in candidates:
        if not raw or not isinstance(raw, str):
            continue
        key = raw.strip().lower()
        if not key or key in {"not_applicable", "n/a", "none", "no strain"}:
            continue
        if key in _STRAIN_MAP:
            return _STRAIN_MAP[key]
        for token in ("indica", "sativa", "hybrid", "high cbd", "high_cbd", "cbd"):
            if token in key:
                return _STRAIN_MAP[token if token != "high_cbd" else "high cbd"]

    name = product.get("name") or ""
    m = _NAME_TYPE_SUFFIX_RE.search(name)
    if m:
        return _SUFFIX_TO_TYPE[m.group(1).upper()]
    return ""


def _format_one_lab_value(data):
    """
    Given one lab-test entry, return 'value unit' (value only, e.g. '34 %',
    '100 mg'). Returns '' if unusable. Handles both dict-with-value and bare
    number shapes.
    """
    if isinstance(data, (int, float)):
        return f"{float(data):g}" if data not in (None, 0) else ""
    if not isinstance(data, dict):
        return ""
    values = data.get("value")
    if isinstance(values, list):
        val = values[0] if values else None
    else:
        val = values
    if val in (None, "", 0):
        return ""
    unit = (data.get("unitAbbr") or data.get("unit") or "").strip()
    try:
        val_str = f"{float(val):g}"
    except (TypeError, ValueError):
        val_str = str(val)
    return f"{val_str} {unit}".strip()


def resolve_potency(lab_tests, base_key):
    """
    Prefer the '-a' (acid precursor) measurement when present, else the base.
    For THC: if 'thca' has a value use it, else use 'thc'.
    For CBD: if 'cbda' has a value use it, else use 'cbd'.
    The cell contains the VALUE ONLY (with unit), no label.

    Also probes common alternate keys Sweed uses for edibles/concentrates
    (mg-based, total*) so those product types aren't left blank.
    """
    if not lab_tests or not isinstance(lab_tests, dict):
        return ""

    # Build a case-insensitive view of the labTests keys.
    lower = {str(k).lower(): v for k, v in lab_tests.items()}

    acid_key = base_key + "a"          # thc -> thca, cbd -> cbda
    total_key = "total" + base_key.capitalize()   # totalThc / totalCbd
    mg_key = base_key + "mg"           # thcmg / cbdmg
    content_key = base_key + "content" # thccontent / cbdcontent

    # Priority: acid precursor > base > total* > mg variant > content variant.
    for key in (acid_key, base_key, total_key.lower(), mg_key, content_key):
        if key in lower:
            out = _format_one_lab_value(lower[key])
            if out:
                return out
    return ""


def resolve_weight(variant, product_name):
    """
    Build a clean weight from variant.unitSize + variant.unitsInPackage.
      {"value": 3.5, "unitAbbr": "G"}, unitsInPackage=1   -> "3.5g"
      {"value": 0.4, "unitAbbr": "G"}, unitsInPackage=5   -> "0.4g x 5pk"
    Falls back to variant.name if unitSize is missing.
    """
    unit_size = variant.get("unitSize") or {}
    val = unit_size.get("value")
    unit = (unit_size.get("unitAbbr") or "").strip().lower()
    pack = variant.get("unitsInPackage")

    def _fmt_num(x):
        if x is None:
            return ""
        try:
            return f"{float(x):g}"
        except (TypeError, ValueError):
            return str(x)

    if val is not None and unit:
        base = f"{_fmt_num(val)}{unit}"
        if isinstance(pack, (int, float)) and pack and int(pack) > 1:
            return f"{base} x {int(pack)}pk"
        return base

    return (variant.get("name") or "").strip()


def resolve_category(product):
    cat = product.get("category")
    if isinstance(cat, dict):
        return (cat.get("name") or "").strip().lower()
    return str(cat or "").strip().lower()


def resolve_subcategory(product):
    subcat = product.get("subcategory")
    raw = subcat.get("name") if isinstance(subcat, dict) else str(subcat or "")
    raw = (raw or "").strip()
    return raw.upper().replace(" ", "-") if raw else "DEFAULT"


def resolve_brand(product):
    brand = product.get("brand")
    if isinstance(brand, dict):
        return brand.get("name") or ""
    return str(brand or "")


def extract_deals(variant, store_id):
    deals = []
    seen_ids = set()
    for promo in variant.get("promos") or []:
        pid = promo.get("id")
        if pid in seen_ids:
            continue
        seen_ids.add(pid)
        meta = promo_lookup.get((store_id, pid), {}) if pid else {}
        label = (
            (meta.get("name") or "").strip()
            or (promo.get("name") or "").strip()
            or (meta.get("shortName") or "").strip()
            or (promo.get("shortName") or "").strip()
        )
        if label:
            deals.append(label)
    return deals


# =========================
# SWEED FETCHER
# =========================
def sweed_query(store_id, page, source_page):
    payload = {
        "filters": {},
        "page": page,
        "pageSize": PAGE_SIZE,
        "sortingMethodId": 7,
        "searchTerm": "",
        "saleType": SALE_TYPE,
        "platformOs": "web",
        "sourcePage": source_page,   # 1 = full menu, 2 = deals view (gives promos[])
    }
    headers = build_headers(store_id)
    last_err = None
    for attempt in range(RETRY_ON_FAIL + 1):
        try:
            r = requests.post(API_URL, json=payload, headers=headers, timeout=HTTP_TIMEOUT)
            r.raise_for_status()
            return r.json()
        except Exception as e:
            last_err = e
            if attempt < RETRY_ON_FAIL:
                time.sleep(1.0)
    raise RuntimeError(f"Sweed query failed after retries: {last_err}")


def handle_response(data, store, source_page):
    try:
        all_json.append({"store_id": store["id"], "source_page": source_page, "data": data})
        items = data.get("list", []) or []

        if source_page == 2:
            for pr in data.get("promos", []) or []:
                pid = pr.get("id")
                if pid and (store["id"], pid) not in promo_lookup:
                    promo_lookup[(store["id"], pid)] = {
                        "name": pr.get("name", "") or "",
                        "shortName": pr.get("shortName", "") or "",
                    }
    except Exception as e:
        logger.critical(f"❌ Response parse failed: {e}", exc_info=True)
        sys.exit(1)

    if source_page != 1:
        return

    for product in items:
        variants = product.get("variants") or []
        if not variants:
            logger.warning(f"⚠️ No variants for: {product.get('name')}")
            continue

        for variant in variants:
            try:
                deals = extract_deals(variant, store["id"])
                deal_columns = {f"deal_{i+1}": d for i, d in enumerate(deals)}

                weight = resolve_weight(variant, product.get("name", ""))
                price = variant.get("price")
                lab_tests = variant.get("labTests") or {}

                dedupe_key = (
                    store["id"],
                    product.get("id") or product.get("name"),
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
                    "name": product.get("name"),
                    "category": resolve_category(product),
                    "subcategory": resolve_subcategory(product),
                    "brand": resolve_brand(product),
                    "strain_type": resolve_strain_type(product),
                    "THC": resolve_potency(lab_tests, "thc"),
                    "CBD": resolve_potency(lab_tests, "cbd"),
                    "weight": weight,
                    "original_price": price,
                }
                row.update(deal_columns)
                products.append(row)

            except Exception as e:
                logger.critical(f"❌ Variant processing failed: {e}", exc_info=True)
                sys.exit(1)


def paginate(store, source_page, label):
    """
    Page through a sweep until we've collected `total` items.
    Relies ONLY on `total` (not on short pages) so category-grouped or
    uneven pages can't terminate the loop early -- this was causing
    Concentrates (and other late categories) to be dropped.
    """
    page_idx = 1
    collected = 0
    while page_idx <= MAX_PAGES:
        data = sweed_query(store["id"], page_idx, source_page=source_page)
        items = data.get("list", []) or []
        total = data.get("total", 0) or 0
        handle_response(data, store, source_page=source_page)
        collected += len(items)
        logger.info(f"  {label} page {page_idx}: +{len(items)} (collected {collected}/{total})")

        # Stop ONLY when total reached or an empty page returned.
        # (Do NOT break on len(items) < PAGE_SIZE -- that dropped categories.)
        if not items or collected >= total:
            break
        page_idx += 1
        time.sleep(REQUEST_DELAY_S)

    if page_idx > MAX_PAGES:
        logger.warning(f"  {label}: hit MAX_PAGES safety cap ({MAX_PAGES})")
    return collected


# =========================
# FETCH LOOP
# =========================
try:
    logger.info(f"Starting ZenLeaf scrape | sale_type={SALE_TYPE} | stores={len(stores)}")

    for store in stores:
        logger.info(f"--- {store['dispensary_location']} (id={store['id']}) ---")

        logger.info("Fetching promo metadata (deals sweep)")
        paginate(store, source_page=2, label="deals")
        logger.info("  deals sweep complete")

        logger.info("Fetching full menu")
        rows_before = len(products)
        paginate(store, source_page=1, label="menu")
        rows_added = len(products) - rows_before
        logger.info(f"=> {store['dispensary_location']}: {rows_added} rows added")

except Exception as e:
    logger.critical(f"❌ Sweed fetch failed: {e}", exc_info=True)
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

logger.info("✅ ZenLeaf scraper completed successfully")
sys.exit(0)