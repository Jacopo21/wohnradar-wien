import argparse
import asyncio
import json
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from bs4 import BeautifulSoup
from curl_cffi.requests import AsyncSession
from playwright.async_api import async_playwright

SCRIPT_DIR = Path(__file__).resolve().parent
DB_PATH = SCRIPT_DIR / "derstandard_immo.sqlite"
BASE_URL = "https://immobilien.derstandard.at"

VIENNA_DISTRICTS = [
    "wien-innere-stadt", "wien-leopoldstadt", "wien-landstrasse", "wien-wieden",
    "wien-margareten", "wien-mariahilf", "wien-neubau", "wien-josefstadt",
    "wien-alsergrund", "wien-favoriten", "wien-simmering", "wien-meidling",
    "wien-hietzing", "wien-penzing", "wien-rudolfsheim-fuenfhaus", "wien-ottakring",
    "wien-hernals", "wien-waehring", "wien-doebling", "wien-brigittenau",
    "wien-floridsdorf", "wien-donaustadt", "wien-liesing",
]

OTHER_STATES = [
    "burgenland", "kaernten", "niederoesterreich", "oberoesterreich",
    "salzburg", "steiermark", "tirol", "vorarlberg",
]

PROPERTY_TYPES = ["wohnung", "haus", "grundstueck", "gewerbeimmobilie", "anlageobjekt"]
TENURE_TYPES = ["mieten", "kaufen"]


# ---------------------------------------------------------------------------
# 1. STRICT AUSTRIAN (de-AT) NUMBER PARSER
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


