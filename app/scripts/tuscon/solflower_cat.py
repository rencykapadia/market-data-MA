import requests
import pandas as pd
import json
import os
import sys
from datetime import datetime
import pytz
import logging

# =========================
# LOGGER
# =========================
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s"
)
logger = logging.getLogger(__name__)

# =========================
# CONFIG
# =========================
company = "Solflower"
location = "Tucson"

us_tz = pytz.timezone("America/Phoenix")
today = datetime.now(us_tz).strftime("%Y-%m-%d")

output_folder = "app/output/pending"
csv_folder = os.path.join(output_folder, "csv")
json_folder = os.path.join(output_folder, "json")

os.makedirs(csv_folder, exist_ok=True)
os.makedirs(json_folder, exist_ok=True)

output_file   = os.path.join(csv_folder, f"{today}_{company}.csv")
json_file_path = os.path.join(json_folder, f"{today}_{company}.json")

url = "https://www.livewithsol.com/wp-json/joint-ecommerce/v1/products/ecommerce-production/_search"

headers = {
    "Content-Type": "application/json",
    "Origin": "https://www.livewithsol.com",
    "Referer": "https://www.livewithsol.com/menu/",
    "User-Agent": "Mozilla/5.0"
}

business_map = {
    "5804": "Casas Adobes",
    "5802": "Foothills Tucson",
    "5803": "North Tucson",
    "5801": "South Tucson"
}

size = 50

products = []
all_json = []

# =========================
# FETCH DATA
# =========================
def fetch_store_products(store_id, dispensary_location):
    offset = 0
    has_data = False

    while True:
        payload = {
            "size": size,
            "from": offset,
            "query": {
                "bool": {
                    "filter": [{"term": {"businessId": store_id}}]
                }
            }
        }

        try:
            response = requests.post(url, headers=headers, json=payload, timeout=15)

            if response.status_code != 200:
                raise Exception(f"Bad status code: {response.status_code}")

            data = response.json()
            all_json.append(data)

        except Exception as e:
            logger.critical(f"❌ API FAILED for store {store_id}: {e}", exc_info=True)
            sys.exit(1)  # 🔴 HARD FAIL

        hits = data.get("hits", {}).get("hits", [])

        if not hits:
            if not has_data:
                logger.critical(f"❌ No data found for store {store_id}")
                sys.exit(1)  # 🔴 HARD FAIL
            else:
                logger.info(f"Completed store {store_id}")
            break

        has_data = True

        for item in hits:
            process_item(item, dispensary_location)

        offset += size


# =========================
# PROCESS ITEM
# =========================
def process_item(item, dispensary_location):
    try:
        source = item["_source"]
        variants = source.get("variants") or []

        specials = source.get("applicableSpecials", [])
        deals = [d.get("specialName") for d in specials if d.get("specialName")]

        deal_columns = {f"deal_{i+1}": d for i, d in enumerate(deals)}

        for variant in variants:
            process_variant(source, variant, dispensary_location, deal_columns)

    except Exception as e:
        logger.critical(f"❌ Item processing failed: {e}", exc_info=True)
        sys.exit(1)


# =========================
# PROCESS VARIANT
# =========================
def process_variant(source, variant, dispensary_location, deal_columns):
    try:
        product = {
            "date": today,
            "location": location,
            "company": company,
            "dispensary_location": dispensary_location,
            "name": source.get("name"),
            "category": source.get("category"),
            "subcategory": source.get("subCategory"),
            "brand": source.get("brandName"),
            "strain_type": source.get("strainType"),
            "THC": source.get("potencyThcDisplayValue"),
            "CBD": source.get("potencyCbdDisplayValue"),
            "weight": variant.get("option"),
            "original_price": variant.get("price"),
        }

        product.update(deal_columns)
        products.append(product)

    except Exception as e:
        logger.critical(f"❌ Variant processing failed: {e}", exc_info=True)
        sys.exit(1)


# =========================
# SAVE OUTPUTS
# =========================
def save_outputs():

    # 🔴 JSON must exist + not empty
    if not all_json:
        logger.critical("❌ No JSON data collected")
        sys.exit(1)

    try:
        with open(json_file_path, "w", encoding="utf-8") as f:
            json.dump(all_json, f, indent=2)
        logger.info(f"JSON saved: {json_file_path}")

    except Exception as e:
        logger.critical(f"❌ JSON save failed: {e}", exc_info=True)
        sys.exit(1)

    # 🔴 CSV must exist + not empty
    try:
        df = pd.DataFrame(products).drop_duplicates(subset=["name", "weight"])

        if df.empty:
            raise Exception("CSV is empty")

        df.to_csv(output_file, index=False, na_rep="")

        logger.info(f"CSV saved: {output_file} | Rows: {len(df)}")

    except Exception as e:
        logger.critical(f"❌ CSV save failed: {e}", exc_info=True)
        sys.exit(1)


# =========================
# MAIN EXECUTION
# =========================
try:
    logger.info("🚀 Solflower script started")

    for store_id, dispensary_location in business_map.items():
        logger.info(f"Processing store: {dispensary_location}")
        fetch_store_products(store_id, dispensary_location)

    save_outputs()

    logger.info("✅ Solflower completed successfully")
    sys.exit(0)

except Exception as e:
    logger.critical(f"❌ Fatal script failure: {e}", exc_info=True)
    sys.exit(1)