"""Export deduplicated flats (view ads_unique) to docs/data.json for the GitHub Pages dashboard.

Usage: python export_site.py   (run fetch.py and dedupe.py first)
Row layout (see docs/index.html, COLS): compact arrays keep the file small.
"""
import hashlib
import json
import sqlite3
from collections import Counter
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd

import re

from dedupe import norm_seller

ROOT = Path(__file__).resolve().parent
DB_PATH = ROOT / "immo.sqlite"
OUT = ROOT / "docs" / "data.json"
VIENNA = ZoneInfo("Europe/Vienna")
GOLD = {"min_area": 50, "max_price": 1000}   # golden star: whole rental flat > 50 m² and < € 1,000 / month
# rooms in shared flats are listed with the whole flat's area but only the room's rent: not a deal
SHARED = re.compile(r"\b(?:wg|wohngemeinschaft|studentenzimmer|einzelzimmer|doppelzimmer|mitbewohner\w*|untermiete|"
                    r"bettplatz|studentenheim|schlafplatz|zimmer\s+zu\s+vermieten|zimmer\s+in\s+(?:einer|\d+er))\b", re.I)
DISTRICTS = [
    "Innere Stadt", "Leopoldstadt", "Landstraße", "Wieden", "Margareten", "Mariahilf", "Neubau",
    "Josefstadt", "Alsergrund", "Favoriten", "Simmering", "Meidling", "Hietzing", "Penzing",
    "Rudolfsheim-Fünfhaus", "Ottakring", "Hernals", "Währing", "Döbling", "Brigittenau",
    "Floridsdorf", "Donaustadt", "Liesing",
]


def jitter(key: str) -> tuple[float, float]:
    """Deterministic ±~600 m scatter so flats without coordinates don't stack on one point."""
    h = hashlib.md5(key.encode()).digest()
    return (h[0] / 255 - 0.5) * 0.011, (h[1] / 255 - 0.5) * 0.016


def run_days(conn) -> list:
    """Days (Vienna time) with at least one complete fetch run: the x-axis of the tracking charts."""
    runs = pd.read_sql_query("SELECT run_ts FROM runs WHERE complete = 1", conn)
    return sorted(set(pd.to_datetime(runs.run_ts, utc=True, format="ISO8601").dt.tz_convert(VIENNA).dt.strftime("%Y-%m-%d")))


def main():
    conn = sqlite3.connect(DB_PATH)
    u = pd.read_sql_query(
        "SELECT source, source_id, tenure, price_eur, area_m2, rooms, postcode, lat, lon, "
        "seller_type, seller_name, title, published_at, cluster_id, cluster_active, cluster_first_seen, cluster_gone_at "
        "FROM ads_unique", conn)
    # coordinates of any member of the cluster (derstandard rows have none)
    c = pd.read_sql_query(
        "SELECT cluster_id, AVG(lat) lat2, AVG(lon) lon2 FROM ads_clean WHERE lat IS NOT NULL GROUP BY 1", conn)
    u = u.merge(c, on="cluster_id", how="left")
    u["lat"] = u.lat.fillna(u.lat2)
    u["lon"] = u.lon.fillna(u.lon2)

    pc = pd.to_numeric(u.postcode, errors="coerce")
    vienna = pc.between(1010, 1230) & (pc % 10 == 0)
    print(f"dropping {(~vienna).sum()} flats with non-Vienna/unknown postcode")
    u, pc = u[vienna].copy(), pc[vienna]
    u["district"] = ((pc - 1000) // 10).astype(int)

    centroid = u.groupby("district")[["lat", "lon"]].median()
    approx = u.lat.isna()
    for i in u.index[approx]:
        la, lo = centroid.loc[u.at[i, "district"]]
        dj, dl = jitter(f"{u.at[i, 'source']}{u.at[i, 'source_id']}")
        u.at[i, "lat"], u.at[i, "lon"] = la + dj, lo + dl

    ts = pd.to_datetime(u.published_at, utc=True, format="ISO8601").dt.tz_convert(VIENNA)
    u["day"] = ts.dt.strftime("%Y-%m-%d")
    u["dow"] = ts.dt.day_of_week
    u["hour"] = ts.dt.hour

    def vday(col):
        return pd.to_datetime(col, utc=True, format="ISO8601").dt.tz_convert(VIENNA).dt.strftime("%Y-%m-%d")

    u["first"] = vday(u.cluster_first_seen)
    u["gone_day"] = vday(u.cluster_gone_at).where(u.cluster_active == 0)

    u["gold"] = ((u.tenure == "rent") & (u.area_m2 > GOLD["min_area"]) & (u.price_eur < GOLD["max_price"])
                 & ~u.title.fillna("").str.contains(SHARED)).astype(int)

    u["seller_key"] = u.seller_name.map(norm_seller)
    names = u.dropna(subset=["seller_key"]).groupby("seller_key").seller_name.agg(lambda s: Counter(s).most_common(1)[0][0])
    keys = list(names.index)
    kidx = {k: i for i, k in enumerate(keys)}

    rows = []
    for r in u.itertuples():
        rows.append([
            int(r.tenure == "buy"), round(r.lat, 5), round(r.lon, 5), round(r.price_eur),
            round(r.area_m2, 1), r.rooms if pd.notna(r.rooms) else None, r.district,
            r.day, int(r.dow), int(r.hour), int(r.seller_type == "company"),
            kidx.get(r.seller_key, -1), r.source[0] + r.source_id, int(approx[r.Index]),
            int(r.cluster_active == 0), r.first, r.gone_day if r.cluster_active == 0 else None,
            int(r.gold), r.title if r.gold else None,
        ])

    out = {
        "generated": pd.Timestamp.now(tz=VIENNA).strftime("%Y-%m-%d %H:%M"),
        "cols": ["buy", "lat", "lon", "price", "area", "rooms", "district", "day", "dow", "hour",
                 "company", "seller", "ref", "approx", "gone", "first", "gone_at", "gold", "title"],
        "gold": GOLD, "districts": DISTRICTS, "sellers": list(names.values), "rows": rows, "run_days": run_days(conn),
    }
    OUT.parent.mkdir(exist_ok=True)
    OUT.write_text(json.dumps(out, ensure_ascii=False, separators=(",", ":")))
    print(f"wrote {len(rows)} flats -> {OUT} ({OUT.stat().st_size / 1e6:.1f} MB), "
          f"{int(approx.sum())} with approximate location")


if __name__ == "__main__":
    main()
