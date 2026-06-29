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
store_id_maps = {
    "6": "Swan",
}

company = "Trulieve"
location = "Tucson"

us_tz = pytz.timezone("America/Phoenix")
today = datetime.now(us_tz).strftime("%Y-%m-%d")

output_folder = "app/output/pending"
csv_folder = os.path.join(output_folder, "csv")
json_folder = os.path.join(output_folder, "json")

os.makedirs(csv_folder, exist_ok=True)
os.makedirs(json_folder, exist_ok=True)

output_file = os.path.join(csv_folder, f"{today}_{company}.csv")
json_file_path = os.path.join(json_folder, f"{today}_{company}.json")

categories = [
    "flower", "pre-rolls", "vapes", "concentrates",
    "edibles", "tinctures", "topicals", "accessories", "cbd"
]

headers = {
    "User-Agent": "Mozilla/5.0",
    "Accept": "application/json",
    "Origin": "https://www.trulieve.com",
    "Referer": "https://www.trulieve.com/"
}

products = []
all_json = []

# =========================
# HELPERS
# =========================
def format_potency(value, unit):
    if value is None or value == 0:
        return None
    return f"{value} {unit}" if unit else value


def extract_deals(item):
    specials = item.get("specials", [])
    return list(set([s.get("name") for s in specials if s.get("name")]))


# =========================
# MAIN SCRAPER
# =========================
try:
    logger.info("🚀 Trulieve script started")

    for store_id, dispensary_location in store_id_maps.items():
        logger.info(f"Store: {dispensary_location} ({store_id})")

        for category in categories:
            logger.info(f"Category: {category}")

            base_url = f"https://api.trulieve.com/api/v2/menu/{store_id}/{category}/DEFAULT"

            params = {
                "page": 1
            }

            # ---------- INITIAL REQUEST ----------
            try:
                response = requests.get(base_url, params=params, headers=headers, timeout=15)

                if response.status_code != 200:
                    raise Exception(f"Status code: {response.status_code}")

                data = response.json()
                all_json.append(data)

                last_page = data.get("last_page", 1)

            except Exception as e:
                logger.critical(f"❌ Initial request failed: {category} → {e}", exc_info=True)
                sys.exit(1)

            # ---------- PAGINATION ----------
            for page in range(1, last_page + 1):
                try:
                    params["page"] = page

                    response = requests.get(base_url, params=params, headers=headers, timeout=15)

                    if response.status_code != 200:
                        raise Exception(f"Status code: {response.status_code}")

                    data = response.json()
                    all_json.append(data)

                    items = data.get("data", [])

                    if items is None:
                        raise Exception("Invalid data format")

                except Exception as e:
                    logger.critical(f"❌ Page fetch failed: {category} p{page} → {e}", exc_info=True)
                    sys.exit(1)

                # ---------- PROCESS ----------
                for item in items:
                    try:
                        deals = extract_deals(item)
                        deal_columns = {f"deal_{i+1}": d for i, d in enumerate(deals)}

                        variants = item.get("variants") or [{}]

                        for variant in variants:
                            product = {
                                "date": today,
                                "location": location,
                                "company": company,
                                "dispensary_location": dispensary_location,

                                "product_id": item.get("product_id"),
                                "name": item.get("name"),
                                "category": item.get("category"),
                                "subcategory": item.get("subcategory"),
                                "brand": item.get("brand"),
                                "strain_type": item.get("strain_type"),

                                "THC": format_potency(item.get("thc_content"), item.get("thc_content_unit")),
                                "CBD": format_potency(item.get("cbd_content"), item.get("cbd_content_unit")),

                                "weight": variant.get("option"),
                                "original_price": variant.get("unit_price") or item.get("unit_price"),
                            }

                            product.update(deal_columns)
                            products.append(product)

                    except Exception as e:
                        logger.critical(f"❌ Item processing failed: {e}", exc_info=True)
                        sys.exit(1)

    # =========================
    # VALIDATION
    # =========================
    if not all_json:
        logger.critical("❌ No JSON data collected")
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
        logger.info("JSON saved ✅")

    except Exception as e:
        logger.critical(f"❌ JSON save failed: {e}", exc_info=True)
        sys.exit(1)

    # =========================
    # SAVE CSV
    # =========================
    try:
        df = pd.DataFrame(products).drop_duplicates(subset=["product_id", "weight"])

        if df.empty:
            raise Exception("CSV empty")

        df.to_csv(output_file, index=False, na_rep="")

        logger.info(f"CSV saved ✅ Rows: {len(df)}")

    except Exception as e:
        logger.critical(f"❌ CSV save failed: {e}", exc_info=True)
        sys.exit(1)

    logger.info("✅ Trulieve completed successfully")
    sys.exit(0)

except Exception as e:
    logger.critical(f"❌ Fatal script error: {e}", exc_info=True)
    sys.exit(1)