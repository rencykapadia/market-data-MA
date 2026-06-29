import pandas as pd
import json
import os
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
# Backend: Dutchie classic embedded menu (iframe at dutchie.com/embedded-menu/<cName>).
# Verified live 2026-06-10 against the Ideal Craft Cannabis (Blackstone, MA) menu.
#   POST https://dutchie.com/graphql
#   operationName: FilteredProducts
#
# Card mirror rules (apply to every Dutchie scraper going forward):
#   - price column shows whatever number the card displays in green/bold.
#     When recSpecialPrices[i] is set -> discounted; else recPrices[i].
#   - deal_N columns are emitted ONLY when this variant is a *reward* of a
#     named special -- i.e. specialIdsPerOption[matching option].rewardIds
#     is non-empty. That's Dutchie's own signal that the card will paint a
#     colored badge. Tier discounts and menu-wide discounts also set
#     recSpecialPrices but do NOT show a named badge, so we leave deals
#     empty for those rows.
#   - weight is whatever Options[i] returns, byte-for-byte (no normalization).
company = "IdealCraft"
state = "Massachusetts"

us_tz = pytz.timezone("America/New_York")
today = datetime.now(us_tz).strftime("%Y-%m-%d")

output_folder = "app/output/pending"
csv_folder = os.path.join(output_folder, "csv")
json_folder = os.path.join(output_folder, "json")
os.makedirs(csv_folder, exist_ok=True)
os.makedirs(json_folder, exist_ok=True)
output_file = os.path.join(csv_folder, f"{today}_{company}.csv")
json_file_path = os.path.join(json_folder, f"{today}_{company}.json")

GRAPHQL_URL = "https://dutchie.com/graphql"
PRICING_TYPE = "rec"
PER_PAGE = 50
REQUEST_DELAY_S = 0.5
RETRY_ON_FAIL = 1
HTTP_TIMEOUT = 30
MAX_PAGES = 100

stores = [
    {
        "id": "65c3e21e23957300092209ee",
        "slug": "ideal-craft-cannabis-retail-pos-only",
        "dispensary_location": "Blackstone",
    },
]

# Expanded query -- specialIdsPerOption is what gates the deal column.
FILTERED_PRODUCTS_QUERY = """
query FilteredProducts($productsFilter: productsFilterInput!, $page: Int, $perPage: Int) {
  filteredProducts(filter: $productsFilter, page: $page, perPage: $perPage) {
    products {
      _id
      Name
      brandName
      strainType
      type
      subcategory
      Status
      THCContent { unit range }
      CBDContent { unit range }
      totalTerpenes { unit range }
      cannabinoidsV2 {
        value
        unit
        cannabinoid { name }
      }
      Options
      recPrices
      medicalPrices
      recSpecialPrices
      medicalSpecialPrices
      special
      specialIdsPerOption {
        option
        rewardIds
      }
      specialData {
        saleSpecials { specialName }
        bogoSpecials { specialName }
      }
    }
    queryInfo { totalCount totalPages }
  }
}
"""


def build_headers(store):
    return {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/148.0 Safari/537.36"
        ),
        "Content-Type": "application/json",
        "Accept": "*/*",
        "Origin": "https://dutchie.com",
        # MUST be a deep path -- Dutchie's GraphQL proxy 404s on the host root.
        "Referer": f"https://dutchie.com/embedded-menu/{store['slug']}",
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
    "cbd": "High CBD",
    "high cbd": "High CBD",
    "high_cbd": "High CBD",
    "1 to 1": "1:1",
    "1:1": "1:1",
    "2 to 1": "2:1",
    "1 to 2": "1:2",
}

_UNIT_MAP = {
    "PERCENTAGE": "%", "PERCENT": "%",
    "MILLIGRAMS": "mg", "MG": "mg",
}


def _format_one_lab_value(potency_obj):
    """
    Given Dutchie's {unit, range[lo, hi?]} object, return 'value unit'
    (e.g. '25.57 %', '100 mg'). Returns '' if unusable.
    """
    if not isinstance(potency_obj, dict):
        return ""
    rng = potency_obj.get("range") or []
    nums = [x for x in rng if isinstance(x, (int, float)) and x > 0]
    if not nums:
        return ""
    val = max(nums)
    unit_raw = (potency_obj.get("unit") or "").strip().upper()
    unit = _UNIT_MAP.get(unit_raw, unit_raw or "")
    try:
        val_str = f"{float(val):g}"
    except (TypeError, ValueError):
        val_str = str(val)
    return f"{val_str} {unit}".strip()


