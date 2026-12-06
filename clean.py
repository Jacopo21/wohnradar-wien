import argparse
import hashlib
import json
import re
import sqlite3
from datetime import datetime
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
DB_PATH = SCRIPT_DIR / "derstandard_immo.sqlite"

VIENNA_DISTRICTS_BY_PLZ = {
    "1010": "01. Innere Stadt", "1020": "02. Leopoldstadt", "1030": "03. Landstraße",
    "1040": "04. Wieden", "1050": "05. Margareten", "1060": "06. Mariahilf",
    "1070": "07. Neubau", "1080": "08. Josefstadt", "1090": "09. Alsergrund",
    "1100": "10. Favoriten", "1110": "11. Simmering", "1120": "12. Meidling",
    "1130": "13. Hietzing", "1140": "14. Penzing", "1150": "15. Rudolfsheim-Fünfhaus",
    "1160": "16. Ottakring", "1170": "17. Hernals", "1180": "18. Währing",
    "1190": "19. Döbling", "1200": "20. Brigittenau", "1210": "21. Floridsdorf",
    "1220": "22. Donaustadt", "1230": "23. Liesing",
}

STREET_REGEX = re.compile(
    r"\b([A-ZÄÖÜ][a-zäöüß]+(?:[ -][A-ZÄÖÜa-zäöüß]+){0,2}"
    r"(?:straße|gasse|platz|ring|kai|allee|weg|zeile|lände|promenade|markt|hof|viertel))"
    r"(?:\s+(\d{1,3}))?\b"
)


# ---------------------------------------------------------------------------
# 1. PARSING & EXTRACTION HELPERS
# ---------------------------------------------------------------------------
def parse_at_float(val: str | int | float | None) -> float | None:
    if val is None:
        return None
    if isinstance(val, (int, float)):
        return float(val)
    cleaned = re.sub(r",[-–—]+", "", str(val).strip())
    match = re.search(r"-?\d{1,3}(?:\.\d{3})+(?:,\d+)?|-?\d+(?:,\d+)?", cleaned)
    if not match:
        return None
    num_str = match.group(0)
    if "," in num_str:
        num_str = num_str.replace(".", "").replace(",", ".")
    elif re.fullmatch(r"-?\d{1,3}(?:\.\d{3})+", num_str):
        num_str = num_str.replace(".", "")
    try:
        return float(num_str)
    except ValueError:
        return None


def find_key_recursive(obj, target_key: str):
    if isinstance(obj, dict):
        if target_key in obj and obj[target_key] not in (None, "", []):
            return obj[target_key]
        for v in obj.values():
            res = find_key_recursive(v, target_key)
            if res is not None:
                return res
    elif isinstance(obj, list):
        for item in obj:
            res = find_key_recursive(item, target_key)
            if res is not None:
                return res
    return None


def classify_lister(specs: dict, json_ld: list, title: str, agency_col: str | None) -> tuple[str, str]:
    raw_str = json.dumps(json_ld, ensure_ascii=False)
    seller = find_key_recursive(json_ld, "seller") or find_key_recursive(json_ld, "provider")
    seller_name = seller.get("name") if isinstance(seller, dict) else None
    seller_type = seller.get("@type") if isinstance(seller, dict) else None

    agency = (
        agency_col
        or seller_name
        or specs.get("Anbieter")
        or specs.get("Firma")
        or specs.get("Makler")
    )

    if "/private-ads/" in raw_str:
        if agency and not re.search(r"\bprivat\b", agency, re.I):
            return "Company", agency.strip()
        return "Private", "Private Landlord"

    if seller_type == "Person":
        return "Private", seller_name or "Private Landlord"

    if seller_type in ("RealEstateAgent", "Organization", "Corporation") or agency:
        if agency and re.fullmatch(r"privat(?:anbieter|person)?", agency.strip(), re.I):
            return "Private", "Private Landlord"
        return "Company", (agency or "Commercial Agency").strip()

    if re.search(r"\b(?:von\s+privat|privatanbieter|privatvermietung|^privat\b)", title or "", re.I):
        return "Private", "Private Landlord"

    return "Company", "Commercial Agency"


