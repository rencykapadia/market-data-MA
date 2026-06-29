import requests
import pandas as pd
import time
import logging
import json
import os
from datetime import datetime
import pytz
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
company = "Curaleaf"
location = "Tucson"
dispensary_location = ""

us_tz = pytz.timezone("America/Phoenix")
today = datetime.now(us_tz).strftime("%Y-%m-%d")

# =========================
# OUTPUT PATHS
# =========================
output_folder = "app/output/pending"
csv_folder = os.path.join(output_folder, "csv")
json_folder = os.path.join(output_folder, "json")

os.makedirs(csv_folder, exist_ok=True)
os.makedirs(json_folder, exist_ok=True)

output_file = os.path.join(csv_folder, f"{today}_{company}.csv")
json_file_path = os.path.join(json_folder, f"{today}_{company}.json")

# =========================
# API CONFIG
# =========================
BASE_URL = "https://web-ui-curaleaf.sweedpos.com/_api/proxy/Products"

headers = {
    "Content-Type": "application/json",
    "Origin": "https://curaleaf.com",
    "Referer": "https://curaleaf.com/",
    "User-Agent": "Mozilla/5.0",
    "storeid": "86"
}

products = []
all_json = []

logger.info("Curaleaf Script started")

# =========================
# HELPER: Fetch missing THC/CBD
# =========================
def get_variant_details(variant_id):
    try:
        payload = {
            "variantId": str(variant_id),
            "saleType": "Recreational",
            "platformOs": "web",
            "stockType": "Default"
        }

        response = requests.post(
            f"{BASE_URL}/GetProductByVariantId",
            headers=headers,
            json=payload,
            timeout=15
        )

        if response.status_code != 200:
            raise Exception(f"Variant API failed: {response.status_code}")

        try:
            data = response.json()
        except Exception:
            logger.error(f"Invalid variant JSON: {response.text[:300]}")
            return None, None

        # (Optional debug trace)
        # all_json.append(data)

        for v in data.get("variants", []):
            if v.get("id") == variant_id:
                lab = v.get("labTests") or {}

                thc = None
                cbd = None

                if lab.get("thc") and lab["thc"].get("value"):
                    thc = f"{lab['thc']['value'][0]} {lab['thc'].get('unitAbbr', '%')}"

                if lab.get("cbd") and lab["cbd"].get("value"):
                    val = lab["cbd"]["value"][0]
                    if val != 0:
                        cbd = f"{val} {lab['cbd'].get('unitAbbr', '%')}"

                return thc, cbd

    except Exception as e:
        logger.error(f"Variant detail error (ID {variant_id}): {e}")

    return None, None


# =========================
# MAIN SCRAPER
# =========================
try:
    page = 1

    while True:
        logger.info(f"Scraping page {page}")

        payload = {
            "page": page,
            "pageSize": 24,
            "filters": {},
            "saleType": "Recreational"
        }

        response = requests.post(
            f"{BASE_URL}/GetProductList",
            headers=headers,
            json=payload,
            timeout=20
        )

        if response.status_code != 200:
            raise Exception(f"API blocked/error: {response.status_code}")

        # ✅ SAFE JSON PARSE
        try:
            data = response.json()
        except Exception:
            logger.critical(f"Invalid JSON response: {response.text[:500]}")
            raise

        # ✅ STRUCTURE VALIDATION
        if "list" not in data:
            raise Exception("Invalid API structure: 'list' missing")

        all_json.append(data)
        items = data["list"]

        if not items:
            logger.info("No more data → stopping pagination")
            break

        for item in items:
            strain = item.get("strain") or {}
            strain_type = (strain.get("prevalence") or {}).get("name")

            for variant in item.get("variants", []):
                lab = variant.get("labTests") or {}

                # THC
                thc = None
                if lab.get("thc") and lab["thc"].get("value"):
                    thc = f"{lab['thc']['value'][0]} {lab['thc'].get('unitAbbr', '%')}"

                # CBD
                cbd = None
                if lab.get("cbd") and lab["cbd"].get("value"):
                    val = lab["cbd"]["value"][0]
                    if val != 0:
                        cbd = f"{val} {lab['cbd'].get('unitAbbr', '%')}"

                # ✅ FALLBACK ONLY IF BOTH MISSING (performance fix)
                if not thc and not cbd:
                    thc_detail, cbd_detail = get_variant_details(variant.get("id"))
                    thc = thc or thc_detail
                    cbd = cbd or cbd_detail
                    time.sleep(0.2)

                # DEALS
                promos = variant.get("promos", [])
                deal_columns = {
                    f"deal_{i+1}": p.get("shortName")
                    for i, p in enumerate(promos)
                    if p.get("shortName")
                }

                product = {
                    "date": today,
                    "location": location,
                    "company": company,
                    "dispensary_location": dispensary_location,
                    "name": item.get("name"),
                    "category": item.get("category", {}).get("name"),
                    "subcategory": item.get("subcategory", {}).get("name"),
                    "brand": item.get("brand", {}).get("name"),
                    "strain_type": strain_type,
                    "THC": thc,
                    "CBD": cbd,
                    "weight": variant.get("name"),
                    "original_price": variant.get("price"),
                }

                product.update(deal_columns)
                products.append(product)

        page += 1

except Exception as e:
    logger.critical(f"❌ Scraper failed: {e}", exc_info=True)
    sys.exit(1)


# =========================
# VALIDATION
# =========================
if not all_json:
    logger.critical("❌ No JSON collected")
    sys.exit(1)

if not products:
    logger.critical("❌ No products scraped")
    sys.exit(1)


# =========================
# SAVE JSON
# =========================
try:
    with open(json_file_path, "w", encoding="utf-8") as f:
        json.dump(all_json, f, indent=2)

    if os.path.getsize(json_file_path) == 0:
        raise Exception("JSON file is empty")

except Exception as e:
    logger.critical(f"❌ JSON save failed: {e}", exc_info=True)
    sys.exit(1)


# =========================
# SAVE CSV
# =========================
try:
    df = pd.DataFrame(products).drop_duplicates(subset=["name", "weight", "original_price"])

    if df.empty:
        raise Exception("CSV is empty")

    df.to_csv(output_file, index=False, na_rep="")

except Exception as e:
    logger.critical(f"❌ CSV save failed: {e}", exc_info=True)
    sys.exit(1)


logger.info("✅ Curaleaf completed successfully")
sys.exit(0)