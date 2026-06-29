import pandas as pd
import json
import os
import time
from datetime import datetime
import pytz
import requests
from playwright.sync_api import sync_playwright
import logging
import sys

# =========================
# LOGGER
# =========================
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)
logger = logging.getLogger(__name__)

# =========================
# CONFIG
# =========================
# PLATFORM: The Heirloom Collective runs a "DopeSites" storefront backed by a clean
# GraphQL API at https://api.dopesites.ai/v1/graphql (Dutchie-sourced data, served
# on the site's own domain — NOT Cloudflare-walled). Every API call carries an
# `authorization` Bearer token that the site's JS injects (not a secret you set —
# it's the public storefront token). AUTO-CAPTURE: a headless browser opens the
# shop once and reads that token off a live request; the rest is plain `requests`.
# Store IDs are fetched at runtime via GetStores, so nothing is hard-coded.
# Both MA recreational stores (Hadley, Bernardston) are included.
# Run: pip install playwright requests pandas pytz && playwright install chromium
company  = "Heirloom"
location = "Massachusetts"
MENU_TYPE = "RECREATIONAL"

us_tz = pytz.timezone("America/Phoenix")
today = datetime.now(us_tz).strftime("%Y-%m-%d")

output_folder = "app/output/pending"
csv_folder = os.path.join(output_folder, "csv")
json_folder = os.path.join(output_folder, "json")
os.makedirs(csv_folder, exist_ok=True)
os.makedirs(json_folder, exist_ok=True)

output_file = os.path.join(csv_folder, f"{today}_{company}.csv")
json_file_path = os.path.join(json_folder, f"{today}_{company}.json")

GQL_URL = "https://api.dopesites.ai/v1/graphql"
SHOP_URL = "https://www.theheirloomcollective.us/shop"
HEADLESS = False  # the storefront injects its API token only after a real (headful) load
PAGE_SIZE = 50
TIMEOUT = 30
RETRIES = 3
REQUEST_DELAY_S = 0.3

GET_STORES = "query GetStores { stores { id name slug menuTypes } }"

SEARCH_PRODUCTS = """
query SearchProducts($input: ProductSearchInput!) {
  searchProducts(input: $input) {
    totalCount
    products {
      id name
      brand { name }
      category { name slug level }
      categories { name slug level }
      strain { strainType name }
      potency { thc { formatted } cbd { formatted } }
      weight { name grams }
      inventory { price originalPrice menuType inStock store { id name } discounts }
    }
  }
}
"""

# =========================
# GLOBAL STORAGE
# =========================
products = []
all_json = []
seen_keys = set()

AUTH = {"authorization": None}
session = requests.Session()


# =========================
# AUTO-CAPTURE THE STOREFRONT TOKEN (headless browser, one page load)
# =========================
# Pull a Bearer/JWT-looking token out of localStorage (redux-persist `persist:root`,
# react-query cache, etc.) as a fallback if request interception misses it.
LS_TOKEN_JS = r"""
() => {
  const found = [];
  for (let i = 0; i < localStorage.length; i++) {
    const v = localStorage.getItem(localStorage.key(i)) || "";
    const m = v.match(/(Bearer\s+[A-Za-z0-9._\-]+|ey[A-Za-z0-9._\-]{20,})/g);
    if (m) found.push(...m);
  }
  if (!found.length) return null;
  // prefer an explicit "Bearer ..."; else the longest JWT-ish string
  const bearer = found.find(x => /^Bearer /.test(x));
  return bearer || found.sort((a, b) => b.length - a.length)[0];
}
"""


def capture_auth():
    captured = {}
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=HEADLESS)
        ctx = browser.new_context(
            user_agent=("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                        "(KHTML, like Gecko) Chrome/123.0.0.0 Safari/537.36"))
        page = ctx.new_page()

        def on_request(req):
            if captured:
                return
            if "api.dopesites.ai" in req.url:
                tok = req.headers.get("authorization")
                if tok:
                    captured["authorization"] = tok

        ctx.on("request", on_request)
        page.goto(SHOP_URL, wait_until="domcontentloaded", timeout=90_000)

        # let the SPA hydrate and fire its first API calls; nudge it by visiting a category
        for _ in range(20):
            if captured:
                break
            page.wait_for_timeout(1000)
        if not captured:
            try:
                page.goto(SHOP_URL + "/category/flower", wait_until="domcontentloaded", timeout=90_000)
            except Exception:
                pass
            for _ in range(20):
                if captured:
                    break
                page.wait_for_timeout(1000)

        # fallback: read the token straight out of localStorage
        if not captured.get("authorization"):
            try:
                tok = page.evaluate(LS_TOKEN_JS)
                if tok:
                    captured["authorization"] = tok if tok.lower().startswith("bearer ") else f"Bearer {tok}"
            except Exception:
                pass

        browser.close()

    if not captured.get("authorization"):
        raise RuntimeError("could not capture authorization token (open the site once in a normal browser, "
                           "or keep HEADLESS=False)")
    return captured


# =========================
# HELPERS
# =========================
def _title(s):
    return str(s).replace("_", " ").title() if s else ""


def gql(query, variables):
    payload = {"query": query, "variables": variables}
    last = None
    for attempt in range(RETRIES + 1):
        try:
            r = session.post(GQL_URL, json=payload, timeout=TIMEOUT, headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
                "authorization": AUTH["authorization"],
            })
            r.raise_for_status()
            j = r.json()
            if j.get("errors"):
                raise RuntimeError(j["errors"])
            return j["data"]
        except Exception as e:                                  # noqa: BLE001
            last = e
            if attempt < RETRIES:
                time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"GraphQL call failed: {last}")