# ---------------------------------------------------------------------------
# 2. BRONZE DATABASE INITIALIZATION
# ---------------------------------------------------------------------------
def init_db(db_path: Path = DB_PATH) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS projects (
            group_id TEXT PRIMARY KEY,
            title TEXT,
            url TEXT,
            unit_count INTEGER,
            first_seen_at TEXT NOT NULL,
            last_seen_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS listings (
            listing_id TEXT PRIMARY KEY,
            group_id TEXT REFERENCES projects(group_id),
            partition_source TEXT,
            url TEXT NOT NULL,
            title TEXT,
            page_title TEXT,
            tenure_type TEXT,
            property_type TEXT,
            postcode TEXT,
            city_or_district TEXT,
            living_area_m2 REAL,
            rooms REAL,
            hwb_value REAL,
            fgee_value REAL,
            agency_name TEXT,
            is_commission_free INTEGER,
            description TEXT,
            attributes_json TEXT,
            raw_state_json TEXT,
            first_seen_at TEXT NOT NULL,
            last_seen_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS price_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            listing_id TEXT NOT NULL REFERENCES listings(listing_id),
            scraped_at TEXT NOT NULL,
            total_price_eur REAL,
            net_rent_eur REAL,
            operating_costs_eur REAL,
            UNIQUE(listing_id, total_price_eur, net_rent_eur, operating_costs_eur)
        );

        CREATE TABLE IF NOT EXISTS crawl_progress (
            partition_path TEXT NOT NULL,
            crawl_date TEXT NOT NULL,
            pages_crawled INTEGER NOT NULL,
            completed_at TEXT NOT NULL,
            PRIMARY KEY (partition_path, crawl_date)
        );
        """
    )
    existing_cols = {r[1] for r in conn.execute("PRAGMA table_info(listings)").fetchall()}
    for col_name, col_type in [("partition_source", "TEXT"), ("page_title", "TEXT")]:
        if col_name not in existing_cols:
            conn.execute(f"ALTER TABLE listings ADD COLUMN {col_name} {col_type};")

    proj_cols = {r[1] for r in conn.execute("PRAGMA table_info(projects)").fetchall()}
    if "unit_count" not in proj_cols:
        conn.execute("ALTER TABLE projects ADD COLUMN unit_count INTEGER;")

    conn.commit()
    return conn


# ---------------------------------------------------------------------------
# 3. BROWSER SESSION BOOTSTRAP (Single-Pass, No Double-Launch Bug)
# ---------------------------------------------------------------------------
def is_waf_challenge(status_code: int, html: str) -> bool:
    return (
        status_code in (202, 403, 429)
        or "window.gokuProps" in html
        or "token.awswaf.com" in html
        or 'id="challenge-container"' in html
    )


async def mint_browser_session(headless: bool = True) -> tuple[dict[str, str], str, bool]:
    """
    Opens Der Standard once in real Chrome/Chromium, waits until the real search
    DOM loads (verifying 'gokuProps' is gone and '/detail/' links exist), and
    returns (cookies_dict, exact_user_agent, passed_check).
    """
    mode_label = "headless" if headless else "visible"
    print(f"[SESSION] Bootstrapping browser session ({mode_label})...")
    async with async_playwright() as p:
        try:
            browser = await p.chromium.launch(
                channel="chrome",
                headless=headless,
                args=["--disable-blink-features=AutomationControlled"],
            )
        except Exception:
            browser = await p.chromium.launch(
                headless=headless,
                args=["--disable-blink-features=AutomationControlled"],
            )

        context = await browser.new_context(locale="de-AT")
        await context.add_cookies([
            {
                "name": "DSGVO_ZUSAGE_V1",
                "value": "true",
                "domain": ".derstandard.at",
                "path": "/",
            }
        ])

        page = await context.new_page()
        await page.add_init_script(
            "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
        )

        target = f"{BASE_URL}/suche/wien-leopoldstadt/mieten-wohnung?page=1"
        await page.goto(target, wait_until="domcontentloaded", timeout=45000)

        passed = False
        for _ in range(15):
            await page.wait_for_timeout(1000)

            # Click CMP consent button if shown
            for frame in page.frames:
                try:
                    btn = frame.locator(
                        "button:has-text('Einverstanden'), "
                        "button:has-text('Akzeptieren'), "
                        "button[title*='Einverstanden']"
                    )
                    if await btn.count() > 0 and await btn.first.is_visible():
                        await btn.first.click()
                        await page.wait_for_timeout(1200)
                except Exception:
                    pass

            html = await page.content()
            # Break immediately as soon as real listings are rendered!
            if "window.gokuProps" not in html and ("/detail/" in html or "/gruppe/" in html):
                passed = True
                break

        user_agent = await page.evaluate("navigator.userAgent")
        cookies = {c["name"]: c["value"] for c in await context.cookies()}
        title = await page.title()
        await browser.close()

        print(f"[SESSION] Ready! Cookies={len(cookies)} | Verified={passed} | Title='{title}'")
        return cookies, user_agent, passed


# ---------------------------------------------------------------------------
# 4. HTML & JSON-LD EXTRACTION
# ---------------------------------------------------------------------------
def extract_embedded_json(soup: BeautifulSoup) -> dict:
    payload = {}
    for s in soup.find_all("script"):
        script_id = s.get("id", "")
        script_type = s.get("type", "")
        text = (s.string or "").strip()
        if not text:
            continue
        if script_id == "__NEXT_DATA__":
            try:
                payload["next_data"] = json.loads(text)
            except json.JSONDecodeError:
                pass
        elif script_type == "application/ld+json":
            try:
                parsed = json.loads(text)
                if isinstance(parsed, list):
                    payload.setdefault("json_ld", []).extend(parsed)
                else:
                    payload.setdefault("json_ld", []).append(parsed)
            except json.JSONDecodeError:
                pass
    return payload


def parse_detail_html(
    listing_id: str,
    url: str,
    html: str,
    group_id: str | None = None,
    partition_source: str | None = None,
) -> dict:
    soup = BeautifulSoup(html, "lxml")
    embedded = extract_embedded_json(soup)

    title_el = soup.find("h1")
    title = title_el.get_text(" ", strip=True) if title_el else None
    page_title = soup.title.get_text(" ", strip=True) if soup.title else ""

    specs: dict[str, str] = {}
    for dt in soup.find_all(["dt", "th"]):
        dd = dt.find_next_sibling(["dd", "td"])
        if dd:
            k = dt.get_text(" ", strip=True)
            v = dd.get_text(" ", strip=True)
            if k and v:
                specs[k] = v

    for li in soup.find_all("li"):
        children = [
            c.get_text(" ", strip=True)
            for c in li.find_all(["span", "div"], recursive=False)
            if c.get_text(" ", strip=True)
        ]
        if len(children) == 2 and len(children[0]) < 60:
            specs.setdefault(children[0], children[1])

    ld_desc = None
    ld_agency = None
    ld_rooms = None
    for item in embedded.get("json_ld", []):
        if isinstance(item, dict):
            ld_desc = ld_desc or item.get("description")
            if "numberOfRooms" in item:
                ld_rooms = parse_at_float(item.get("numberOfRooms"))
            offers = item.get("offers")
            if isinstance(offers, dict) and isinstance(offers.get("seller"), dict):
                ld_agency = ld_agency or offers["seller"].get("name")

    loc_match = re.search(r"\b(\d{4})\s+([^|,-]+)", page_title or (title or ""))
    postcode = loc_match.group(1) if loc_match else None
    city = loc_match.group(2).strip() if loc_match else None

    tenure_source = f"{partition_source or ''} {page_title}".lower()
    tenure = (
        "rent" if "mieten" in tenure_source
        else ("buy" if "kaufen" in tenure_source else None)
    )

    living_area = parse_at_float(
        specs.get("Wohnfläche")
        or specs.get("Nutzfläche")
        or specs.get("Gesamtfläche")
        or specs.get("Grundfläche")
    )

    rooms = ld_rooms or parse_at_float(specs.get("Zimmer") or specs.get("Anzahl Zimmer"))
    if rooms is None and title:
        m_rooms = re.search(r"\b(\d+(?:[.,]\d+)?)\s*[-\s]?\s*(?:Zimmer|Zi\.?)\b", title, re.I)
        if m_rooms:
            rooms = float(m_rooms.group(1).replace(",", "."))

    total_price = parse_at_float(
        specs.get("Monatliche Kosten inkl. Ust")
        or specs.get("Monatliche Kosten inkl. USt")
        or specs.get("Miete")
        or specs.get("Miete brutto")
        or specs.get("Gesamtmiete")
        or specs.get("Kaufpreis")
        or specs.get("Preis")
    )
    if total_price is None:
        net_burden = parse_at_float(specs.get("Gesamtbelastung netto"))
        if net_burden is not None:
            total_price = round(net_burden * 1.10, 2)

    net_rent = parse_at_float(specs.get("Miete netto") or specs.get("Hauptmietzins netto"))
    op_costs = parse_at_float(specs.get("Betriebskosten netto") or specs.get("Betriebskosten"))
    hwb = parse_at_float(specs.get("Heizwärmebedarf (HWB) kWh/m2 im Jahr") or specs.get("HWB"))
    fgee = parse_at_float(
        specs.get("Gesamtenergieeffizienz-Faktor (fGEE)")
        or specs.get("Gesamtenergieeffizienz-Faktor")
        or specs.get("fGEE")
    )

    full_text = soup.get_text(" ", strip=True)
    commission_free = int(
        "provisionsfrei" in full_text.lower() or "erstauftraggeberprinzip" in full_text.lower()
    )

    return {
        "listing_id": listing_id,
        "group_id": group_id,
        "partition_source": partition_source,
        "url": url,
        "title": title,
        "page_title": page_title,
        "tenure_type": tenure,
        "property_type": specs.get("Objektart"),
        "postcode": postcode,
        "city_or_district": city,
        "living_area_m2": living_area,
        "rooms": rooms,
        "total_price_eur": total_price,
        "net_rent_eur": net_rent,
        "operating_costs_eur": op_costs,
        "hwb_value": hwb,
        "fgee_value": fgee,
        "agency_name": ld_agency or specs.get("Anbieter") or specs.get("Firma"),
        "is_commission_free": commission_free,
        "description": ld_desc or specs.get("Objektbeschreibung", ""),
        "attributes_json": json.dumps(specs, ensure_ascii=False),
        "raw_state_json": json.dumps(embedded, ensure_ascii=False) if embedded else None,
    }


# ---------------------------------------------------------------------------
# 5. ASYNC CRAWLER (curl_cffi + Checkpoint Resume)
# ---------------------------------------------------------------------------
class PageNotFoundError(Exception):
    pass


class DerStandardScraper:
    def __init__(
        self,
        conn: sqlite3.Connection,
        concurrency: int = 3,
        delay_sec: float = 0.6,
        refresh_prices: bool = False,
    ):
        self.conn = conn
        self.sem = asyncio.Semaphore(concurrency)
        self.session_lock = asyncio.Lock()
        self.delay_sec = delay_sec
        self.today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        self.cookies: dict[str, str] = {}
        self.user_agent: str = ""
        self.seen_details: set[str] = set()
        self.seen_groups: set[str] = set()

        if not refresh_prices:
            self.seen_details = {
                r[0] for r in conn.execute("SELECT listing_id FROM listings").fetchall()
            }
            if self.seen_details:
                print(
                    f"[RESUME] Skipping {len(self.seen_details)} already-saved listings "
                    f"(pass --refresh-prices to re-check prices)."
                )

    async def refresh_session(self):
        async with self.session_lock:
            cookies, ua, passed = await mint_browser_session(headless=True)
            if not passed:
                print("[SESSION] Headless check did not render listings; retrying with visible window...")
                cookies, ua, _ = await mint_browser_session(headless=False)
            self.cookies = cookies
            self.user_agent = ua

    async def fetch(self, session: AsyncSession, url: str) -> str:
        for _ in range(3):
            async with self.sem:
                await asyncio.sleep(self.delay_sec)
                resp = await session.get(
                    url,
                    cookies=self.cookies,
                    headers={
                        "User-Agent": self.user_agent,
                        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                        "Accept-Language": "de-AT,de;q=0.9,en;q=0.8",
                    },
                    allow_redirects=True,
                    timeout=25,
                )
                html = resp.text

            if resp.status_code == 404:
                raise PageNotFoundError(url)

            if is_waf_challenge(resp.status_code, html):
                print(f"[SESSION EXPIRED] Refreshing browser cookies on {url}...")
                await self.refresh_session()
                continue

            if resp.status_code >= 400:
                raise RuntimeError(f"HTTP {resp.status_code} for {url}")

            return html

        raise RuntimeError(f"Could not fetch {url} after 3 attempts.")

    def save_listing(self, data: dict):
        now = datetime.now(timezone.utc).isoformat()
        self.conn.execute(
            """
            INSERT INTO listings (
                listing_id, group_id, partition_source, url, title, page_title,
                tenure_type, property_type, postcode, city_or_district,
                living_area_m2, rooms, hwb_value, fgee_value, agency_name,
                is_commission_free, description, attributes_json, raw_state_json,
                first_seen_at, last_seen_at
            ) VALUES (
                :listing_id, :group_id, :partition_source, :url, :title, :page_title,
                :tenure_type, :property_type, :postcode, :city_or_district,
                :living_area_m2, :rooms, :hwb_value, :fgee_value, :agency_name,
                :is_commission_free, :description, :attributes_json, :raw_state_json,
                :now, :now
            )
            ON CONFLICT(listing_id) DO UPDATE SET
                last_seen_at = :now,
                group_id = COALESCE(excluded.group_id, listings.group_id),
                partition_source = COALESCE(excluded.partition_source, listings.partition_source),
                title = COALESCE(excluded.title, listings.title),
                page_title = COALESCE(excluded.page_title, listings.page_title),
                living_area_m2 = COALESCE(excluded.living_area_m2, listings.living_area_m2),
                rooms = COALESCE(excluded.rooms, listings.rooms),
                description = CASE WHEN excluded.description != '' THEN excluded.description ELSE listings.description END,
                attributes_json = excluded.attributes_json,
                raw_state_json = COALESCE(excluded.raw_state_json, listings.raw_state_json);
            """,
            {**data, "now": now},
        )
        if data["total_price_eur"] is not None or data["net_rent_eur"] is not None:
            self.conn.execute(
                """
                INSERT OR IGNORE INTO price_history
                (listing_id, scraped_at, total_price_eur, net_rent_eur, operating_costs_eur)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    data["listing_id"],
                    now,
                    data["total_price_eur"],
                    data["net_rent_eur"],
                    data["operating_costs_eur"],
                ),
            )
        self.conn.commit()

    async def process_detail(
        self,
        session: AsyncSession,
        detail_id: str,
        group_id: str | None = None,
        partition_source: str | None = None,
    ):
        if detail_id in self.seen_details:
            return
        self.seen_details.add(detail_id)
        url = f"{BASE_URL}/detail/{detail_id}"
        try:
            html = await self.fetch(session, url)
            parsed = parse_detail_html(
                detail_id, url, html, group_id=group_id, partition_source=partition_source
            )
            self.save_listing(parsed)
            title_snip = (parsed["title"] or "")[:42]
            print(
                f"[SAVED] /detail/{detail_id} | {parsed['postcode'] or '----'} "
                f"| {parsed['living_area_m2'] or '?'} m² | € {parsed['total_price_eur']} | {title_snip}"
            )
        except PageNotFoundError:
            print(f"[GONE 404] /detail/{detail_id}")
        except Exception as exc:
            print(f"[ERROR] /detail/{detail_id}: {exc}")

    async def process_group(
        self, session: AsyncSession, group_id: str, partition_source: str | None = None
    ):
        if group_id in self.seen_groups:
            return
        self.seen_groups.add(group_id)
        url = f"{BASE_URL}/gruppe/{group_id}"
        now = datetime.now(timezone.utc).isoformat()
        try:
            html = await self.fetch(session, url)
            soup = BeautifulSoup(html, "lxml")
            title = soup.find("h1").get_text(" ", strip=True) if soup.find("h1") else None
            unit_ids = set(re.findall(r"\\?/detail\\?/(\d+)", html))

            self.conn.execute(
                """
                INSERT INTO projects (group_id, title, url, unit_count, first_seen_at, last_seen_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(group_id) DO UPDATE SET
                    last_seen_at = excluded.last_seen_at,
                    unit_count = excluded.unit_count
                """,
                (group_id, title, url, len(unit_ids), now, now),
            )
            self.conn.commit()

            print(f"[GROUP] /gruppe/{group_id} -> {len(unit_ids)} units")
            await asyncio.gather(
                *(
                    self.process_detail(
                        session, uid, group_id=group_id, partition_source=partition_source
                    )
                    for uid in unit_ids
                )
            )
        except Exception as exc:
            print(f"[ERROR] /gruppe/{group_id}: {exc}")

    async def crawl_partition(self, session: AsyncSession, path: str, max_pages: int = 660):
        already_done = self.conn.execute(
            "SELECT 1 FROM crawl_progress WHERE partition_path = ? AND crawl_date = ?",
            (path, self.today),
        ).fetchone()
        if already_done:
            print(f"[SKIP] {path} already completed today ({self.today})")
            return

        page_seen_in_partition: set[str] = set()
        pages_crawled = 0

        for page in range(1, max_pages + 1):
            url = f"{BASE_URL}{path}?page={page}"
            try:
                html = await self.fetch(session, url)
            except PageNotFoundError:
                print(f"[DONE] {path} reached end at page {page - 1}")
                break
            except Exception as exc:
                print(f"[ABORT] {url} -> {exc}")
                return

            detail_ids = set(re.findall(r"\\?/detail\\?/(\d+)", html))
            group_ids = set(re.findall(r"\\?/gruppe\\?/(\d+)", html))

            if page == 1 and not detail_ids and not group_ids:
                print(f"[EMPTY] 0 listings in {path}")
                break

            unseen_here = (detail_ids | group_ids) - page_seen_in_partition
            if not unseen_here:
                print(f"[DONE] {path} no new items on page {page}")
                break

            page_seen_in_partition.update(detail_ids | group_ids)
            pages_crawled = page

            new_details = detail_ids - self.seen_details
            new_groups = group_ids - self.seen_groups
            print(
                f"[PAGE {page}] {path} -> {len(detail_ids)} details, "
                f"{len(group_ids)} projects ({len(new_details)} new)"
            )

            await asyncio.gather(
                *(self.process_detail(session, did, partition_source=path) for did in new_details),
                *(self.process_group(session, gid, partition_source=path) for gid in new_groups),
            )

        self.conn.execute(
            "INSERT OR REPLACE INTO crawl_progress VALUES (?, ?, ?, ?)",
            (path, self.today, pages_crawled, datetime.now(timezone.utc).isoformat()),
        )
        self.conn.commit()

    async def run(self, partitions: list[str]):
        await self.refresh_session()
        async with AsyncSession(impersonate="chrome") as session:
            for partition in partitions:
                print(f"\n=== Crawling partition: {partition} ===")
                await self.crawl_partition(session, partition)


