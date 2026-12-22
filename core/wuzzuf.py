"""Wuzzuf job search (wuzzuf.net/search/jobs/, q=<keyword>).

Card structure verified from real Wuzzuf search HTML:
- Title link: h2 > a[href*="/jobs/p/"] — URL form /jobs/p/<id>-<slug>.
- Company: the <a href*="/jobs/careers/"> WITH TEXT inside the meta div
  next to the h2. (The old code took the first non-job <a> in the parent
  div — that could be a location/category link, and the company logo
  link is also a /jobs/careers/ link but has no text, so text is the
  discriminator.) Company text carries a trailing " -" separator
  ("El Tawheed We El Noor - التوحيد والنور  -") — only that trailing
  separator is stripped; hyphens INSIDE names are kept.
- No company link (e.g. "Confidential" postings) -> company None.
  NEVER the fallback "Wuzzuf" — that is the job board, not the employer.
- Location: the <span> in the same meta div ("Giza, Egypt").
- Posted date: the <div> in the same meta div, relative text
  ("2 hours ago", "1 day ago") converted to an ISO date.
- CSS classes are emotion-generated (css-XXXX) and churn between
  deploys, so NO selector depends on a class name — only elements and
  href patterns, which are stable.

Pagination: NOT supported by plain scraping. The fetched HTML contains
no link with a page parameter and no pagination nav; further results
load via JS infinite scroll. So fetch_jobs reads page 1 only.

ACCESS NOTE: plain unauthenticated requests to wuzzuf.net from
datacenter egress (including GitHub Actions) return HTTP 403
(Cloudflare). The search source stays registered: a 403 fails the
source for that run and fires the failure alert, never fake jobs.
The wuzzuf-sitemap source (core/wuzzuf_sitemap.py) is the daily
safety net that keeps Wuzzuf jobs flowing while search is blocked.
"""
import datetime
import logging
import re

from bs4 import BeautifulSoup

from core.fetch import fetch_html, get_session

logger = logging.getLogger(__name__)

BASE = "https://wuzzuf.net/search/jobs/"

_RELATIVE_RE = re.compile(
    r"(?P<n>\d+)\s+(?P<unit>minute|minutes|hour|hours|day|days|week|weeks|month|months)\s+ago",
    re.IGNORECASE,
)


def _relative_to_iso(text, today=None):
    """Convert Wuzzuf's relative date ("2 hours ago") to an ISO date.

    Minutes/hours -> today; days/weeks -> today minus N (7N for weeks);
    months -> today minus 30N (documented approximation — Wuzzuf never
    shows an exact day for those). Unparseable text -> None.
    """
    if not text:
        return None
    match = _RELATIVE_RE.search(text.strip())
    if not match:
        return None
    n = int(match.group("n"))
    unit = match.group("unit").lower()
    today = today or datetime.date.today()
    if unit.startswith(("minute", "hour")):
        delta = datetime.timedelta(0)
    elif unit.startswith("day"):
        delta = datetime.timedelta(days=n)
    elif unit.startswith("week"):
        delta = datetime.timedelta(weeks=n)
    else:  # month(s): approximate
        delta = datetime.timedelta(days=30 * n)
    return (today - delta).isoformat()


def _clean_company(text):
    """Strip the trailing ' -' separator Wuzzuf appends to company names.

    Only the trailing separator goes — inner hyphens ("Al-Futtaim",
    "El Tawheed We El Noor - التوحيد والنور") are part of the name.
    """
    if text is None:
        return None
    cleaned = text.strip()
    if cleaned.endswith("-"):
        cleaned = cleaned[:-1].strip()
    return cleaned or None


def parse_jobs(html, today=None):
    """Parse job cards from a Wuzzuf search page. Pure function."""
    soup = BeautifulSoup(html, "html.parser")
    jobs = []
    for h2 in soup.find_all("h2"):
        try:
            title_tag = h2.find("a", href=True)
            if not title_tag or "/jobs/p/" not in title_tag["href"]:
                continue
            href = title_tag["href"]
            link = href if href.startswith("http") else "https://wuzzuf.net" + href

            # Meta div = the div right after the h2: company link,
            # location span, posted-date div.
            meta = h2.find_next_sibling("div")
            company = location = posted_date = None
            if meta is not None:
                company_links = [
                    a for a in meta.find_all("a", href=True)
                    if "/jobs/careers/" in a["href"]
                    and a.get_text(" ", strip=True)
                ]
                if company_links:
                    company = _clean_company(
                        company_links[0].get_text(" ", strip=True))
                location_tag = meta.find("span")
                if location_tag:
                    location = location_tag.get_text(" ", strip=True) or None
                date_tag = meta.find("div")
                if date_tag:
                    posted_date = _relative_to_iso(
                        date_tag.get_text(" ", strip=True), today=today)

            jobs.append({
                "title": title_tag.get_text(" ", strip=True),
                "company": company,
                "link": link,
                "source": "wuzzuf",
                "location": location,
                "posted_date": posted_date,
            })
        except Exception:  # per-card: one bad card must not kill the page (H5)
            logger.exception("Wuzzuf: failed to parse a job card")
            continue
    return jobs


def fetch_jobs(keyword, session=None, max_pages=3):
    """Fetch jobs for one keyword (page 1 only — see module docstring).

    Raises FetchError on any non-200 status: an error/anti-bot page is
    never parsed as results. max_pages is accepted for the shared
    contract but only 1 page exists to a plain scraper.
    """
    own_session = session is None
    session = session or get_session()
    try:
        html = fetch_html(session, BASE, params={"q": keyword})
    finally:
        if own_session:
            session.close()
    jobs = parse_jobs(html)
    logger.info("Wuzzuf: %r -> %d jobs", keyword, len(jobs))
    return jobs