def category_fields(p):
    """category = top-level (level 0) name; subcategory = deepest child name."""
    cats = p.get("categories") or []
    top = next((c["name"] for c in cats if c.get("level") == 0), None)
    deep = None
    if cats:
        deep = max(cats, key=lambda c: c.get("level") or 0).get("name")
    cat0 = (p.get("category") or {})
    if not top:
        top = cat0.get("name")
    sub = deep if (deep and deep != top) else ""
    return (_title(top), _title(sub))


def store_price(p, store_id):
    """Return (price, on_sale) for this store's RECREATIONAL inventory. price in cents."""
    for inv in (p.get("inventory") or []):
        if inv.get("menuType") != MENU_TYPE:
            continue
        st = inv.get("store") or {}
        if st.get("id") != store_id:
            continue
        price = inv.get("price")
        orig = inv.get("originalPrice")
        on_sale = bool(inv.get("discounts")) or (orig is not None and price is not None and orig > price)
        return (round(price / 100.0, 2) if price is not None else None, on_sale)
    return (None, False)


def handle_products(prods, store):
    for p in prods:
        name = (p.get("name") or "").strip()
        if not name:
            continue
        brand = (p.get("brand") or {}).get("name") or ""
        cat, subcat = category_fields(p)
        strain = _title((p.get("strain") or {}).get("strainType"))
        thc = ((p.get("potency") or {}).get("thc") or {}).get("formatted") or ""
        cbd = ((p.get("potency") or {}).get("cbd") or {}).get("formatted") or ""
        weight = (p.get("weight") or {}).get("name") or ""

        price, on_sale = store_price(p, store["id"])

        key = (store["dispensary_location"], name, weight)
        if key in seen_keys:
            continue
        seen_keys.add(key)

        deals = ["On Sale"] if on_sale else []
        deal_columns = {f"deal_{i+1}": d for i, d in enumerate(deals)}

        product = {
            "date": today,
            "location": location,
            "company": company,
            "dispensary_location": store["dispensary_location"],
            "name": name,
            "category": cat,
            "subcategory": subcat,
            "brand": brand,
            "strain_type": strain,
            "THC": thc,
            "CBD": cbd,
            "weight": weight,
            "original_price": price,
        }
        product.update(deal_columns)
        products.append(product)


# =========================
# FETCH LOOP
# =========================
try:
    logger.info("Capturing storefront token from theheirloomcollective.us ...")
    AUTH.update(capture_auth())
    logger.info("Token captured. Fetching store list ...")

    stores_data = gql(GET_STORES, {})
    all_stores = stores_data.get("stores") or []
    stores = [{"id": s["id"], "dispensary_location": s["name"]}
              for s in all_stores if MENU_TYPE in (s.get("menuTypes") or [])]
    if not stores:
        logger.critical("❌ No recreational stores found")
        sys.exit(1)
    logger.info("Recreational stores: %s", ", ".join(s["dispensary_location"] for s in stores))

    for store in stores:
        logger.info(f"=== {store['dispensary_location']} ===")
        before = len(products)
        page = 1
        while True:
            data = gql(SEARCH_PRODUCTS, {"input": {
                "filters": {"stores": [store["id"]], "menuType": MENU_TYPE},
                "pagination": {"page": page, "pageSize": PAGE_SIZE},
                "sort": {"direction": "ASC", "type": "POPULAR"},
                "query": "",
            }})
            sp = data.get("searchProducts") or {}
            prods = sp.get("products") or []
            total = sp.get("totalCount") or 0
            all_json.append({"store": store["dispensary_location"], "page": page,
                             "totalCount": total, "count": len(prods)})
            handle_products(prods, store)

            if not prods or page * PAGE_SIZE >= total:
                break
            page += 1
            logger.info(f"    page {page}: {min(page * PAGE_SIZE, total)}/{total}")
            time.sleep(REQUEST_DELAY_S)

        logger.info(f"  => {store['dispensary_location']}: {len(products) - before} product rows")

except Exception as e:
    logger.critical(f"❌ Scraper failed: {e}", exc_info=True)
    sys.exit(1)


# =========================
# SAVE JSON
# =========================
try:
    if not products:
        logger.critical("❌ No products collected")
        sys.exit(1)

    with open(json_file_path, "w", encoding="utf-8") as f:
        json.dump(products, f, indent=2)

    logger.info(f"JSON saved: {json_file_path}")

except Exception as e:
    logger.critical(f"❌ JSON save failed: {e}", exc_info=True)
    sys.exit(1)


# =========================
# SAVE CSV
# =========================
try:
    df = pd.DataFrame(products).drop_duplicates(subset=["dispensary_location", "name", "weight"])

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

    logger.info(f"CSV saved: {output_file} | Rows: {len(df)}")

except Exception as e:
    logger.critical(f"❌ CSV save failed: {e}", exc_info=True)
    sys.exit(1)


# =========================
# SUCCESS
# =========================
logger.info("✅ Heirloom scraper completed successfully")
sys.exit(0)