def extract_rooms(specs: dict, json_ld: list, title: str, desc: str) -> float | None:
    for k in ("Zimmer", "Anzahl Zimmer", "Räume"):
        if k in specs:
            val = parse_at_float(specs[k])
            if val and 0.5 <= val <= 30:
                return val

    ld_rooms = find_key_recursive(json_ld, "numberOfRooms")
    if ld_rooms is not None:
        val = parse_at_float(ld_rooms)
        if val and 0.5 <= val <= 30:
            return val

    for text in (title, desc):
        if text:
            m = re.search(r"\b(\d+(?:[.,]\d+)?)\s*[-\s]?\s*(?:Zimmer|Zi\.?)\b", text, re.I)
            if m:
                val = float(m.group(1).replace(",", "."))
                if 0.5 <= val <= 30:
                    return val
    return None


def extract_floor(specs: dict, title: str, desc: str) -> tuple[int | None, int]:
    """Returns (floor_number, is_roof_floor). EG/Erdgeschoß -> 0."""
    combined = f"{specs.get('Stockwerk', '')} {specs.get('Etage', '')} {title} {desc[:300]}"
    is_dg = int(bool(re.search(r"\b(?:DG|Dachgescho(?:ss|ß)|Penthouse|Maisonette)\b", combined, re.I)))

    if "Stockwerk" in specs or "Etage" in specs:
        raw_fl = specs.get("Stockwerk") or specs.get("Etage") or ""
        if re.search(r"\b(?:EG|Erdgescho(?:ss|ß)|Parterre)\b", raw_fl, re.I):
            return 0, is_dg
        fl_num = parse_at_float(raw_fl)
        if fl_num is not None and -2 <= fl_num <= 60:
            return int(fl_num), is_dg

    m = re.search(r"\b(\d{1,2})\.\s*(?:Stock|Liftstock|OG|Obergescho(?:ss|ß))\b", combined, re.I)
    if m:
        return int(m.group(1)), is_dg
    if re.search(r"\b(?:EG|Erdgescho(?:ss|ß)|Hochparterre)\b", title or "", re.I):
        return 0, is_dg
    return None, is_dg


def parse_lease(befristung: str | None, desc: str) -> tuple[int | None, float | None]:
    text = f"{befristung or ''} {desc[:400]}".lower()
    if befristung and "unbefristet" in befristung.lower():
        return 1, None
    if befristung:
        m_yr = re.search(r"(\d+(?:[.,]\d+)?)\s*jahr", befristung.lower())
        if m_yr:
            return 0, float(m_yr.group(1).replace(",", "."))
        m_mo = re.search(r"(\d+)\s*monat", befristung.lower())
        if m_mo:
            return 0, round(int(m_mo.group(1)) / 12.0, 2)
    if "unbefristet" in text:
        return 1, None
    return None, None


def normalize_era(specs: dict, title: str, desc: str) -> str | None:
    bauart = (specs.get("Bauart") or "").strip()
    if re.search(r"altbau|jahrhundertwende|stilaltbau", bauart, re.I):
        return "Altbau"
    if re.search(r"neubau", bauart, re.I):
        return "Neubau"
    combined = f"{title} {desc[:500]}"
    if re.search(r"\b(?:Altbau|Altbauwohnung|Stilaltbau|Gründerzeit)\b", combined, re.I):
        return "Altbau"
    if re.search(r"\b(?:Neubau|Neubauwohnung|Neubauprojekt|Erstbezug\s+Neubau)\b", combined, re.I):
        return "Neubau"
    return bauart or None


def compute_days_between(iso_start: str | None, iso_end: str | None) -> float | None:
    if not iso_start or not iso_end:
        return None
    try:
        dt1 = datetime.fromisoformat(iso_start.replace("Z", "+00:00"))
        dt2 = datetime.fromisoformat(iso_end.replace("Z", "+00:00"))
        diff = (dt2 - dt1).total_seconds() / 86400.0
        return round(max(diff, 0.0), 2)
    except Exception:
        return None