def build_partitions(scope: str) -> list[str]:
    if scope == "test":
        return ["/suche/wien-leopoldstadt/mieten-wohnung"]
    if scope == "vienna-rent-flats":
        return [f"/suche/{d}/mieten-wohnung" for d in VIENNA_DISTRICTS]
    if scope == "vienna":
        return [
            f"/suche/{d}/{t}-{p}"
            for d in VIENNA_DISTRICTS
            for t in TENURE_TYPES
            for p in PROPERTY_TYPES
        ]
    vienna = [
        f"/suche/{d}/{t}-{p}"
        for d in VIENNA_DISTRICTS
        for t in TENURE_TYPES
        for p in PROPERTY_TYPES
    ]
    states = [
        f"/suche/{s}/{t}-{p}"
        for s in OTHER_STATES
        for t in TENURE_TYPES
        for p in PROPERTY_TYPES
    ]
    return vienna + states


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Der Standard Immobilien Scraper")
    parser.add_argument(
        "--scope",
        choices=["test", "vienna-rent-flats", "vienna", "austria"],
        default="vienna-rent-flats",
        help="Regional partition scope (default: vienna-rent-flats)",
    )
    parser.add_argument("--concurrency", type=int, default=3)
    parser.add_argument("--delay", type=float, default=0.6)
    parser.add_argument("--refresh-prices", action="store_true")
    args = parser.parse_args()

    db_conn = init_db()
    scraper = DerStandardScraper(
        db_conn,
        concurrency=args.concurrency,
        delay_sec=args.delay,
        refresh_prices=args.refresh_prices,
    )
    asyncio.run(scraper.run(build_partitions(args.scope)))