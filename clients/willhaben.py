"""willhaben.at Vienna apartment client (rent / buy). Uses the __NEXT_DATA__ JSON embedded in pages."""
import json, re
from typing import Any, Dict, Iterator, List, Optional
from curl_cffi import requests as cr

BASE = "https://www.willhaben.at"
PATHS = {
    "rent": "/iad/immobilien/mietwohnungen/wien",
    "buy": "/iad/immobilien/eigentumswohnung/wien",
}
MAX_ROWS = 200  # server cap
_s = cr.Session(impersonate="chrome")
_RE = re.compile(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', re.S)


def _get(url: str, params=None) -> Dict[str, Any]:
    for attempt in range(3):
        r = _s.get(url, params=params, timeout=30, allow_redirects=True)
        if r.status_code == 200:
            m = _RE.search(r.text)
            if m:
                return json.loads(m.group(1))["props"]["pageProps"]
        elif r.status_code not in (429, 403, 500, 502, 503):
            r.raise_for_status()
    raise RuntimeError(f"failed to fetch {url}: {r.status_code}")


def attrs(ad: Dict[str, Any]) -> Dict[str, Any]:
    """Flatten attribute list: single values -> str, multiple -> list (first occurrence wins)."""
    out: Dict[str, Any] = {}
    for a in ad.get("attributes", {}).get("attribute", []):
        v = a["values"]
        out.setdefault(a["name"], v[0] if len(v) == 1 else v)
    return out


def _num(x) -> Optional[float]:
    try:
        return float(str(x).replace(",", "."))
    except (TypeError, ValueError):
        return None


def normalize(ad: Dict[str, Any]) -> Dict[str, Any]:
    a = attrs(ad)
    coords = a.get("COORDINATES")
    lat = lon = None
    if coords and "," in coords:
        lat, lon = (float(x) for x in coords.split(","))
    location = a.get("LOCATION", "")
    parts = [p.strip() for p in location.split(",")]
    district = ", ".join(parts[1:]) if len(parts) > 1 else location
    private = a.get("ISPRIVATE") == "1"
    return {
        "id": ad["id"],
        "title": a.get("HEADING") or ad.get("description"),
        "price": _num(a.get("PRICE")),
        "price_display": a.get("PRICE_FOR_DISPLAY"),
        "area_m2": _num(a.get("ESTATE_SIZE/LIVING_AREA") or a.get("ESTATE_SIZE")),
        "rooms": _num(a.get("NUMBER_OF_ROOMS")),
        "postcode": a.get("POSTCODE"),
        "district": district,
        "address": location,
        "latitude": lat, "longitude": lon,
        "seller_type": "private" if private else "agency/company",
        "seller_name": a.get("ORGNAME") or (None if private else (ad.get("advertiserInfo") or {}).get("label")),
        "published": a.get("PUBLISHED_String"),
        "url": BASE + "/iad/" + a["SEO_URL"] if a.get("SEO_URL") else f"{BASE}/iad/object?adId={ad['id']}",
    }


def search(tenure: str = "rent", page: int = 1, rows: int = MAX_ROWS) -> Dict[str, Any]:
    """One page. tenure: 'rent' | 'buy'. Returns {total, page, rows, listings}."""
    rows = min(rows, MAX_ROWS)
    pp = _get(BASE + PATHS[tenure], {"rows": rows, "page": page})["searchResult"]
    ads = pp["advertSummaryList"]["advertSummary"]
    return {"total": pp["rowsFound"], "page": page, "rows": rows,
            "listings": [normalize(a) for a in ads]}


def search_all(tenure: str = "rent", rows: int = MAX_ROWS, max_pages: Optional[int] = None) -> Iterator[Dict[str, Any]]:
    """Iterate all listings, paginating until the end (willhaben stops at ~page 5000/rows cap; see README)."""
    page, seen = 1, set()
    while max_pages is None or page <= max_pages:
        res = search(tenure, page, rows)
        new = [l for l in res["listings"] if l["id"] not in seen]
        if not res["listings"] or not new:
            return
        for l in new:
            seen.add(l["id"])
            yield l
        if page * res["rows"] >= res["total"]:
            return
        page += 1


def detail(listing_id) -> Dict[str, Any]:
    """Full detail: normalized fields + all raw attributes + seller/address blocks."""
    pp = _get(f"{BASE}/iad/object", {"adId": listing_id})["advertDetails"]
    a = attrs(pp)
    seller = pp.get("sellerProfileUserData") or {}
    return {
        "id": pp["id"], "uuid": pp.get("uuid"), "title": pp.get("description"),
        "published": pp.get("publishedDate"), "first_published": pp.get("firstPublishedDate"),
        "changed": pp.get("changedDate"),
        "seller_name": seller.get("name") or a.get("CONTACT/COMPANYNAME") or a.get("CONTACT/NAME"),
        "seller_private": seller.get("private"),
        "seller": seller, "address": pp.get("advertAddressDetails"),
        "attributes": a, "equipment": pp.get("equipmentList"),
        "seo_url": (pp.get("seoMetaData") or {}).get("canonicalUrl"),
    }


if __name__ == "__main__":
    for t in ("rent", "buy"):
        r = search(t, 1, 5)
        print(t, "total", r["total"])
        for l in r["listings"]:
            print(" ", l)
    d = detail(r["listings"][0]["id"])
    print(d["title"], d["seller_name"], len(d["attributes"]), "attrs")
    print(sum(1 for _ in search_all("rent", 200, max_pages=2)), "listings over 2 pages")
