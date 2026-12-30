import json
import math
import os
import re
import time
import urllib.parse
from datetime import datetime
from typing import Dict, List, Tuple
from zoneinfo import ZoneInfo

import pandas as pd
import pymysql
from homeharvest import scrape_property

# --- DATABASE CONFIGURATION ---
DB_CONFIG = {
    "host": "fastsnowboarder.com",
    "user": "fastsnow_housing",  # Replace with your MySQL username
    "password": "password123123",
    "database": "fastsnow_housing",
    "port": 3306,
    "connect_timeout": 10,
}

# --- Configuration ---
SEEN_FILE = "seen_listings.json"
REPORT_DIR = "htmlReport"
OUTPUT_HTML = "peninsula_homes_for_sale.html"
REFRESH_SECONDS = 1800  # Auto-refresh browser every 30 minutes
REQUEST_DELAY_SECONDS = 1.5  # Pause between city requests to avoid rate limits


def load_settings_from_db() -> Dict[str, object]:
    """Read search settings, mortgage parameters, and active cities from MySQL."""
    # Fallback defaults in case the database is temporarily unreachable
    settings: Dict[str, object] = {
        "locations": [
            "San Mateo, CA",
            "Redwood City, CA",
            "Menlo Park, CA",
            "Palo Alto, CA",
            "Mountain View, CA",
        ],
        "max_price": 1500000.0,
        "min_beds": 3,
        "max_hoa": None,
        "hide_pending": False,
        "down_payment_pct": 0.20,
        "interest_rate": 0.065,
        "loan_term_years": 30,
        "property_tax_rate": 0.0125,
        "annual_home_insurance": 1800.0,
    }

    connection = None
    try:
        print(f"Connecting to '{DB_CONFIG['database']}' on '{DB_CONFIG['host']}'...")
        connection = pymysql.connect(
            **DB_CONFIG, cursorclass=pymysql.cursors.DictCursor
        )
        with connection.cursor() as cursor:
            # 1. Load search and mortgage settings from house_search
            cursor.execute("SELECT * FROM house_search WHERE id = 1;")
            row = cursor.fetchone()
            if row:
                if row.get("max_price") is not None:
                    settings["max_price"] = float(row["max_price"])
                if row.get("min_bedrooms") is not None:
                    settings["min_beds"] = int(row["min_bedrooms"])
                if row.get("max_hoa") is not None:
                    settings["max_hoa"] = float(row["max_hoa"])
                if row.get("hide_pending") is not None:
                    settings["hide_pending"] = bool(row["hide_pending"])
                if row.get("down_payment_pct") is not None:
                    settings["down_payment_pct"] = float(row["down_payment_pct"])
                if row.get("interest_rate") is not None:
                    settings["interest_rate"] = float(row["interest_rate"])
                if row.get("loan_term_years") is not None:
                    settings["loan_term_years"] = int(row["loan_term_years"])
                if row.get("property_tax_rate") is not None:
                    settings["property_tax_rate"] = float(row["property_tax_rate"])
                if row.get("annual_home_insurance") is not None:
                    settings["annual_home_insurance"] = float(
                        row["annual_home_insurance"]
                    )
            else:
                print("Warning: No row found in house_search with id = 1. Using defaults.")

            # 2. Load active cities from search_locations
            cursor.execute(
                "SELECT location_name FROM search_locations "
                "WHERE is_active = TRUE ORDER BY id ASC;"
            )
            locations = [
                str(loc["location_name"]).strip()
                for loc in cursor.fetchall()
                if loc.get("location_name")
            ]
            if locations:
                settings["locations"] = locations
            print(
                f"Loaded settings and {len(settings['locations'])} active location(s) from database."
            )
    except Exception as exc:
        print(f"Error connecting to MySQL database: {exc}")
        print("Using default fallback settings and locations...")
    finally:
        if connection:
            connection.close()

    return settings


