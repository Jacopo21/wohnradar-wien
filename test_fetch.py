"""Run: python test_fetch.py  (checks gone-tracking guards)"""
import sqlite3

import fetch


def row(i, group=None):
    return dict(source="willhaben", source_id=str(i), tenure="rent", title="t", price_eur=1000.0, area_m2=50.0,
                rooms=2.0, postcode="1010", district=None, street=None, lat=None, lon=None, seller_type="private",
                seller_name=None, published_at=None, url="u", group_id=group, raw_json=None)


def run(conn, ts, ids, ok=True, groups=()):
    for i in ids:
        fetch.save(conn, row(i), ts)
    for i in groups:
        fetch.save(conn, row(i, group="g"), ts)
    return fetch.record_run(conn, "willhaben", "rent", ts, len(ids) + len(groups), ok)


def gone(conn):
    return {r[0] for r in conn.execute("SELECT source_id FROM ads WHERE gone_at IS NOT NULL")}


conn = sqlite3.connect(":memory:")
conn.executescript(fetch.SCHEMA)
fetch.migrate(conn)
assert run(conn, "2026-01-01T00:00:00", range(100), groups=[900])
assert run(conn, "2026-01-02T00:00:00", range(5, 100))           # 0-4 and group child 900 vanish
assert gone(conn) == {str(i) for i in range(5)}, "groups never marked gone, others are"
assert not run(conn, "2026-01-03T00:00:00", range(10, 20))       # only 10 of 90 seen: partial, marks nothing
assert gone(conn) == {str(i) for i in range(5)}
assert not run(conn, "2026-01-04T00:00:00", range(10, 100), ok=False)   # aborted page: marks nothing
assert run(conn, "2026-01-05T00:00:00", range(3, 100))           # 3,4 relisted: reactivated
assert gone(conn) == {"0", "1", "2"}
print("ok")
