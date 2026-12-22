"""LinkedIn guest job search (Egypt, geoId 106155005).

Verified against the real guest search page
(keywords="IT Support", location=Egypt, f_TPR=r86400):
- HTTP 200 with plain unauthenticated requests; 52 cards on page 1.
- Card: div.base-search-card; title h3.base-search-card__title;
  company h4.base-search-card__subtitle (nested <a>); link
  a.base-card__full-link -> https://eg.linkedin.com/jobs/view/<slug>-<id>
  (the search itself returns eg.linkedin.com links).
- Location: span.job-search-card__location ("Alexandria, Alexandria, Egypt").
- Posted date: <time class="job-search-card__listdate[-new]"
  datetime="2026-12-07"> (ISO date attribute).
- Rate limit is real: a rapid repeat request for page 2 returned 429
  with a JS-challenge page (see tests/fixtures/linkedin_429.html), so
  pagination is gentle (PAGE_DELAY between pages) and a failed later
  page keeps the jobs already collected instead of losing the keyword.

Fetch window: r3600 (1 hour) by default — intentional design:
catch jobs fresh as soon as posted; the hourly
cron plus 1-hour window is the freshness mechanism, NOT a bug. Missed
or delayed runs are covered by BACKFILL, not by widening the default:
the caller (main.py) passes the smallest f_TPR bucket covering the
gap since the last successful run — r3600 (gap <= ~70 min), r86400
(gap up to ~25h), r604800 (larger gap) — because the GitHub cron
schedule is correct but its EXECUTION jitters (+10/+15/+30 min,
occasionally skipped for 2-3 hours). The mechanism is verified
live (r3600 -> 6 jobs vs r86400 -> 168 jobs on the same kind of
query; r604800 returns jobs too). Dedup suppresses repeats, so
widening is safe.
"""
import logging
import time

from bs4 import BeautifulSoup

from core.fetch import FetchError, fetch_html, get_session

logger = logging.getLogger(__name__)

BASE = "https://www.linkedin.com/jobs/search/"
GEO_ID_EGYPT = "106155005"
PAGE_SIZE = 25  # LinkedIn guest search page size (start=0, 25, 50, ...)
MAX_PAGES_DEFAULT = 3
PAGE_DELAY = 2.0  # seconds between pages; LinkedIn 429s rapid repeats


def parse_jobs(html):
    """Parse job cards from a LinkedIn guest-search page. Pure function.

    Returns job dicts with the shared contract keys. A card missing its
    title or link is skipped (logged); location/posted_date are None
    when the markup does not carry them.
    """
    soup = BeautifulSoup(html, "html.parser")
    jobs = []
    for card in soup.select("div.base-search-card"):
        try:
            title_tag = card.select_one(".base-search-card__title")
            company_tag = card.select_one(".base-search-card__subtitle")
            link_tag = card.select_one("a.base-card__full-link")
            if not title_tag or not link_tag:
                continue
            link = link_tag.get("href", "").split("?")[0].strip()
            if not link:
                continue
            location_tag = card.select_one(".job-search-card__location")
            time_tag = card.select_one("time")
            jobs.append({
                "title": title_tag.get_text(" ", strip=True),
                "company": (company_tag.get_text(" ", strip=True)
                            if company_tag else None),
                "link": link,
                "source": "linkedin",
                "location": (location_tag.get_text(" ", strip=True)
                             if location_tag else None),
                # <time datetime="YYYY-MM-DD"> is already ISO.
                "posted_date": (time_tag.get("datetime")
                                if time_tag and time_tag.get("datetime")
                                else None),
            })
        except Exception:  # per-card: one bad card must not kill the page (H5)
            logger.exception("LinkedIn: failed to parse a job card")
            continue
    return jobs


def fetch_jobs(keyword, session=None, max_pages=MAX_PAGES_DEFAULT,
               page_delay=PAGE_DELAY, window="r3600"):
    """Fetch jobs for one keyword, paginating via the start param.

    Returns jobs collected across pages (deduplicated by link). A failed
    page after the first keeps already-collected jobs and logs the
    failure; a failed FIRST page raises FetchError (like Tanqeeb) so
    the caller can tell "LinkedIn is blocked" from "no jobs today" —
    swallowing it and returning [] counted a blocked source as
    healthy, sent no alert, and advanced the backfill baseline
    .
    """
    own_session = session is None
    session = session or get_session()
    jobs = []
    seen_links = set()
    try:
        for page in range(max_pages):
            params = {
                "keywords": keyword,
                "location": "Egypt",
                "geoId": GEO_ID_EGYPT,
                "f_TPR": window,
                "sortBy": "DD",
                "start": page * PAGE_SIZE,
            }
            try:
                html = fetch_html(session, BASE, params=params)
            except FetchError as exc:
                logger.warning(
                    "LinkedIn: page %d for %r failed (%s); keeping %d jobs",
                    page, keyword, exc, len(jobs))
                if page == 0:
                    raise
                break
            page_jobs = parse_jobs(html)
            logger.info("LinkedIn: %r page %d -> %d jobs",
                        keyword, page, len(page_jobs))
            new_jobs = [j for j in page_jobs if j["link"] not in seen_links]
            if not new_jobs:
                break  # empty page, or only repeats: nothing more to gain
            seen_links.update(j["link"] for j in new_jobs)
            jobs.extend(new_jobs)
            if page + 1 < max_pages:
                time.sleep(page_delay)
        return jobs
    finally:
        if own_session:
            session.close()
