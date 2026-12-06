"""Clean `ads` (willhaben + derstandard) and find duplicates inside and across sources.

Creates `ads_clean` (every ad + cluster_id, is_canonical, is_outlier) and view `ads_unique`
(one canonical, non-outlier row per physical flat), then prints a duplicate report.
Usage: python dedupe.py [--csv out.csv]
"""
import argparse
import re
import sqlite3
from difflib import SequenceMatcher
from pathlib import Path

import pandas as pd

DB_PATH = Path(__file__).resolve().parent / "immo.sqlite"

AREA_TOL_M2 = 1.0      # same flat reports area within 1 m² (or 2%) on both sites
AREA_TOL_PCT = 0.02
PRICE_TOL = 0.005      # and price within 0.5% (syndicated ads carry the identical price)
TITLE_SIM = 0.6
COORD_VETO_M = 3000    # willhaben coords are coarse: only used to veto, never to confirm

# €/m² sanity bounds (same as clean.py)
BOUNDS = {"rent": (4.0, 65.0), "buy": (1000.0, 35000.0)}
LEGAL_FORMS = re.compile(r"\b(gmbh|ges\.?m\.?b\.?h\.?|kg|og|ag|e\.?u\.?|co|immobilien|immobilienmakler|"
                         r"vermittlung|treuhand|&|und)\b|[^\w ]", re.I)


def norm_seller(name):
    if not isinstance(name, str) or not name:   # None or NaN (pandas 3)
        return None
    s = re.sub(r"\s+", " ", LEGAL_FORMS.sub(" ", name.lower())).strip()
    return s or None


def norm_title(t):
    return re.sub(r"[^\w ]", "", (t or "").lower()).strip()


def meters(a, b):
    from math import asin, cos, radians, sin, sqrt
    la1, lo1, la2, lo2 = map(radians, (a[0], a[1], b[0], b[1]))
    h = sin((la2 - la1) / 2) ** 2 + cos(la1) * cos(la2) * sin((lo2 - lo1) / 2) ** 2
    return 12742000 * asin(sqrt(h))


class UnionFind:
    def __init__(self):
        self.p = {}

    def find(self, x):
        self.p.setdefault(x, x)
        while self.p[x] != x:
            self.p[x] = self.p[self.p[x]]
            x = self.p[x]
        return x

    def union(self, a, b):
        self.p[self.find(a)] = self.find(b)


def is_same_flat(a, b) -> bool:
    if pd.notna(a.rooms) and pd.notna(b.rooms) and a.rooms != b.rooms:
        return False
    if abs(a.price_eur - b.price_eur) > PRICE_TOL * max(a.price_eur, b.price_eur):
        return False
    if pd.notna(a.lat) and pd.notna(b.lat) and meters((a.lat, a.lon), (b.lat, b.lon)) > COORD_VETO_M:
        return False
    if pd.notna(a.seller_n) and a.seller_n == b.seller_n:
        return True
    return SequenceMatcher(None, a.title_n, b.title_n).ratio() >= TITLE_SIM


def cluster(df: pd.DataFrame) -> dict:
    """Return {row index: cluster root}. Candidates: same tenure+postcode, area within tolerance."""
    uf = UnionFind()
    for _, block in df[df.price_eur.notna() & df.area_m2.notna()].groupby(["tenure", "postcode"]):
        rows = list(block.sort_values("area_m2").itertuples())
        for i, a in enumerate(rows):
            for b in rows[i + 1:]:
                if b.area_m2 - a.area_m2 > max(AREA_TOL_M2, AREA_TOL_PCT * a.area_m2):
                    break  # sorted by area: nothing further can match
                if (a.source, a.source_id) != (b.source, b.source_id) and is_same_flat(a, b):
                    uf.union(a.Index, b.Index)
    return {i: uf.find(i) for i in uf.p}