def load_seen_listings(filepath: str) -> Dict[str, Dict[str, object]]:
    """Load previously tracked listings and prices from seen_listings.json."""
    if not os.path.exists(filepath):
        return {}
    try:
        with open(filepath, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except (json.JSONDecodeError, OSError):
        return {}


def save_seen_listings(filepath: str, seen_data: Dict[str, Dict[str, object]]) -> None:
    """Persist updated listing history to seen_listings.json."""
    with open(filepath, "w", encoding="utf-8") as f:
        json.dump(seen_data, f, indent=2)


def calculate_monthly_payment(
    price: float,
    hoa: float,
    down_pct: float,
    annual_rate: float,
    tax_rate: float,
    loan_term_years: int = 30,
    annual_insurance: float = 0.0,
) -> float:
    """Estimate monthly P&I + California property tax + insurance + HOA."""
    loan_amount = price * (1.0 - down_pct)
    monthly_rate = annual_rate / 12.0
    num_payments = loan_term_years * 12

    if monthly_rate > 0:
        principal_interest = loan_amount * (
            (monthly_rate * math.pow(1 + monthly_rate, num_payments))
            / (math.pow(1 + monthly_rate, num_payments) - 1)
        )
    else:
        principal_interest = loan_amount / num_payments

    monthly_tax = (price * tax_rate) / 12.0
    monthly_insurance = annual_insurance / 12.0
    return principal_interest + monthly_tax + monthly_insurance + hoa


def safe_str(val: object, default: str = "") -> str:
    """Safely convert pandas/numpy values (including pd.NA) to str."""
    if val is None or pd.isna(val):
        return default
    text = str(val).strip()
    return default if text.lower() in ("nan", "<na>", "none") else text


def safe_float(val: object, default: float = 0.0) -> float:
    """Safely convert pandas/numpy values (including pd.NA) to float."""
    if val is None or pd.isna(val):
        return default
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def safe_int(val: object, default: int = 0) -> int:
    """Safely convert pandas/numpy values (including pd.NA) to int."""
    if val is None or pd.isna(val):
        return default
    try:
        return int(float(val))
    except (TypeError, ValueError):
        return default


def slugify_city(location_str: str) -> str:
    """Convert 'San Mateo, CA' into a clean filename slug 'san_mateo_ca'."""
    cleaned = re.sub(r"[^a-zA-Z0-9]+", "_", location_str.strip().lower()).strip("_")
    return cleaned or "city_report"


def build_rows_from_df(
    df: pd.DataFrame,
    settings: Dict[str, object],
    seen_listings: Dict[str, Dict[str, object]],
    iso_now: str,
) -> Tuple[List[str], int, int]:
    """Filter listings, update seen_listings, and build HTML table rows."""
    max_price = float(settings["max_price"])  # type: ignore[arg-type]
    min_beds = int(settings["min_beds"])  # type: ignore[arg-type]
    max_hoa = settings.get("max_hoa")
    down_pct = float(settings["down_payment_pct"])  # type: ignore[arg-type]
    annual_rate = float(settings["interest_rate"])  # type: ignore[arg-type]
    tax_rate = float(settings["property_tax_rate"])  # type: ignore[arg-type]
    loan_term_years = int(settings["loan_term_years"])  # type: ignore[arg-type]
    annual_insurance = float(settings["annual_home_insurance"])  # type: ignore[arg-type]

    rows_html: List[str] = []
    new_count = 0
    drop_count = 0

    for _, row in df.iterrows():
        price = safe_float(row.get("list_price"))
        beds = safe_int(row.get("beds"))
        baths = safe_float(row.get("full_baths")) + 0.5 * safe_float(row.get("half_baths"))
        sqft = safe_int(row.get("sqft"))
        hoa = safe_float(row.get("hoa_fee"))

        if price <= 0 or price > max_price or beds < min_beds:
            continue
        if max_hoa is not None and hoa > float(max_hoa):
            continue

        street = safe_str(row.get("street"))
        city = safe_str(row.get("city"))
        state = safe_str(row.get("state"), "CA")
        zip_code = safe_str(row.get("zip_code"))
        full_address = ", ".join(
            filter(None, [street, city, f"{state} {zip_code}".strip()])
        )

        property_url = safe_str(row.get("property_url"), "#")
        listing_id = property_url if property_url != "#" else full_address
        if not listing_id:
            continue

        photo_url = safe_str(row.get("primary_photo"))
        maps_query = urllib.parse.quote_plus(full_address)
        maps_url = f"https://www.google.com/maps/search/?api=1&query={maps_query}"

        badge_html = ""
        if listing_id not in seen_listings:
            badge_html = '<span class="badge badge-new">NEW</span>'
            new_count += 1
            seen_listings[listing_id] = {
                "address": full_address,
                "price": price,
                "first_seen": iso_now,
                "last_seen": iso_now,
            }
        else:
            prev_price = safe_float(seen_listings[listing_id].get("price"), price)
            if price < prev_price:
                diff = prev_price - price
                badge_html = f'<span class="badge badge-drop">-${diff:,.0f} DROP</span>'
                drop_count += 1
            seen_listings[listing_id]["price"] = price
            seen_listings[listing_id]["last_seen"] = iso_now

        monthly_est = calculate_monthly_payment(
            price=price,
            hoa=hoa,
            down_pct=down_pct,
            annual_rate=annual_rate,
            tax_rate=tax_rate,
            loan_term_years=loan_term_years,
            annual_insurance=annual_insurance,
        )

        img_tag = (
            f'<img src="{photo_url}" alt="Home thumbnail" class="thumb" loading="lazy">'
            if photo_url
            else '<div class="thumb-placeholder">No Photo</div>'
        )

        rows_html.append(
            f"""
            <tr>
                <td>{img_tag}</td>
                <td>
                    <a href="{property_url}" target="_blank" class="addr-link">{full_address}</a>
                    {badge_html}<br>
                    <a href="{maps_url}" target="_blank" class="map-link">View on Google Maps &rarr;</a>
                </td>
                <td class="num"><strong>${price:,.0f}</strong></td>
                <td class="num">${monthly_est:,.0f}/mo</td>
                <td class="num">{beds} bd / {baths:g} ba</td>
                <td class="num">{sqft:,} sqft</td>
                <td class="num">${hoa:,.0f}/mo</td>
            </tr>
            """
        )

    return rows_html, new_count, drop_count


def render_html_report(
    page_title: str,
    rows_html: List[str],
    scrape_timestamp: str,
    new_count: int,
    drop_count: int,
    refresh_seconds: int,
    nav_links_html: str = "",
) -> str:
    """Render a complete standalone HTML report."""
    table_body = (
        "\n".join(rows_html)
        if rows_html
        else '<tr><td colspan="7" style="text-align:center;padding:24px;">No matching listings found.</td></tr>'
    )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta http-equiv="refresh" content="{refresh_seconds}">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>{page_title}</title>
    <style>
        body {{
            font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
            background-color: #f8fafc;
            color: #0f172a;
            margin: 0;
            padding: 24px;
        }}
        .container {{
            max-width: 1200px;
            margin: 0 auto;
        }}
        h1 {{
            margin: 0 0 12px 0;
            font-size: 1.6rem;
        }}
        .city-nav {{
            margin-bottom: 14px;
            display: flex;
            flex-wrap: wrap;
            gap: 8px;
        }}
        .city-nav a {{
            background-color: #e2e8f0;
            color: #1e293b;
            padding: 5px 10px;
            border-radius: 6px;
            text-decoration: none;
            font-size: 0.84rem;
            font-weight: 500;
        }}
        .city-nav a:hover {{
            background-color: #cbd5e1;
        }}
        .scrape-banner {{
            background-color: #eff6ff;
            border-left: 4px solid #2563eb;
            color: #1e3a8a;
            font-size: 0.92rem;
            padding: 12px 16px;
            margin-bottom: 20px;
            border-radius: 4px;
            display: flex;
            justify-content: space-between;
            flex-wrap: wrap;
            gap: 8px;
        }}
        table {{
            width: 100%;
            border-collapse: collapse;
            background: #ffffff;
            box-shadow: 0 1px 3px rgba(0, 0, 0, 0.1);
            border-radius: 8px;
            overflow: hidden;
        }}
        th, td {{
            padding: 12px 14px;
            border-bottom: 1px solid #e2e8f0;
            text-align: left;
            vertical-align: middle;
        }}
        th {{
            background-color: #1e293b;
            color: #ffffff;
            font-weight: 600;
            font-size: 0.85rem;
            text-transform: uppercase;
            letter-spacing: 0.03em;
        }}
        tr:hover {{
            background-color: #f1f5f9;
        }}
        .num {{
            text-align: right;
            white-space: nowrap;
        }}
        .thumb {{
            width: 110px;
            height: 75px;
            object-fit: cover;
            border-radius: 6px;
            display: block;
        }}
        .thumb-placeholder {{
            width: 110px;
            height: 75px;
            background: #e2e8f0;
            color: #64748b;
            font-size: 0.75rem;
            display: flex;
            align-items: center;
            justify-content: center;
            border-radius: 6px;
        }}
        .addr-link {{
            color: #0f172a;
            font-weight: 600;
            text-decoration: none;
        }}
        .addr-link:hover {{
            color: #2563eb;
            text-decoration: underline;
        }}
        .map-link {{
            display: inline-block;
            margin-top: 4px;
            font-size: 0.82rem;
            color: #2563eb;
            text-decoration: none;
        }}
        .badge {{
            display: inline-block;
            margin-left: 6px;
            padding: 2px 7px;
            font-size: 0.72rem;
            font-weight: 700;
            border-radius: 999px;
            vertical-align: middle;
        }}
        .badge-new {{
            background-color: #dcfce7;
            color: #166534;
        }}
        .badge-drop {{
            background-color: #fee2e2;
            color: #991b1b;
        }}
    </style>
</head>
<body>
    <div class="container">
        <h1>{page_title}</h1>
        {nav_links_html}
        <div class="scrape-banner">
            <div>
                <strong>Last Scraped:</strong> {scrape_timestamp} &bull;
                <strong>Listings:</strong> {len(rows_html)} ({new_count} new, {drop_count} price drops)
            </div>
            <div>Auto-refreshes every {refresh_seconds // 60} min</div>
        </div>
        <table>
            <thead>
                <tr>
                    <th>Photo</th>
                    <th>Address</th>
                    <th class="num">List Price</th>
                    <th class="num">Est. Monthly</th>
                    <th class="num">Beds / Baths</th>
                    <th class="num">Sq Ft</th>
                    <th class="num">HOA</th>
                </tr>
            </thead>
            <tbody>
                {table_body}
            </tbody>
        </table>
    </div>
</body>
</html>
"""


def main() -> None:
    os.makedirs(REPORT_DIR, exist_ok=True)

    settings = load_settings_from_db()
    seen_listings = load_seen_listings(SEEN_FILE)

    now_pt = datetime.now(ZoneInfo("America/Los_Angeles"))
    scrape_timestamp = now_pt.strftime("%B %d, %Y at %I:%M %p %Z")
    iso_now = now_pt.isoformat()

    locations: List[str] = settings["locations"]  # type: ignore[assignment]
    max_price = int(float(settings["max_price"]))  # type: ignore[arg-type]
    min_beds = int(settings["min_beds"])  # type: ignore[arg-type]
    hide_pending = bool(settings["hide_pending"])

    all_rows_html: List[str] = []
    seen_urls_in_run: set = set()
    total_new = 0
    total_drops = 0
    city_nav_items: List[str] = []

    for idx, loc in enumerate(locations):
        print(f"Scraping live listings for {loc}...")
        city_df = pd.DataFrame()
        try:
            df = scrape_property(
                location=loc,
                listing_type="for_sale",
                price_max=max_price,
                beds_min=min_beds,
                exclude_pending=hide_pending,
            )
            if df is not None and not df.empty:
                dedup_col = "property_url" if "property_url" in df.columns else "street"
                if dedup_col in df.columns:
                    df = df.drop_duplicates(subset=[dedup_col])
                city_df = df
        except Exception as exc:
            print(f"Error scraping {loc}: {exc}")

        # Build rows & write the individual city HTML file right after scraping that city
        city_rows, city_new, city_drops = build_rows_from_df(
            city_df, settings, seen_listings, iso_now
        )
        city_slug = slugify_city(loc)
        city_filename = f"{city_slug}.html"
        city_filepath = os.path.join(REPORT_DIR, city_filename)

        back_nav = '<div class="city-nav"><a href="../peninsula_homes_for_sale.html">&larr; All Peninsula Cities</a></div>'
        city_html = render_html_report(
            page_title=f"{loc} - Homes for Sale",
            rows_html=city_rows,
            scrape_timestamp=scrape_timestamp,
            new_count=city_new,
            drop_count=city_drops,
            refresh_seconds=REFRESH_SECONDS,
            nav_links_html=back_nav,
        )
        with open(city_filepath, "w", encoding="utf-8") as f:
            f.write(city_html)

        print(f"  -> Generated {city_filepath} ({len(city_rows)} listings)")
        city_nav_items.append(
            f'<a href="{REPORT_DIR}/{city_filename}">{loc} ({len(city_rows)})</a>'
        )

        # Accumulate unique listings across cities for the master report
        if not city_df.empty:
            for _, row in city_df.iterrows():
                prop_key = safe_str(row.get("property_url")) or safe_str(row.get("street"))
                if prop_key and prop_key not in seen_urls_in_run:
                    seen_urls_in_run.add(prop_key)
            all_rows_html.extend(city_rows)
            total_new += city_new
            total_drops += city_drops

        if idx < len(locations) - 1:
            time.sleep(REQUEST_DELAY_SECONDS)

    save_seen_listings(SEEN_FILE, seen_listings)

    nav_bar = f'<div class="city-nav">{"".join(city_nav_items)}</div>'
    master_html = render_html_report(
        page_title="Peninsula Homes for Sale",
        rows_html=all_rows_html,
        scrape_timestamp=scrape_timestamp,
        new_count=total_new,
        drop_count=total_drops,
        refresh_seconds=REFRESH_SECONDS,
        nav_links_html=nav_bar,
    )

    with open(OUTPUT_HTML, "w", encoding="utf-8") as f:
        f.write(master_html)

    print(
        f"Saved {len(all_rows_html)} total listings to {OUTPUT_HTML} "
        f"({total_new} new, {total_drops} price drops) at {scrape_timestamp}."
    )


if __name__ == "__main__":
    main()