def resolve_potency(product, key):
    """
    Return 'value unit' for the requested cannabinoid.

      key='thc'   -> THCContent
      key='cbd'   -> CBDContent
      key='terps' -> totalTerpenes
      key='tac'   -> first cannabinoidsV2 entry whose cannabinoid.name contains 'TAC'
    """
    key = key.lower()
    if key == "thc":
        return _format_one_lab_value(product.get("THCContent"))
    if key == "cbd":
        return _format_one_lab_value(product.get("CBDContent"))
    if key == "terps":
        return _format_one_lab_value(product.get("totalTerpenes"))



def resolve_strain_type(product):
    """
    Dutchie ships strainType already canonical ('Indica' / 'Sativa' /
    'Hybrid' / '1 to 1' / 'CBD'). Normalize the few outliers via _STRAIN_MAP.
    """
    raw = (product.get("strainType") or "").strip()
    if not raw:
        return ""
    key = raw.lower()
    if key in _STRAIN_MAP:
        return _STRAIN_MAP[key]
    for token in ("indica", "sativa", "hybrid", "high cbd", "high_cbd", "cbd"):
        if token in key:
            return _STRAIN_MAP[token if token != "high_cbd" else "high cbd"]
    return raw


def resolve_category(product):
    return (product.get("type") or "").strip().lower()


def resolve_subcategory(product):
    raw = (product.get("subcategory") or "").strip()
    return raw.upper().replace(" ", "-") if raw else "DEFAULT"


def resolve_brand(product):
    return product.get("brandName") or ""


def resolve_weight(option):
    """Keep the Option string EXACTLY as Dutchie returned it -- no normalization."""
    return option.strip() if isinstance(option, str) else ""


def _pick_num(arr, idx):
    if isinstance(arr, list) and idx < len(arr) and arr[idx] not in (None, 0):
        try:
            return float(arr[idx])
        except (TypeError, ValueError):
            return None
    return None


def card_price_and_deals(product, idx):
    """
    Return (price, deals_list) the way the card renders things.

    price:
      - recSpecialPrices[idx] when set (discounted), else recPrices[idx].

    deals:
      - Emitted ONLY when this variant is a *reward* of a named special --
        i.e. specialIdsPerOption[matching option].rewardIds is non-empty.
        That's Dutchie's own signal that the card will paint a badge.
      - Tier discounts and menu-wide discounts also set recSpecialPrices
        but they do NOT show a named badge on the card, so we leave deals
        empty for those.
    """
    specials_key = "recSpecialPrices" if PRICING_TYPE == "rec" else "medicalSpecialPrices"
    prices_key = "recPrices" if PRICING_TYPE == "rec" else "medicalPrices"

    discounted = _pick_num(product.get(specials_key), idx)
    regular = _pick_num(product.get(prices_key), idx)
    price = discounted if discounted is not None else regular

    # Look up this variant's reward IDs from specialIdsPerOption.
    options = product.get("Options") or []
    opt_label = options[idx] if idx < len(options) else None
    reward_ids = []
    for entry in product.get("specialIdsPerOption") or []:
        if isinstance(entry, dict) and entry.get("option") == opt_label:
            reward_ids = entry.get("rewardIds") or []
            break

    if not reward_ids:
        # No named special is rewarding this option -- card shows no badge.
        return price, []

    # Gather every distinct named special attached to the product.
    deals = []
    seen = set()
    sd = product.get("specialData") or {}
    if isinstance(sd, dict):
        for key in ("bogoSpecials", "saleSpecials"):
            arr = sd.get(key) or []
            for entry in arr:
                if isinstance(entry, dict):
                    name = (entry.get("specialName") or "").strip()
                    if name and name not in seen:
                        seen.add(name)
                        deals.append(name)
    return price, deals


