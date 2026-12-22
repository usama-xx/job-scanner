"""Radarak job search (radarak.online — static JSON, no HTML scraping).

The site is a JS app whose data lives in a public static file:
https://radarak.online/data/jobs.json (~2.6 MB, a few thousand
jobs, regenerated daily). There is no keyword search endpoint —
the app filters client-side — so this fetcher downloads the file
and filters in Python: country must include "Egypt" AND the keyword
must appear in the title (case-insensitive substring, same
granularity the title matcher works at).

Record fields (verbatim from the file): id, t (title), c (company),
tr (track), r (role), s (seniority), w (workplace), i (industry),
l (location), co (countries), rg, p (posted date, ISO), u (original
posting URL — usually the employer's career page or LinkedIn),
k (keyword ids), by (provenance, e.g. "via Google for Jobs").

SIZE NOTE: jobs.json is ~2.6 MB, over fetch.py's 2 MB default cap,
so fetch_jobs passes max_bytes=4 MB explicitly. The cap is still
enforced while streaming, just higher for this one known static
file; jobs-more.json (8 MB, older jobs) is deliberately NOT fetched
— jobs.json alone covers recent posted dates, and the scanner cares
about fresh jobs. Freshness is daily, not hourly:
the file is regenerated once a day, so re-fetching it every hour
re-reads the same data; a later optimisation is ETag/Last-Modified
caching, not more frequent fetching.

Coverage for IT-support keywords is THIN (single-digit Egypt hits
per keyword in a typical daily file). It still ships: the hits are
real, and its links go to the employer's original posting, which
the other sources may surface later or not at all.
"""
import json
import logging

from core.fetch import FetchError, fetch_html, get_session

logger = logging.getLogger(__name__)

JOBS_URL = "https://radarak.online/data/jobs.json"
# jobs.json is ~2.6 MB; 4 MB leaves headroom
# for growth while still bounding the response (see fetch_html).
MAX_BYTES = 4 * 1024 * 1024

# Per-run cache: one hourly run is one process, and main.py calls
# fetch_jobs once per keyword — without this the 2.6 MB file would be
# downloaded 25 times per run. The cache lives only for the process
# lifetime, so each hourly run still fetches the fresh daily file.
# The cache holds the FAILURE too: a
# down/oversize/malformed file used to be re-downloaded once per
# keyword (~25 attempts per run, each with up to 4 retries x 15 s —
# enough to blow the 15-minute workflow timeout). A cached failure
# re-raises the same error without another download.
_JOBS_CACHE = {"data": None, "error": None}


def _load_jobs(session):
    """Download + parse jobs.json once per process; reuse afterwards.

    Raises FetchError on a failed download or on malformed JSON — a
    malformed file is a broken source, not a quiet day: returning
    [] would count it as a healthy zero-job
    source with no alert and an advanced backfill baseline.
    """
    if _JOBS_CACHE["error"] is not None:
        raise _JOBS_CACHE["error"]
    if _JOBS_CACHE["data"] is None:
        try:
            text = fetch_html(session, JOBS_URL, max_bytes=MAX_BYTES)
        except FetchError as exc:
            _JOBS_CACHE["error"] = exc
            raise
        try:
            _JOBS_CACHE["data"] = json.loads(text)
        except json.JSONDecodeError as exc:
            err = FetchError(
                f"Radarak: jobs.json is not valid JSON: {exc}", url=JOBS_URL)
            _JOBS_CACHE["error"] = err
            logger.error("Radarak: jobs.json is not valid JSON: %s", exc)
            raise err
    return _JOBS_CACHE["data"]


def parse_jobs(data, keyword):
    """Filter parsed Radarak JSON to Egypt jobs matching the keyword.

    Pure function. Keyword is a case-insensitive title substring.
    """
    keyword = (keyword or "").lower()
    jobs = []
    for record in data or []:
        try:
            if "Egypt" not in (record.get("co") or []):
                continue
            title = record.get("t") or ""
            if keyword and keyword not in title.lower():
                continue
            link = record.get("u") or ""
            if not link.startswith("https://"):
                continue
            posted = record.get("p") or None
            jobs.append({
                "title": title.strip(),
                "company": (record.get("c") or "").strip() or None,
                "link": link,
                "source": "radarak",
                "location": (record.get("l") or "").strip() or None,
                "posted_date": posted,
            })
        except Exception:  # per-record: one bad record must not kill the file
            logger.exception("Radarak: failed to parse a job record")
            continue
    return jobs


def fetch_jobs(keyword, session=None, max_pages=3):
    """Fetch Radarak's jobs.json and filter it for one keyword.

    Single static file — max_pages is accepted for the shared contract
    but there is only one page. Raises FetchError on any non-200
    status (an error page is never parsed as results) and on a
    malformed jobs.json (a broken source, not a quiet day).
    """
    own_session = session is None
    session = session or get_session()
    try:
        data = _load_jobs(session)
    finally:
        if own_session:
            session.close()
    jobs = parse_jobs(data, keyword)
    logger.info("Radarak: %r -> %d jobs", keyword, len(jobs))
    return jobs
