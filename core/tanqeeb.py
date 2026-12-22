"""Tanqeeb job search (egypt.tanqeeb.com/en/jobs/search, keywords=<keyword>).

Card structure verified from real live search HTML
(tests/fixtures/tanqeeb_search.html, keywords="IT Support", HTTP 200,
20 cards per page):
- One <article class="card-list-item"> per job. Fields live in data-*
  attributes on the article itself — data-job-name, data-job-company,
  data-job-location ("Egypt - Giza"), data-job-date ("27 September 2026"
  or a relative "Yesterday" / "21 hours ago"), data-job-url (relative,
  e.g. /jobs-in-egypt/all/jobs/021269155.html). Visible elements
  (h2.search-job-title a, .search-job-company-name a,
  .search-job-workplace-location, .search-job-date) are the fallback
  when a data attribute is missing.
- Pagination: /en/jobs/search/page/<n>?keywords=... — 144 pages for
  "IT Support". fetch_jobs walks pages until one returns no cards.
- Ordering: order_by=most_recent so the hourly scanner sees fresh
  jobs first (default relevance order buries new posts).
- The site answers plain unauthenticated GETs (HTTP 200 in ~2s).
  Occasional multi-minute stalls have been seen; a stalled fetch
  fails the source for that run, it is never read as "no jobs".

Tanqeeb is an AGGREGATOR: data-job-source on the fixture cards is
Wuzzuf (9), Naukri Gulf (3), Bayt (3), LinkedIn (2), Gulf Talnet (2),
Tanqeeb.com (1). The same job can therefore appear here AND on
another source with a different link, so cross-source dedup must
match on normalised title + company, never on link alone.
"""
import datetime
import logging
import re

from bs4 import BeautifulSoup

from core.fetch import fetch_html, get_session

logger = logging.getLogger(__name__)

BASE = "https://egypt.tanqeeb.com/en/jobs/search"
HOST = "https://egypt.tanqeeb.com"

_RELATIVE_RE = re.compile(
    r"(?P<n>\d+)\s+(?P<unit>minute|minutes|hour|hours|day|days|week|weeks|month|months)\s+ago",
    re.IGNORECASE,
)
_WORKPLACE_PREFIX_RE = re.compile(r"^(On-site|Remote|Hybrid)\s+-\s+", re.IGNORECASE)


def _parse_date(text, today=None):
    """Convert Tanqeeb's date text to an ISO date.

    Absolute ("27 September 2026") -> that day. "Today"/"Yesterday"
    and relative ("21 hours ago", "2 days ago") -> relative to today.
    Unparseable text -> None.
    """
    if not text:
        return None
    text = text.strip()
    today = today or datetime.date.today()
    lowered = text.lower()
    if lowered == "today":
        return today.isoformat()
    if lowered == "yesterday":
        return (today - datetime.timedelta(days=1)).isoformat()
    try:
        return datetime.datetime.strptime(text, "%d %B %Y").date().isoformat()
    except ValueError:
        pass
    match = _RELATIVE_RE.search(text)
    if not match:
        return None
    n = int(match.group("n"))
    unit = match.group("unit").lower()
    if unit.startswith(("minute", "hour")):
        delta = datetime.timedelta(0)
    elif unit.startswith("day"):
        delta = datetime.timedelta(days=n)
    elif unit.startswith("week"):
        delta = datetime.timedelta(weeks=n)
    else:  # month(s): approximate, same convention as Wuzzuf
        delta = datetime.timedelta(days=30 * n)
    return (today - delta).isoformat()


def _clean_location(text):
    """Strip the workplace prefix ("On-site - ") from the visible meta line.

    The data-job-location attribute is already clean ("Egypt - Giza");
    only the visible .search-job-workplace-location text carries the
    prefix, so this runs on the fallback path only.
    """
    if text is None:
        return None
    cleaned = _WORKPLACE_PREFIX_RE.sub("", text.strip())
    return cleaned or None


def parse_jobs(html, today=None):
    """Parse job cards from a Tanqeeb search page. Pure function."""
    soup = BeautifulSoup(html, "html.parser")
    jobs = []
    for article in soup.find_all("article", class_="card-list-item"):
        try:
            title = article.get("data-job-name")
            company = article.get("data-job-company")
            location = article.get("data-job-location")
            date_text = article.get("data-job-date")
            href = article.get("data-job-url")
            if not title or not href:
                # Fallback to the visible elements.
                title_tag = article.find("h2", class_="search-job-title")
                title_link = title_tag.find("a", href=True) if title_tag else None
                if title_link is not None:
                    title = title or title_link.get_text(" ", strip=True)
                    href = href or title_link["href"]
                if not title or not href:
                    continue
                if not company:
                    company_tag = article.find(
                        "div", class_="search-job-company-name")
                    company_link = (company_tag.find("a")
                                    if company_tag else None)
                    if company_link is not None:
                        company = company_link.get_text(" ", strip=True) or None
                if not location:
                    loc_tag = article.find(
                        "span", class_="search-job-workplace-location")
                    if loc_tag is not None:
                        location = _clean_location(
                            loc_tag.get_text(" ", strip=True))
                if not date_text:
                    date_tag = article.find("span", class_="search-job-date")
                    if date_tag is not None:
                        date_text = date_tag.get_text(" ", strip=True)
            link = href if href.startswith("http") else HOST + href
            jobs.append({
                "title": title.strip(),
                "company": company.strip() if company else None,
                "link": link,
                "source": "tanqeeb",
                "location": location.strip() if location else None,
                "posted_date": _parse_date(date_text, today=today),
            })
        except Exception:  # per-card: one bad card must not kill the page (H5)
            logger.exception("Tanqeeb: failed to parse a job card")
            continue
    return jobs


def fetch_jobs(keyword, session=None, max_pages=3):
    """Fetch jobs for one keyword, most-recent first, pages 1..max_pages.

    Stops early when a page returns no cards; dedupes by link across
    pages. A FetchError on page 1 propagates (an error page is never
    parsed as results); a failure on a later page keeps page-1 results
    and logs the failure. Raises FetchError on any non-200 status via
    fetch_html.
    """
    own_session = session is None
    session = session or get_session()
    jobs = []
    seen_links = set()
    try:
        for page in range(1, max_pages + 1):
            url = BASE if page == 1 else f"{BASE}/page/{page}"
            params = {"keywords": keyword, "order_by": "most_recent"}
            try:
                html = fetch_html(session, url, params=params)
            except Exception:
                if page == 1:
                    raise
                logger.exception("Tanqeeb: page %d failed for %r; "
                                 "keeping earlier pages", page, keyword)
                break
            page_jobs = parse_jobs(html)
            if not page_jobs:
                break
            for job in page_jobs:
                if job["link"] not in seen_links:
                    seen_links.add(job["link"])
                    jobs.append(job)
    finally:
        if own_session:
            session.close()
    logger.info("Tanqeeb: %r -> %d jobs", keyword, len(jobs))
    return jobs
