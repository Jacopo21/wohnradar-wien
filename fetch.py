"""Fetch Vienna apartments (rent + buy) from willhaben.at and derstandard.at into one SQLite table.

Search pages already carry price/area/rooms/seller, so no per-listing detail request is made.
Usage: python fetch.py [--source willhaben|derstandard|all] [--tenure rent|buy|all] [--max-pages N]
"""
import argparse
import json
import os
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from clients import derstandard as ds
from clients import willhaben as wh

DB_PATH = Path(__file__).resolve().parent / "immo.sqlite"

SCHEMA = """
CREATE TABLE IF NOT EXISTS ads (
    source TEXT NOT NULL, source_id TEXT NOT NULL, tenure TEXT NOT NULL,
    title TEXT, price_eur REAL, area_m2 REAL, rooms REAL,
    postcode TEXT, district TEXT, street TEXT, lat REAL, lon REAL,
    seller_type TEXT, seller_name TEXT, published_at TEXT, url TEXT,
    group_id TEXT, raw_json TEXT,
    first_seen_at TEXT NOT NULL, last_seen_at TEXT NOT NULL, gone_at TEXT,
    PRIMARY KEY (source, source_id, tenure)
);
CREATE TABLE IF NOT EXISTS ad_prices (
    source TEXT NOT NULL, source_id TEXT NOT NULL, tenure TEXT NOT NULL,
    price_eur REAL, seen_at TEXT NOT NULL,
    PRIMARY KEY (source, source_id, tenure, price_eur)
);
CREATE TABLE IF NOT EXISTS runs (
    run_ts TEXT NOT NULL, source TEXT NOT NULL, tenure TEXT NOT NULL,
    n_seen INTEGER NOT NULL, complete INTEGER NOT NULL,
    PRIMARY KEY (run_ts, source, tenure)
);
"""


def migrate(conn: sqlite3.Connection):
    """Upgrade a DB created before gone-tracking: add gone_at, backfill one complete run per partition."""
    if "gone_at" not in {r[1] for r in conn.execute("PRAGMA table_info(ads)")}:
        conn.execute("ALTER TABLE ads ADD COLUMN gone_at TEXT")
    if not conn.execute("SELECT 1 FROM runs LIMIT 1").fetchone():
        conn.execute("""INSERT INTO runs SELECT MAX(last_seen_at), source, tenure, COUNT(*), 1
                        FROM ads GROUP BY source, tenure""")
    conn.commit()


def record_run(conn: sqlite3.Connection, source: str, tenure: str, ts: str, n_seen: int, ok: bool) -> bool:
    """Store the run; if it looks complete, mark ads not seen in it as gone. Returns completeness.

    Complete = no aborted pages and at least 90% of the previous complete run's ads. A partial or
    blocked run must never mark ads gone. Project (group) children are skipped: the search page only
    returns some of them, so their absence proves nothing.
    """
    prev = conn.execute("SELECT n_seen FROM runs WHERE source=? AND tenure=? AND complete=1 "
                        "ORDER BY run_ts DESC LIMIT 1", (source, tenure)).fetchone()
    complete = bool(ok and n_seen > 0 and n_seen >= 0.9 * (prev[0] if prev else 0))
    conn.execute("INSERT OR REPLACE INTO runs VALUES (?, ?, ?, ?, ?)", (ts, source, tenure, n_seen, int(complete)))
    if complete:
        conn.execute("UPDATE ads SET gone_at=? WHERE source=? AND tenure=? AND last_seen_at < ? "
                     "AND gone_at IS NULL AND group_id IS NULL", (ts, source, tenure, ts))
    conn.commit()
    return complete


STORE_RAW = os.environ.get("STORE_RAW", "1") != "0"   # STORE_RAW=0: skip raw_json (CI state stays small)


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# --- normalizers: source payload -> common row -------------------------------------------
def from_willhaben(l: dict, tenure: str) -> dict:
    return dict(
        source="willhaben", source_id=str(l["id"]), tenure=tenure, title=l["title"],
        price_eur=l["price"], area_m2=l["area_m2"], rooms=l["rooms"],
        postcode=l["postcode"], district=l["district"], street=None,
        lat=l["latitude"], lon=l["longitude"],
        seller_type="private" if l["seller_type"] == "private" else "company",
        seller_name=l["seller_name"], published_at=l["published"], url=l["url"],
        group_id=None, raw_json=json.dumps(l, ensure_ascii=False) if STORE_RAW else None,
    )