# ---------------------------------------------------------------------------
# 2. SILVER TABLE BUILDER & HISTORICAL PRICE REPAIR
# ---------------------------------------------------------------------------
def run_cleaning_pipeline(
    db_path: Path = DB_PATH,
    export_csv: Path | None = None,
    export_parquet: Path | None = None,
):
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode=WAL;")

    # Step A: Retroactively repair any thousand-dot truncated prices in Bronze/price_history
    repaired = 0
    for lid, attr_str in conn.execute("SELECT listing_id, attributes_json FROM listings").fetchall():
        specs = json.loads(attr_str) if attr_str else {}
        true_tot = parse_at_float(
            specs.get("Monatliche Kosten inkl. Ust")
            or specs.get("Monatliche Kosten inkl. USt")
            or specs.get("Miete")
            or specs.get("Miete brutto")
            or specs.get("Gesamtmiete")
            or specs.get("Kaufpreis")
        )
        if true_tot is None:
            nb = parse_at_float(specs.get("Gesamtbelastung netto"))
            if nb is not None:
                true_tot = round(nb * 1.10, 2)
        true_net = parse_at_float(specs.get("Miete netto") or specs.get("Hauptmietzins netto"))
        true_bk = parse_at_float(specs.get("Betriebskosten netto") or specs.get("Betriebskosten"))

        cur = conn.execute(
            """
            UPDATE price_history
            SET total_price_eur = ?, net_rent_eur = ?, operating_costs_eur = ?
            WHERE listing_id = ? AND (total_price_eur < 50 OR total_price_eur IS NULL)
            """,
            (true_tot, true_net, true_bk, lid),
        )
        repaired += cur.rowcount
    if repaired:
        print(f"[REPAIR] Fixed {repaired} truncated historical price rows in price_history.")

    # Step B: Recreate Normalized Silver Schema + Deduplicated Gold View
    conn.executescript(
        """
        DROP VIEW IF EXISTS analytical_listings_deduped;
        DROP TABLE IF EXISTS listings_clean;

        CREATE TABLE listings_clean (
            listing_id TEXT PRIMARY KEY,
            property_fingerprint TEXT NOT NULL,
            group_id TEXT,
            is_project_unit INTEGER NOT NULL,

            -- Location
            postcode TEXT,
            district_name TEXT,
            city_or_district TEXT,
            street_hint TEXT,
            lat REAL,
            lon REAL,

            -- Lister & Market Segment
            lister_type TEXT NOT NULL,         -- 'Private' vs 'Company'
            lister_name TEXT,
            is_commission_free INTEGER,
            tenure_type TEXT,                  -- 'rent' vs 'buy'
            property_category TEXT,            -- 'Wohnung', 'Haus', etc.

            -- Building & Physical Specs
            building_era TEXT,                 -- 'Altbau' vs 'Neubau'
            condition TEXT,
            living_area_m2 REAL,
            cellar_area_m2 REAL,
            rooms REAL,
            floor_number INTEGER,
            is_roof_floor INTEGER,

            -- Amenities
            outdoor_spaces_raw TEXT,
            has_balcony INTEGER,
            has_terrace INTEGER,
            has_loggia INTEGER,
            has_garden INTEGER,
            is_furnished INTEGER,

            -- Standardized Austrian Financials
            gross_monthly_eur REAL,
            price_is_estimated_gross INTEGER,
            net_rent_eur REAL,
            operating_costs_net_eur REAL,
            heating_costs_eur REAL,
            other_costs_eur REAL,
            vat_eur REAL,
            purchase_price_eur REAL,
            abloese_eur REAL,
            eur_per_m2_gross REAL,
            eur_per_m2_net_rent REAL,
            eur_per_m2_buy REAL,
            bk_share_of_gross_pct REAL,

            -- Contract & Energy
            availability TEXT,
            is_unbefristet INTEGER,
            lease_years REAL,
            heating_type TEXT,
            fuel_type TEXT,
            hwb_kwh_m2 REAL,
            hwb_class TEXT,
            fgee REAL,

            -- Metadata, Timing & Quality Flags
            image_count INTEGER,
            date_posted TEXT,
            first_seen_at TEXT,
            last_seen_at TEXT,
            days_on_market REAL,
            price_change_count INTEGER,
            is_outlier INTEGER NOT NULL,
            outlier_reason TEXT,
            title TEXT,
            description TEXT,
            url TEXT
        );

        CREATE INDEX idx_clean_plz ON listings_clean(postcode);
        CREATE INDEX idx_clean_lister ON listings_clean(lister_type);
        CREATE INDEX idx_clean_era ON listings_clean(building_era);
        CREATE INDEX idx_clean_fp ON listings_clean(property_fingerprint);
        """
    )

    rows = conn.execute(
        """
        SELECT l.listing_id, l.group_id, l.url, l.title, l.tenure_type,
               l.postcode, l.city_or_district, l.agency_name, l.is_commission_free,
               l.description, l.attributes_json, l.raw_state_json,
               l.first_seen_at, l.last_seen_at,
               (SELECT COUNT(*) FROM price_history ph WHERE ph.listing_id = l.listing_id) AS price_obs
        FROM listings l
        """
    ).fetchall()

    clean_records = []
    for (
        lid, gid, url, title, tenure, postcode, city, agency_col, comm_free,
        desc_col, attr_str, raw_str, first_seen, last_seen, price_obs
    ) in rows:
        specs = json.loads(attr_str) if attr_str else {}
        raw_state = json.loads(raw_str) if raw_str else {}
        json_ld = raw_state.get("json_ld", []) if isinstance(raw_state, dict) else []

        title = (title or find_key_recursive(json_ld, "name") or "").strip()
        desc = (find_key_recursive(json_ld, "description") or desc_col or "").strip()
        date_posted = find_key_recursive(json_ld, "datePosted")

        images = find_key_recursive(json_ld, "image")
        image_count = len(images) if isinstance(images, list) else (1 if isinstance(images, str) else 0)

        # Address & Geo from JSON-LD + Regex fallback
        addr = find_key_recursive(json_ld, "address")
        if not postcode and isinstance(addr, dict):
            postcode = str(addr.get("postalCode", "")).strip() or None
        district_name = VIENNA_DISTRICTS_BY_PLZ.get(postcode or "", city)

        street_hint = addr.get("streetAddress") if isinstance(addr, dict) else None
        if not street_hint:
            m_st = STREET_REGEX.search(title) or STREET_REGEX.search(desc)
            if m_st:
                street_hint = f"{m_st.group(1)} {m_st.group(2)}".strip() if m_st.group(2) else m_st.group(1)

        geo = find_key_recursive(json_ld, "geo")
        lat = parse_at_float(geo.get("latitude")) if isinstance(geo, dict) else None
        lon = parse_at_float(geo.get("longitude")) if isinstance(geo, dict) else None

        # Lister & Property Type
        lister_type, lister_name = classify_lister(specs, json_ld, title, agency_col)
        raw_objektart = specs.get("Objektart", "")
        prop_cat = raw_objektart.split(",")[0].strip() if raw_objektart else "Wohnung"

        if not tenure:
            tenure = "buy" if ("Kaufpreis" in specs and "Miete" not in specs) else "rent"

        # Dimensions & Specs
        area = parse_at_float(
            specs.get("Wohnfläche")
            or specs.get("Nutzfläche")
            or specs.get("Gesamtfläche")
            or specs.get("Grundfläche")
        )
        cellar = parse_at_float(specs.get("Kellerfläche"))
        rooms = extract_rooms(specs, json_ld, title, desc)
        floor_num, is_dg = extract_floor(specs, title, desc)
        era = normalize_era(specs, title, desc)
        condition = specs.get("Zustand")

        # Amenities
        outdoor_raw = specs.get("Freiflächen", "")
        outdoor_search = f"{outdoor_raw} {title}".lower()
        has_balcony = int("balkon" in outdoor_search or "französischer balkon" in outdoor_search)
        has_terrace = int("terrasse" in outdoor_search or "dachterrasse" in outdoor_search)
        has_loggia = int("loggia" in outdoor_search)
        has_garden = int("garten" in outdoor_search or "eigengarten" in outdoor_search)
        is_furnished = int(
            "möbliert" in f"{condition or ''} {title} {desc[:300]}".lower()
            and "unmöbliert" not in f"{condition or ''} {title}".lower()
        )

        # Financials
        purchase_eur = parse_at_float(specs.get("Kaufpreis")) if tenure == "buy" else None
        explicit_gross_rent = parse_at_float(
            specs.get("Monatliche Kosten inkl. Ust")
            or specs.get("Monatliche Kosten inkl. USt")
            or specs.get("Miete")
            or specs.get("Miete brutto")
            or specs.get("Gesamtmiete")
        ) if tenure == "rent" else None

        net_burden = parse_at_float(specs.get("Gesamtbelastung netto"))
        if tenure == "rent":
            if explicit_gross_rent is not None:
                gross_monthly = explicit_gross_rent
                is_est_gross = 0
            elif net_burden is not None:
                gross_monthly = round(net_burden * 1.10, 2)
                is_est_gross = 1
            else:
                gross_monthly = None
                is_est_gross = 0
        else:
            gross_monthly = None
            is_est_gross = 0

        net_rent = parse_at_float(specs.get("Miete netto") or specs.get("Hauptmietzins netto"))
        bk_net = parse_at_float(specs.get("Betriebskosten netto") or specs.get("Betriebskosten"))
        heat_eur = parse_at_float(specs.get("Heizkosten netto") or specs.get("Heizkosten brutto"))
        other_eur = parse_at_float(specs.get("Sonstige Kosten netto"))
        vat_eur = parse_at_float(specs.get("Ust") or specs.get("USt"))
        abloese_eur = parse_at_float(specs.get("Ablöse"))

        eur_m2_gross = (
            round(gross_monthly / area, 2) if (gross_monthly and area and area >= 10) else None
        )
        eur_m2_net = (
            round(net_rent / area, 2) if (net_rent and area and area >= 10) else None
        )
        eur_m2_buy = (
            round(purchase_eur / area, 2) if (purchase_eur and area and area >= 10) else None
        )
        bk_share = (
            round((bk_net * 1.10 / gross_monthly) * 100.0, 1)
            if (bk_net and gross_monthly and gross_monthly > 0)
            else None
        )

        # Contract & Energy
        is_unbef, lease_yrs = parse_lease(specs.get("Befristung"), desc)
        hwb_val = parse_at_float(specs.get("Heizwärmebedarf (HWB) kWh/m2 im Jahr"))
        hwb_cls = specs.get("Heizwärmebedarf (HWB) Klasse")
        fgee_val = parse_at_float(
            specs.get("Gesamtenergieeffizienz-Faktor (fGEE)")
            or specs.get("Gesamtenergieeffizienz-Faktor")
        )

        dom = compute_days_between(date_posted or first_seen, last_seen)

        # Outlier Detection Rules
        outlier_reasons = []
        if area is None or area < 12 or area > 600:
            outlier_reasons.append("invalid_area")
        if tenure == "rent":
            if gross_monthly is None:
                outlier_reasons.append("missing_rent")
            elif eur_m2_gross and (eur_m2_gross < 4.0 or eur_m2_gross > 65.0):
                outlier_reasons.append(f"extreme_rent_m2({eur_m2_gross})")
        elif tenure == "buy":
            if purchase_eur is None:
                outlier_reasons.append("missing_buy_price")
            elif eur_m2_buy and (eur_m2_buy < 1000.0 or eur_m2_buy > 35000.0):
                outlier_reasons.append(f"extreme_buy_m2({eur_m2_buy})")

        is_outlier = int(len(outlier_reasons) > 0)
        outlier_reason = ",".join(outlier_reasons) if outlier_reasons else None

        # Deduplication Fingerprint (links relisted apartments across new IDs)
        fp_raw = "|".join([
            str(postcode or ""),
            str(tenure or ""),
            str(round(area)) if area else "no_area",
            str(rooms or "no_rm"),
            str(era or ""),
            str(lister_type),
            str((street_hint or "").lower()[:20]),
        ])
        fingerprint = hashlib.sha1(fp_raw.encode("utf-8")).hexdigest()[:16]

        clean_records.append((
            lid, fingerprint, gid, int(gid is not None),
            postcode, district_name, city, street_hint, lat, lon,
            lister_type, lister_name, comm_free, tenure, prop_cat,
            era, condition, area, cellar, rooms, floor_num, is_dg,
            outdoor_raw or None, has_balcony, has_terrace, has_loggia, has_garden, is_furnished,
            gross_monthly, is_est_gross, net_rent, bk_net, heat_eur, other_eur, vat_eur,
            purchase_eur, abloese_eur, eur_m2_gross, eur_m2_net, eur_m2_buy, bk_share,
            specs.get("Verfügbarkeit"), is_unbef, lease_yrs,
            specs.get("Heizungsart"), specs.get("Befeuerungsart"), hwb_val, hwb_cls, fgee_val,
            image_count, date_posted, first_seen, last_seen, dom,
            max((price_obs or 1) - 1, 0),
            is_outlier, outlier_reason, title, desc, url,
        ))

    placeholders = ",".join(["?"] * 59)
    conn.executemany(f"INSERT INTO listings_clean VALUES ({placeholders})", clean_records)

    # Create Gold Analytical View: Filters outliers & keeps latest listing per physical apartment
    conn.executescript(
        """
        CREATE VIEW analytical_listings_deduped AS
        WITH ranked AS (
            SELECT *,
                   COUNT(*) OVER (PARTITION BY property_fingerprint) AS relist_count,
                   MIN(COALESCE(date_posted, first_seen_at)) OVER (PARTITION BY property_fingerprint) AS true_first_listed_at,
                   ROW_NUMBER() OVER (
                       PARTITION BY property_fingerprint
                       ORDER BY last_seen_at DESC, listing_id DESC
                   ) AS rn
            FROM listings_clean
            WHERE is_outlier = 0
        )
        SELECT * FROM ranked WHERE rn = 1;
        """
    )
    conn.commit()

    # Print Diagnostic Summary Report
    total = len(clean_records)
    valid_dedup = conn.execute("SELECT COUNT(*) FROM analytical_listings_deduped").fetchone()[0]
    outliers = conn.execute("SELECT COUNT(*) FROM listings_clean WHERE is_outlier = 1").fetchone()[0]

    print(f"\n=== SILVER & GOLD CLEANING SUMMARY ===")
    print(f"Total Bronze rows processed : {total}")
    print(f"Flagged outliers            : {outliers}")
    print(f"Valid deduplicated flats    : {valid_dedup} (removed {total - outliers - valid_dedup} duplicate relistings)")

    print("\n--- Private vs. Company Breakdown (Valid Rentals) ---")
    for r in conn.execute(
        """
        SELECT lister_type,
               COUNT(*) AS n,
               ROUND(AVG(living_area_m2), 1) AS avg_m2,
               ROUND(AVG(gross_monthly_eur), 0) AS avg_gross,
               ROUND(AVG(eur_per_m2_gross), 2) AS avg_gross_m2,
               ROUND(AVG(eur_per_m2_net_rent), 2) AS avg_net_m2,
               ROUND(AVG(days_on_market), 1) AS avg_dom
        FROM analytical_listings_deduped
        WHERE tenure_type = 'rent'
        GROUP BY lister_type
        """
    ):
        print(
            f"  {r[0]:8s} | n={r[1]:4d} | ø {r[2]:5.1f} m² | ø € {r[3]:6.0f} "
            f"| Gross: € {r[4]}/m² | Net: € {r[5]}/m² | ø DOM: {r[6]}d"
        )

    print("\n--- Altbau vs. Neubau Breakdown (Valid Rentals) ---")
    for r in conn.execute(
        """
        SELECT COALESCE(building_era, 'Unspecified') AS era,
               COUNT(*) AS n,
               ROUND(AVG(eur_per_m2_gross), 2) AS avg_gross_m2,
               ROUND(AVG(bk_share_of_gross_pct), 1) AS bk_pct,
               ROUND(AVG(hwb_kwh_m2), 1) AS avg_hwb
        FROM analytical_listings_deduped
        WHERE tenure_type = 'rent'
        GROUP BY era
        ORDER BY n DESC
        """
    ):
        print(
            f"  {r[0]:12s} | n={r[1]:4d} | Gross: € {r[2]}/m² "
            f"| BK share: {r[3]}% | ø HWB: {r[4]} kWh/m²"
        )

    # Optional Exports for Pandas / R / DuckDB
    if export_csv or export_parquet:
        import pandas as pd
        df = pd.read_sql_query("SELECT * FROM analytical_listings_deduped", conn)
        if export_csv:
            df.to_csv(export_csv, index=False)
            print(f"\n[EXPORT] Saved clean CSV ({len(df)} rows) -> {export_csv}")
        if export_parquet:
            df.to_parquet(export_parquet, index=False)
            print(f"[EXPORT] Saved clean Parquet ({len(df)} rows) -> {export_parquet}")

    conn.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Clean Bronze SQLite data into Silver/Gold analytical tables")
    parser.add_argument("--csv", type=Path, default=SCRIPT_DIR / "vienna_clean.csv", help="Output CSV path")
    parser.add_argument("--parquet", type=Path, default=None, help="Optional Parquet output path")
    args = parser.parse_args()

    run_cleaning_pipeline(export_csv=args.csv, export_parquet=args.parquet)