# =========================
# DUTCHIE FETCHER
# =========================
def dutchie_query(store, page, per_page=PER_PAGE):
    payload = {
        "operationName": "FilteredProducts",
        "variables": {
            "productsFilter": {
                "dispensaryId": store["id"],
                "pricingType": PRICING_TYPE,
                "strainTypes": [],
                "subcategories": [],
                "Status": "Active",
                "types": [],
                "useCache": False,
                "isDefaultSort": True,
                "sortBy": "price",
                "sortDirection": 1,
                "bypassOnlineThresholds": False,
                "isKioskMenu": False,
                "removeProductsBelowOptionThresholds": True,
                "platformType": "ONLINE_MENU",
                "preOrderType": None,
            },
            "page": page,
            "perPage": per_page,
        },
        "query": FILTERED_PRODUCTS_QUERY,
    }
    headers = build_headers(store)
    last_err = None
    for attempt in range(RETRY_ON_FAIL + 1):
        try:
            r = requests.post(GRAPHQL_URL, json=payload, headers=headers, timeout=HTTP_TIMEOUT)
            r.raise_for_status()
            data = r.json()
            if "errors" in data and not data.get("data"):
                raise RuntimeError(f"graphql errors: {data['errors']}")
            return data
        except Exception as e:
            last_err = e
            if attempt < RETRY_ON_FAIL:
                time.sleep(1.0)
    raise RuntimeError(f"Dutchie query failed after retries: {last_err}")


def handle_response(data, store):
    try:
        all_json.append({"store_id": store["id"], "data": data})
        fp = (data.get("data") or {}).get("filteredProducts") or {}
        items = fp.get("products") or []
    except Exception as e:
        logger.critical(f"❌ Response parse failed: {e}", exc_info=True)
        sys.exit(1)

    for product in items:
        try:
            options = product.get("Options") or [None]
            category = resolve_category(product)
            subcategory = resolve_subcategory(product)
            strain_type = resolve_strain_type(product)
            thc = resolve_potency(product, "thc")
            cbd = resolve_potency(product, "cbd")
            brand = resolve_brand(product)

            for i, opt in enumerate(options):
                weight = resolve_weight(opt)
                price, deals = card_price_and_deals(product, i)
                deal_columns = {f"deal_{n+1}": d for n, d in enumerate(deals)}

                dedupe_key = (
                    store["id"],
                    product.get("_id") or product.get("Name"),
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
                    "name": product.get("Name"),
                    "category": category,
                    "subcategory": subcategory,
                    "brand": brand,
                    "strain_type": strain_type,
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


def paginate(store, label="menu"):
    """
    Page through Dutchie's filteredProducts until totalCount is reached or
    the server returns an empty page. Stops ONLY on those two conditions --
    never on `len(items) < PER_PAGE`, which can drop categories on uneven
    boundaries.
    """
    page = 0
    collected = 0
    total = None
    while page < MAX_PAGES:
        data = dutchie_query(store, page)
        fp = (data.get("data") or {}).get("filteredProducts") or {}
        items = fp.get("products") or []
        qi = fp.get("queryInfo") or {}
        total = int(qi.get("totalCount") or 0)
        handle_response(data, store)
        collected += len(items)
        logger.info(
            f"  {label} page {page+1}: +{len(items)} (collected {collected}/{total})"
        )
        if not items or collected >= total:
            break
        page += 1
        time.sleep(REQUEST_DELAY_S)

    if page >= MAX_PAGES:
        logger.warning(f"  {label}: hit MAX_PAGES safety cap ({MAX_PAGES})")
    return collected


# =========================
# FETCH LOOP
# =========================
try:
    logger.info(f"Starting {company} scrape | pricingType={PRICING_TYPE} | stores={len(stores)}")

    for store in stores:
        logger.info(f"--- {store['dispensary_location']} (id={store['id']}) ---")
        rows_before = len(products)
        paginate(store, label="menu")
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
    df = pd.DataFrame(products).drop_duplicates(
        subset=["dispensary_location", "name", "weight"]
    )
    if df.empty or len(df) < 5:
        logger.critical(f"❌ Invalid CSV output. Rows: {len(df)}")
        sys.exit(1)

    fixed_cols = [
        "date", "location", "company", "dispensary_location", "name",
        "category", "subcategory", "brand", "strain_type",
        "THC", "CBD",
        "weight", "original_price",
    ]
    deal_cols = sorted(
        [c for c in df.columns if c.startswith("deal_")],
        key=lambda x: int(x.split("_")[1]),
    )
    df = df[fixed_cols + deal_cols]

    df.to_csv(output_file, index=False, na_rep="")
    per_store = df.groupby("dispensary_location").size().to_dict()
    cat_counts = df.groupby("category").size().to_dict()
    logger.info(
        f"CSV saved: {output_file} | Rows: {len(df)} | Deal columns: {len(deal_cols)}"
    )
    logger.info(f"Rows per dispensary: {per_store}")
    logger.info(f"Rows per category: {cat_counts}")
except Exception as e:
    logger.critical(f"❌ {company} CSV save failed: {e}", exc_info=True)
    sys.exit(1)

logger.info(f"✅ {company} scraper completed successfully")
sys.exit(0)