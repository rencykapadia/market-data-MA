import os
import re
import sys
import time
import json
import logging
import urllib.parse
from datetime import datetime
import pytz
import pandas as pd
from playwright.sync_api import sync_playwright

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
COMPANY = "Fine Fettle"
LOCATION_STATE = "Connecticut"

us_tz = pytz.timezone("America/Phoenix")
today = datetime.now(us_tz).strftime("%Y-%m-%d")

output_folder = "app/output/pending"
csv_folder = os.path.join(output_folder, "csv")
json_folder = os.path.join(output_folder, "json")

os.makedirs(csv_folder, exist_ok=True)
os.makedirs(json_folder, exist_ok=True)

output_file = os.path.join(csv_folder, f"{today}_{COMPANY}.csv")
json_file_path = os.path.join(json_folder, f"{today}_{COMPANY}.json")

BASE_URL = "https://www.finefettle.com/shop/featured?storeid={store_id}&category={category}%3A{subcategory}"

STORES = {
    "4986": "Newington",
    "4987": "Willimantic",
    # "5003": "Manchester",
    # "6383": "West Hartford",
    # "5991": "Bristol", 
    # "5779": "Old Saybrook",
    # "5799": "Norwalk",
    # "4895": "Stamford",
    # "1886": "Rowley",
    # "5889": "West Springfield",
}

CATEGORY_STRUCTURE = {
    "edible":   ["Candies", "Chocolates", "Drink mixes", "Drinks", "Sprays"],
    "extract":  ["Moonrocks"],
    "flower":   ["Flower", "Indoor", "Smalls"],
    "gear":     ["Accessories", "Cones", "Gift card", "Grinders", "Papers", "Paraphernalia", "Tips", "Vaporizers"],
    "pre-roll": ["Infused", "Infused Blunts", "Infused Packs", "Pre Roll Packs", "Pre Rolls"],
    "tincture": ["Sublinguals"],
    "topical":  ["Bath"],
    "vape":     ["Cartridges", "Disposables", "Specialty Pods"],
}

TARGET_BRANDS = [
    "(inc)edibles", "(the) Essence", "Advanced Grow Labs (AGL)", "Affinity Grow", 
    "Airo Brands", "all:hours", "Amigos - CT", "Astro Confections", "AURA Vapes", 
    "Blazy Susan", "Brix Cannabis", "Camino", "Cann", "CCELL", "Chemdog", 
    "Coast Cannabis Co™", "Comffy", "Craic", "CTPharma", "Curaleaf", 
    "Dogwalkers", "Earl Baker", "Encore Edibles", "FIND", "Fine Fettle", 
    "Fizz", "Float House", "Flower by Edie Parker", "Formula 420 Products", 
    "Good Green (GG)", "Grassroots", "JAMS", "Let's Burn", "Lighthouse - CT", 
    "Lil' Budz", "Lookah", "Lucky Break", "LuvBuds", "Miss Grass", "MUZE", 
    "New Roads", "Pulsar", "RAW", "Rodeo Cannabis", "RYTHM", "Savvy", 
    "Select", "Shaka", "SoundView", "Springtime", "The Happy Confection™", 
    "Theraplant", "Viva - CT", "Wana", "Windy Village", "WYLD CBD", "Zig-Zag"
]

# =========================
# GLOBAL STORAGE
# =========================
all_products = []


# =========================
# HELPERS
# =========================
def handle_age_gate(page):
    try:
        page.wait_for_selector('[data-testid="confirm-age"]', timeout=5000)
        logger.info("✅ Age modal detected and confirmed")
        page.locator('[data-testid="confirm-age"]').click()
        page.wait_for_selector('[data-testid="confirm-age"]', state="detached")
    except:
        pass


