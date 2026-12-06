# Wohnradar Wien: willhaben + derstandard

```bash
python fetch.py          # both sites, rent + buy -> immo.sqlite (table ads, ad_prices); ~15 min
python dedupe.py         # -> ads_clean, view ads_unique, duplicate report
python export_site.py    # -> docs/data.json
python -m http.server -d docs   # preview at http://localhost:8000
```

Live: https://jacopo21.github.io/wohnradar-wien/ - rebuilt daily by `.github/workflows/daily.yml`.
State (slim SQLite) lives in the `state` release asset; `docs/data.json` is generated, not committed.
(`immo.sqlite` is git-ignored; only `docs/data.json` is published.)

- `clients/` were generated with [reverse-api-engineer](https://github.com/kalil0321/reverse-api-engineer)
  (willhaben: `__NEXT_DATA__` JSON; derstandard: embedded React Flight JSON), derstandard client switched to `curl_cffi`.
  If derstandard answers HTTP 202 (AWS WAF), `fetch.py` backs off and retries; see `clients/derstandard.py` for `WAF_TOKEN`.
- `scrape.py` / `clean.py` / `derstandard_immo.sqlite` are the older HTML pipeline, kept untouched.
