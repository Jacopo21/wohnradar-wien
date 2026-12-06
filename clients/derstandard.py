"""Client for immobilien.derstandard.at (Vienna apartments, rent/buy).

No public JSON API: the site is Next.js (App Router) and server-renders the
search results / listing as JSON inside `self.__next_f.push([1,"..."])` script
chunks (React Flight payload). We extract that JSON instead of scraping HTML.
"""
import json
import re
import time
from typing import Iterator, Optional

from curl_cffi import requests as cr  # Chrome TLS fingerprint; plain requests gets WAF 202

BASE = "https://immobilien.derstandard.at"
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")
DISTRICTS = {  # Bezirk number -> slug
    1: "innere-stadt", 2: "leopoldstadt", 3: "landstrasse", 4: "wieden",
    5: "margareten", 6: "mariahilf", 7: "neubau", 8: "josefstadt",
    9: "alsergrund", 10: "favoriten", 11: "simmering", 12: "meidling",
    13: "hietzing", 14: "penzing", 15: "rudolfsheim-fuenfhaus",
    16: "ottakring", 17: "hernals", 18: "waehring", 19: "doebling",
    20: "brigittenau", 21: "floridsdorf", 22: "donaustadt", 23: "liesing",
}
TENURE = {"rent": "mieten-wohnung", "mieten": "mieten-wohnung",
          "buy": "kaufen-wohnung", "kaufen": "kaufen-wohnung"}

session = cr.Session(impersonate="chrome")
session.headers.update({"Accept-Language": "de-AT,de;q=0.9,en;q=0.8"})
# If AWS WAF ever challenges you, paste the browser's `aws-waf-token` value here.
WAF_TOKEN: Optional[str] = None


def _get(url: str, **params):
    if params:
        url += "?" + "&".join(f"{k}={v}" for k, v in params.items())
    if WAF_TOKEN:
        session.headers["Cookie"] = f"aws-waf-token={WAF_TOKEN}"
    for attempt in range(3):
        r = session.get(url)
        if r.status_code in (202, 405):
            raise RuntimeError("AWS WAF challenge: set WAF_TOKEN from a real browser session (see README)")
        if r.status_code >= 500:
            time.sleep(1 + attempt); continue
        return r
    return r


def _flight(html: str) -> str:
    chunks = re.findall(r'self\.__next_f\.push\(\[1,"(.*?)"\]\)</script>', html, re.S)
    return "".join(json.loads('"' + c + '"') for c in chunks)


def _decode_at(text: str, marker: str, offset: int = 0):
    i = text.find(marker)
    if i < 0:
        return None
    obj, _ = json.JSONDecoder().raw_decode(text[i + offset:])
    return obj


def _slug(district) -> str:
    if isinstance(district, int) or str(district).isdigit():
        return "wien-" + DISTRICTS[int(district)]
    d = str(district)
    return d if d.startswith("wien-") else "wien-" + d


def search(district, tenure: str = "rent", page: int = 1) -> dict:
    """One search page. district: 1..23 or slug ('leopoldstadt'); tenure: rent|buy.

    Returns {entries, group_ids, groups, total, page, page_size, last_page, has_next}.
    Pages beyond the end yield HTTP 404 (rent) or an empty list (buy) -> empty result.
    """
    url = f"{BASE}/suche/{_slug(district)}/{TENURE[tenure]}"
    r = _get(url, **({"page": page} if page > 1 else {}))
    if r.status_code == 404:
        return dict(entries=[], listing_ids=[], group_ids=[], groups=[], total=0, page=page,
                    page_size=15, last_page=page - 1, has_next=False)
    if r.status_code != 200:
        raise RuntimeError(f'HTTP {r.status_code}')
    t = _flight(r.text)
    props = _decode_at(t, '{"entries":[')
    groups = _decode_at(t, '"propertyGroups":[', len('"propertyGroups":')) or []
    entries = props["entries"] if props else []
    total = props["totalEntries"] if props else 0
    last = max(1, -(-total // 15))
    return dict(entries=entries, listing_ids=[e["id"] for e in entries],
                group_ids=[g["id"] for g in groups], groups=groups, total=total,
                page=page, page_size=15, last_page=last, has_next=page < last and bool(entries))


def iter_search(district, tenure: str = "rent", delay: float = 0.5) -> Iterator[dict]:
    """Yield every search page until the last one."""
    page = 1
    while True:
        res = search(district, tenure, page)
        yield res
        if not res["has_next"]:
            return
        page += 1
        time.sleep(delay)


def all_ids(district, tenure: str = "rent") -> dict:
    ids, gids = [], []
    for res in iter_search(district, tenure):
        ids += [i for i in res["listing_ids"] if i not in ids]
        gids += [i for i in res["group_ids"] if i not in gids]
    return {"listing_ids": ids, "group_ids": gids}


def detail(listing_id) -> dict:
    """Full listing: raw `entry` dict plus a flattened `summary`."""
    r = _get(f"{BASE}/detail/{listing_id}")
    if r.status_code != 200:
        raise RuntimeError(f'HTTP {r.status_code}')
    t = _flight(r.text)
    entry = None
    m = re.search(r'\{"__typename":"PropertyEntryResponse"[^\n]{0,200}?', t)
    for m in re.finditer(r'\{"__typename":"PropertyEntryResponse"', t):
        try:
            o, _ = json.JSONDecoder().raw_decode(t[m.start():])
        except Exception:
            continue
        if o.get("id") == str(listing_id) and "metaData" in o and "description" in o:
            entry = o
            break
    if entry is None:
        raise LookupError(f"listing {listing_id} not found in page")
    p = entry["property"]
    areas = {a["kind"]: a["value"] for a in p["areas"]["details"]}
    costs = {c["kind"]: (c["gross"] if c["gross"] is not None else c["net"]) for c in p["costs"]["details"]}
    loc = p["location"]
    adv = entry["advertiser"]
    summary = {
        "id": entry["id"], "title": entry["title"],
        "tenure": entry["availability"]["tenureOption"],
        "price": p["costs"]["main"]["value"], "price_kind": p["costs"]["main"]["kind"],
        "price_type": p["costs"]["main"]["type"], "costs": costs,
        "wohnflaeche": areas.get("LIVING_SPACE"), "zimmer": areas.get("ROOM_COUNT"), "areas": areas,
        "address": {k: loc.get(k) for k in ("street", "zipCode", "city", "district", "state")},
        "coordinates": loc.get("coordinates"),  # often null (address hidden)
        "seller": {"company": (adv.get("company") or {}).get("name"),
                   "website": (adv.get("company") or {}).get("website"),
                   "contact": adv.get("contactPerson")},
        "published_at": entry["metaData"]["publishedAt"],
        "updated_at": entry["metaData"].get("updatedAt"),
        "available": entry["availability"].get("availabilityText"),
        "amenities": p.get("amenities"), "url": f"{BASE}/detail/{entry['id']}",
    }
    return {"summary": summary, "entry": entry}


if __name__ == "__main__":
    res = search("leopoldstadt", "rent", 1)
    print(f"total={res['total']} last_page={res['last_page']} ids={res['listing_ids']} groups={res['group_ids']}")
    ids = all_ids(2, "rent")
    print("all rent Leopoldstadt:", len(ids["listing_ids"]), "ids")
    s = detail(res["listing_ids"][0])["summary"]
    print(json.dumps(s, indent=2, ensure_ascii=False)[:2500])
    g = search("donaustadt", "buy", 1)
    print("donaustadt buy groups:", g["group_ids"])