def extract_product(card, store_name, category, subcategory):
    try:
        # Core Name and Price
        name = card.locator('[data-testid="product-name"]').inner_text().strip()
        price_text = card.locator('[data-testid="product-price"]').inner_text().strip()
        
        # Split Price and Weight (fallback)
        price_parts = [p.strip() for p in price_text.split("/")]
        current_price = price_parts[0].replace("$", "") if len(price_parts) > 0 else "0"
        
        # Target all paragraphs within the text container
        details = card.locator('._cardText_1tkan_1 p')
        detail_count = details.count()
        
        brand, thc, cbd, strain_type, weight = "", "", "", "N/A", ""
        
        # Iterate through all found paragraphs to identify data types
        for i in range(detail_count):
            txt = details.nth(i).inner_text().strip()
            lowered_txt = txt.lower()
            
            if "thc" in lowered_txt:
                thc = txt.replace("THC", "").strip()
            elif "cbd" in lowered_txt:
                cbd = txt.replace("CBD", "").strip()
            # Weight regex (matches 3.5g, 100mg, 1g, etc.)
            elif re.search(r'\d+(?:\.\d+)?\s*(?:g|mg|oz|ct)', lowered_txt):
                weight = txt
            # Strain Type Logic
            elif any(k in lowered_txt for k in ["indica", "sativa", "hybrid"]):
                for keyword in ["indica", "sativa", "hybrid"]:
                    if keyword in lowered_txt:
                        strain_type = keyword.capitalize()
                        break
            # Brand Logic (If first line isn't one of the above)
            elif i == 0:
                brand = txt

        # --- Fallbacks & Refinement ---
        # 1. If weight wasn't found in the <p> tags, take it from the price
        if not weight and len(price_parts) > 1:
            weight = price_parts[1]

        # 2. Brand Refinement from TARGET_BRANDS list
        for target in TARGET_BRANDS:
            if target.lower() in name.lower():
                brand = target
                break

        # 3. Handle Gear
        if category.lower() == "gear":
            brand = "" 
            strain_type = ""

        # Deals/Badges logic mapped cleanly to "deal_1" matching your output architecture
        deal_columns = {}
        badge_area = card.locator('._badges_1yimp_83, ._badges_zqvuq_83')
        if badge_area.count() > 0:
            deal_text = badge_area.first.inner_text().strip()
            if deal_text:
                deal_columns["deal_1"] = deal_text

        product_record = {
            "date": today,
            "location": LOCATION_STATE,
            "company": COMPANY,
            "dispensary_location": store_name,
            "name": name,
            "category": category,
            "subcategory": subcategory.upper(),
            "brand": brand,
            "strain_type": strain_type,
            "THC": thc,
            "CBD": cbd,
            "weight": weight,
            "original_price": current_price,
        }
        product_record.update(deal_columns)
        return product_record

    except Exception as e:
        logger.error(f"❌ Card mapping failed: {e}") 
        return None


def collect_products(page, store_name, category, subcategory):
    seen = set()
    collected = []
    no_change_limit = 5
    no_change_count = 0
   
    logger.info(f"🔍 Collecting {subcategory} items...")

    while no_change_count < no_change_limit:
        try:
            page.wait_for_selector('[data-testid="product-card"]', timeout=5000)
        except:
            pass
           
        cards = page.locator('[data-testid="product-card"]')
        count = cards.count()
        before_count = len(seen)

        for i in range(count):
            p = extract_product(cards.nth(i), store_name, category, subcategory)
            if p:
                key = f"{p['name']}-{p['weight']}-{p['original_price']}"
                if key not in seen:
                    seen.add(key)
                    collected.append(p)

        if len(seen) > before_count:
            no_change_count = 0
        else:
            no_change_count += 1

        page.mouse.wheel(0, 4000)
        time.sleep(2)
        page.mouse.wheel(0, -200)
        time.sleep(0.5)
   
    logger.info(f"✅ Completed {subcategory}: Found {len(collected)} items.")
    return collected


# =========================
# PLAYWRIGHT SCRAPER
# =========================
try:
    with sync_playwright() as p:
        
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/123.0.0.0 Safari/537.36",
            viewport={'width': 1920, 'height': 1080}
        )
        page = context.new_page()
       
        for s_id, s_name in STORES.items():
            logger.info(f"🚀 DISPENSARY LOCATION: {s_name}")
           
            for cat, subs in CATEGORY_STRUCTURE.items():
                for sub in subs:
                    safe_sub = urllib.parse.quote_plus(sub)
                    url = BASE_URL.format(store_id=s_id, category=cat, subcategory=safe_sub)
                    logger.info(f"Opening subcategory link: {url}")
                   
                    try:
                        page.goto(url, wait_until="domcontentloaded", timeout=60000)
                        handle_age_gate(page)
                       
                        try:
                            page.wait_for_selector('[data-testid="product-card"]', timeout=15000)
                            data = collect_products(page, s_name, cat, sub)
                            all_products.extend(data)
                        except:
                            logger.warning(f"⚠️ No products appeared for {sub}. Skipping.")
                       
                    except Exception as e:
                        logger.error(f"❌ Page Load Error on subcategory {sub}: {e}")

        browser.close()

except Exception as e:
    logger.critical(f"❌ Playwright execution crash: {e}", exc_info=True)
    sys.exit(1)


# =========================
# SAVE DATA & VALIDATE
# =========================
try:
    if all_products:
        with open(json_file_path, "w", encoding="utf-8") as jf:
            json.dump(all_products, jf, indent=4, ensure_ascii=False)
        logger.info(f"Raw data stream saved to backup JSON: {json_file_path}")

    # Process and build production CSV
    df = pd.DataFrame(all_products)
    if not df.empty:
        df = df.drop_duplicates(subset=["name", "weight"])

    # FIXED: Logs warning alerts instead of throwing sys.exit(1) crashing pipeline
    if df.empty:
        logger.warning("⚠️ No products were extracted during this run. Dataset is empty.")
    elif len(df) < 10:
        logger.warning(f"⚠️ Low item count across selected stores. Total rows captured: {len(df)}")

    df.to_csv(output_file, index=False, na_rep="")
    logger.info(f"CSV saved successfully: {output_file} | Rows: {len(df)}")

except Exception as e:
    logger.critical(f"❌ File compilation processing failure: {e}", exc_info=True)
    sys.exit(1)

# =========================
# SUCCESS
# =========================
logger.info(f"✅ {COMPANY} scraper completed successfully")
sys.exit(0)