def from_derstandard(e: dict, tenure: str, group: dict | None = None) -> dict:
    """e: search entry (or project child entry; then `group` supplies location/advertiser)."""
    prop = e["property"]
    prop_areas = prop.get("areas") or {}
    areas = {a["kind"]: a["value"] for a in prop_areas.get("details") or []}
    loc = prop.get("location") or (group or {}).get("location") or {}
    adv = e.get("advertiser") or (group or {}).get("advertiser") or {}
    company = (adv.get("company") or {}).get("name")
    return dict(
        source="derstandard", source_id=str(e["id"]), tenure=tenure, title=e["title"],
        price_eur=((prop.get("costs") or {}).get("main") or {}).get("value"),
        area_m2=areas.get("LIVING_SPACE") or (prop_areas.get("main") or {}).get("value"),
        rooms=areas.get("ROOM_COUNT"),
        postcode=loc.get("zipCode"), district=loc.get("district") or None,
        street=loc.get("street") or None, lat=None, lon=None,
        seller_type="company" if company else "private", seller_name=company,
        published_at=(e.get("metaData") or {}).get("publishedAt"),
        url=f"{ds.BASE}/detail/{e['id']}",
        group_id=str((group or {}).get("id")) if group else None,
        raw_json=json.dumps(e, ensure_ascii=False) if STORE_RAW else None,
    )


# --- iterators ---------------------------------------------------------------------------
def iter_willhaben(tenure: str, max_pages: int | None, status: dict):
    for l in wh.search_all(tenure, max_pages=max_pages):
        yield from_willhaben(l, tenure)
        # search_all paginates internally; one request per 200 rows, so no extra delay needed


def iter_derstandard(tenure: str, max_pages: int | None, status: dict):
    for district in ds.DISTRICTS:
        n_pages = 0
        for attempt in range(3):  # WAF challenge is intermittent: back off and retry the district
            try:
                for res in ds.iter_search(district, tenure, delay=1.5):  # slower: datacenter IPs get 403 when too fast
                    for e in res["entries"]:
                        yield from_derstandard(e, tenure)
                    for g in res["groups"]:
                        for child in g.get("properties", []):
                            if child.get("matching", True):
                                yield from_derstandard(child["property"], tenure, group=g)
                    n_pages += 1
                    if max_pages and n_pages >= max_pages:
                        break
                break
            except RuntimeError as exc:
                print(f"[WARN] derstandard district {district} {tenure}: {exc}; retry in 90s")
                time.sleep(90)
        else:
            print(f"[ABORT] derstandard district {district} {tenure} gave up after 3 attempts")
            status["ok"] = False


def save(conn: sqlite3.Connection, row: dict, ts: str):
    conn.execute(
        """INSERT INTO ads (source, source_id, tenure, title, price_eur, area_m2, rooms, postcode,
               district, street, lat, lon, seller_type, seller_name, published_at, url, group_id,
               raw_json, first_seen_at, last_seen_at)
           VALUES (:source, :source_id, :tenure, :title, :price_eur, :area_m2, :rooms, :postcode,
               :district, :street, :lat, :lon, :seller_type, :seller_name, :published_at, :url,
               :group_id, :raw_json, :ts, :ts)
           ON CONFLICT(source, source_id, tenure) DO UPDATE SET
               title=excluded.title, price_eur=excluded.price_eur, area_m2=excluded.area_m2,
               rooms=excluded.rooms, postcode=excluded.postcode, district=excluded.district,
               street=COALESCE(excluded.street, ads.street), lat=excluded.lat, lon=excluded.lon,
               seller_type=excluded.seller_type, seller_name=excluded.seller_name,
               published_at=excluded.published_at, raw_json=excluded.raw_json, last_seen_at=:ts,
               gone_at=NULL""",
        {**row, "ts": ts},
    )
    if row["price_eur"] is not None:
        conn.execute(
            "INSERT OR IGNORE INTO ad_prices VALUES (?, ?, ?, ?, ?)",
            (row["source"], row["source_id"], row["tenure"], row["price_eur"], ts),
        )


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--source", choices=["willhaben", "derstandard", "all"], default="all")
    ap.add_argument("--tenure", choices=["rent", "buy", "all"], default="all")
    ap.add_argument("--max-pages", type=int, default=None, help="cap pages per partition (testing)")
    ap.add_argument("--db", type=Path, default=DB_PATH)
    a = ap.parse_args()

    conn = sqlite3.connect(a.db)
    conn.executescript(SCHEMA)
    migrate(conn)
    ts = now()
    sources = {"willhaben": iter_willhaben, "derstandard": iter_derstandard}
    n_complete = n_run = 0
    for name, it in sources.items():
        if a.source not in (name, "all"):
            continue
        for tenure in ("rent", "buy"):
            if a.tenure not in (tenure, "all"):
                continue
            n, status = 0, {"ok": a.max_pages is None}      # --max-pages runs are never complete
            try:
                for row in it(tenure, a.max_pages, status):
                    save(conn, row, ts)
                    n += 1
                    if n % 500 == 0:
                        conn.commit()
                        print(f"[{name} {tenure}] {n} ads")
            except Exception as exc:                          # blocked / network: keep what we got
                print(f"[ERROR] {name} {tenure}: {exc}")
                status["ok"] = False
            conn.commit()
            done = record_run(conn, name, tenure, ts, n, status["ok"])
            n_run += 1
            n_complete += done
            print(f"[DONE] {name} {tenure}: {n} ads, {'complete' if done else 'INCOMPLETE (no ads marked gone)'}")
    if a.max_pages is None and n_run and not n_complete:
        sys.exit("no partition completed: blocked or offline")

if __name__ == "__main__":
    main()