def build(conn: sqlite3.Connection) -> pd.DataFrame:
    df = pd.read_sql_query("SELECT * FROM ads", conn)
    df["price_eur"] = pd.to_numeric(df["price_eur"])
    df["seller_n"] = df.seller_name.map(norm_seller)
    df["title_n"] = df.title.map(norm_title)

    # outliers
    reasons = []
    for r in df.itertuples():
        why = []
        if pd.isna(r.area_m2) or not 12 <= r.area_m2 <= 600:
            why.append("invalid_area")
        if pd.isna(r.price_eur):
            why.append("missing_price")
        elif not pd.isna(r.area_m2) and r.area_m2 >= 12:
            lo, hi = BOUNDS[r.tenure]
            if not lo <= r.price_eur / r.area_m2 <= hi:
                why.append("extreme_price_m2")
        reasons.append(",".join(why) or None)
    df["outlier_reason"] = reasons
    df["is_outlier"] = df.outlier_reason.notna().astype(int)
    df["eur_per_m2"] = (df.price_eur / df.area_m2).round(2)

    # clusters (outliers excluded so junk can't glue real flats together)
    roots = cluster(df[df.is_outlier == 0])
    df["cluster_id"] = [f"c{roots[i]}" if i in roots else f"s{i}" for i in df.index]
    g = df.groupby("cluster_id")
    df["cluster_size"] = g.source_id.transform("size")
    df["cluster_sources"] = g.source.transform("nunique")

    # canonical rows: one flat may be listed k times on the busiest site (twin units / relists), so keep
    # that site's k best rows (prefer willhaben: has coordinates), drop the other site's copies.
    df["completeness"] = df[["street", "lat", "seller_name", "rooms", "published_at"]].notna().sum(axis=1)

    # a flat is available while any of its ads is; its life spans all ads of the cluster (relists included)
    df["is_active"] = df.gone_at.isna().astype(int)
    g = df.groupby("cluster_id")
    df["cluster_active"] = g.is_active.transform("max")
    df["cluster_first_seen"] = g.first_seen_at.transform("min")
    df["cluster_gone_at"] = df.gone_at.where(df.cluster_active == 0).groupby(df.cluster_id).transform("max")

    # canonical rows come from live ads when the flat is live, else from the gone ones
    cand = df[df.is_active == df.cluster_active]
    per_src = cand.groupby(["cluster_id", "source"]).size().rename("n").reset_index()
    per_src["pref"] = (per_src.source == "willhaben").astype(int)
    keep_src = per_src.sort_values(["n", "pref"], ascending=False).drop_duplicates("cluster_id")
    keep_src = dict(zip(keep_src.cluster_id, keep_src.source))
    df["_keep"] = (df.cluster_id.map(keep_src) == df.source) & (df.is_active == df.cluster_active)
    df["is_canonical"] = df._keep.astype(int)
    return df.drop(columns=["seller_n", "title_n", "_keep"])


def report(df: pd.DataFrame, conn: sqlite3.Connection):
    ok = df[df.is_outlier == 0]
    print("\n=== ADS PER SOURCE ===")
    print(df.groupby(["source", "tenure"]).agg(
        ads=("source_id", "size"), outliers=("is_outlier", "sum"),
        private=("seller_type", lambda s: (s == "private").sum())).to_string())

    multi = ok[ok.cluster_size > 1]
    print("\n=== DUPLICATE CLUSTERS (non-outlier ads) ===")
    kinds = multi.groupby("cluster_id").agg(n=("source_id", "size"), srcs=("source", "nunique"),
                                            tenure=("tenure", "first"))
    kinds["kind"] = kinds.srcs.map({1: "same_source (relist/twin unit)"}).fillna("cross_source")
    print(kinds.groupby(["tenure", "kind"]).agg(clusters=("n", "size"), ads=("n", "sum")).to_string())
    n_unique = int(ok.is_canonical.sum())
    print(f"ads {len(ok)} -> unique flats {n_unique} (removed {len(ok) - n_unique} duplicates); "
          f"{int(((ok.is_canonical == 1) & (ok.cluster_active == 0)).sum())} of them no longer available")

    cross = ok[ok.cluster_sources > 1]
    if len(cross):
        print("\n=== CROSS-SITE OVERLAP: share of each site's unique flats also on the other ===")
        for t in ("rent", "buy"):
            c = cross[cross.tenure == t]
            for s in ("willhaben", "derstandard"):
                total = ok[(ok.tenure == t) & (ok.source == s)].cluster_id.nunique()  # clusters = flats
                both = c[c.source == s].cluster_id.nunique()
                print(f"  {t:4s} {s:12s}: {both}/{total} = {100 * both / max(total, 1):.1f}%")
        # sanity check of the price tolerance: are both sites quoting the same price basis?
        piv = cross.pivot_table(index="cluster_id", columns="source", values="price_eur", aggfunc="median")
        piv = piv.dropna()
        if len(piv):
            ratio = (piv["willhaben"] / piv["derstandard"])
            print(f"  price ratio willhaben/derstandard on matched flats: median {ratio.median():.3f}, "
                  f"p5 {ratio.quantile(.05):.3f}, p95 {ratio.quantile(.95):.3f} (n={len(piv)})")

    print("\n=== MEDIAN €/m² BY TENURE (unique, non-outlier flats) ===")
    uniq = ok[(ok.is_canonical == 1) & (ok.cluster_active == 1)]
    print(uniq.groupby(["tenure", "seller_type"]).agg(
        n=("source_id", "size"), median_eur_m2=("eur_per_m2", "median"),
        median_area=("area_m2", "median")).round(1).to_string())


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", type=Path, default=DB_PATH)
    ap.add_argument("--csv", type=Path, default=None)
    a = ap.parse_args()

    conn = sqlite3.connect(a.db)
    df = build(conn)
    df.to_sql("ads_clean", conn, if_exists="replace", index=False)
    conn.executescript(
        """DROP VIEW IF EXISTS ads_unique;
           CREATE VIEW ads_unique AS SELECT * FROM ads_clean WHERE is_canonical = 1 AND is_outlier = 0;
           CREATE INDEX IF NOT EXISTS idx_ads_clean_cluster ON ads_clean(cluster_id);"""
    )
    conn.commit()
    report(df, conn)
    if a.csv:
        pd.read_sql_query("SELECT * FROM ads_unique", conn).drop(columns=["raw_json"]).to_csv(a.csv, index=False)
        print(f"\n[EXPORT] {a.csv}")


if __name__ == "__main__":
    main()
