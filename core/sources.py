"""Shipped job sources: (name, fetch_fn) pairs.

Each fetch_fn follows the shared contract:
    fetch_fn(keyword, session=None, max_pages=3) -> list of job dicts
with keys title, company, link, source, location (str or None),
posted_date (str ISO date or None).

- linkedin: guest search, HTTP 200 + real cards. Rate-limits rapid
  repeats (429) — the fetcher paces pages and keeps partial results.
- wuzzuf: search cards verified from real HTML. Plain requests from
  datacenter egress (including GitHub Actions) return HTTP 403, so
  this source currently fails each run. Its failure alert is
  silenced (known block — see SILENCED_FAILURE_ALERT_SOURCES in
  main.py); wuzzuf-sitemap below is the safety net. See
  core/wuzzuf.py.
- tanqeeb (egypt.tanqeeb.com): HTTP 200, 20 cards/page, most_recent
  ordering; cards carry data-* fields. Aggregator: its cards mix
  Wuzzuf/Naukrigulf/Bayt/LinkedIn — cross-source dedup must match on
  normalised title + company, never link alone. It also returns
  HTTP 403 from GitHub Actions egress, so its failure alert is
  silenced like Wuzzuf search's (known block); failures are still
  logged and never read as "no jobs".
- radarak (radarak.online/data/jobs.json): public static JSON,
  ~2.6 MB, regenerated daily; filtered client-side (Egypt + title
  substring). Thin IT-support coverage but real, with links to the
  employer's original posting. Downloaded once per run (module
  cache) — the file is daily, not hourly.
- wuzzuf-sitemap (core/wuzzuf_sitemap.py): the sitemap inventory as
  a daily safety net for the blocked Wuzzuf search. Slug titles
  only, no company/location/date, ~24h lag; new jobs only by
  URL-set diff vs wuzzuf_sitemap_snapshot.json (seeded on the first
  run, never alerting on the seed). Cannot serve the 1-hour window.

Checked and not shipped (no plain unauthenticated path): Naukrigulf
(no body returned, JS-rendered), Indeed / Bayt / Referso (HTTP 403),
Apply Edge (no IT-support role in its taxonomy), Facebook job pages
and Google Alerts (login required). Wuzzuf and Tanqeeb have no
usable RSS/API feed. Forasna, Wzayef, Wazaayf, 5Tawzeef and
Wastetak are unproven for hour-fresh keyword search. A source ships
only when it can be fetched reliably.
"""
from core import linkedin_jobs, radarak, tanqeeb, wuzzuf, wuzzuf_sitemap

SOURCES = [
    ("linkedin", linkedin_jobs.fetch_jobs),
    ("wuzzuf", wuzzuf.fetch_jobs),
    ("tanqeeb", tanqeeb.fetch_jobs),
    ("radarak", radarak.fetch_jobs),
    # Wuzzuf sitemap (see core/wuzzuf_sitemap.py): daily safety net
    # for the Wuzzuf search source, which 403s from GitHub Actions
    # egress. Whole-file inventory, ~1.5 MB once per run via the
    # adapter cache; titles from slugs only (no company/location/
    # date), ~24h lag, new jobs found ONLY by URL-set diff vs the
    # snapshot — it can never serve the 1-hour window. The search
    # source stays registered above as-is; its known 403 failure
    # is logged each run but raises no Telegram alert.
    ("wuzzuf-sitemap", wuzzuf_sitemap.fetch_jobs),
]
