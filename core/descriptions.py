"""Job-description enrichment for RANKING only.

Title-first, always: enrichment runs ONLY on jobs that already
matched on title. A description hit never rescues a title that fails
required/reject rules and never vetoes a title match — the matcher
decides the match; this module only adjusts the RANKING score and the
alert's skills line, and only for jobs the matcher already accepted.

DESIGN TENSION — resolved: description fetching
must NOT delay the alert. The alert goes out on the title match in
the SAME run; enrichment is bounded by a strict per-job timeout
(``DESCRIPTION_TIMEOUT_S``), a per-run job cap and a total
wall-clock budget (``DESCRIPTION_TOTAL_BUDGET_S``), and it runs
BEFORE the send loop only so the sort order can use the enriched
score — never across runs, never as a digest. A slow or failed fetch
degrades to title-only ranking for that job (logged, counted, the
run keeps going). Enrichment can never raise out of ``enrich_job``
or ``enrich_matched``.

PER-SOURCE BEHAVIOUR (plain unauthenticated requests):
- Tanqeeb: ENRICH. Detail pages return HTTP 200 quickly with
  several KB of page text.
- LinkedIn: TITLE ONLY. Job-view pages return HTTP 403, unlike the
  guest search page.
- Wuzzuf: TITLE ONLY. Search and detail pages return HTTP 403 to
  plain requests from datacenter egress.
- Radarak: NEVER FETCH. Radarak links are onward links to arbitrary
  employer/ATS domains; fetching one for a description would trust a
  third-party static file with an outbound fetch (same trust surface
  as the notifier's host allowlist).

BONUS RULE: +1 per description-ONLY optional phrase hit (a phrase
already hit in the title does not count twice), capped at +4
(``DESCRIPTION_BONUS_CAP``). The cap keeps one keyword-stuffed
description from dominating the ranking.

FETCH DISCIPLINE: a dedicated plain session with NO retries
(``get_description_session``) — the retry-heavy ``get_session()``
could let one job burn 30+ seconds on 429/5xx backoff. Short timeout
(5s), 1 MB size cap, known Tanqeeb hosts only (scheme https,
hostname in ``DESCRIPTION_HOSTS``).
"""
import logging
import re
import time
from urllib.parse import urlparse

import requests
from bs4 import BeautifulSoup

from core.fetch import USER_AGENT, fetch_html
from core.matcher import _load_profiles, find_optional_hits

logger = logging.getLogger(__name__)

DESCRIPTION_TIMEOUT_S = 5  # per job; a slow description never stalls the run
DESCRIPTION_MAX_BYTES = 1024 * 1024  # detail pages are ~7–13 KB of text
DESCRIPTION_MAX_JOBS = 10  # per-run cap on description fetches
DESCRIPTION_TOTAL_BUDGET_S = 20  # total wall-clock budget for enrichment
DESCRIPTION_BONUS_PER_PHRASE = 1
DESCRIPTION_BONUS_CAP = 4

# Only these hosts are ever fetched for a description (see module
# docstring: Tanqeeb only).
DESCRIPTION_HOSTS = frozenset({"egypt.tanqeeb.com", "tanqeeb.com"})


def get_description_session():
    """Plain session for description fetches: NO retries.

    Deliberately NOT core.fetch.get_session(): that session retries
    3x on 429/5xx with backoff, which could let a single slow job
    burn 30+ seconds. Description enrichment is best-effort ranking
    signal — one attempt, short timeout, move on.
    """
    session = requests.Session()
    session.headers.update({
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    })
    return session


def extract_description_text(html):
    """Visible text of a job-detail page, minus boilerplate.

    Scripts/styles are stripped; the <main> (or <article>, else
    <body>) subtree is preferred so nav/footer/similar-jobs text does
    not pollute the phrase matching. This is GENERIC extraction —
    if a real detail page's DOM needs it, narrow the container
    selector here. Returns "" for empty/unparseable input.
    """
    if not html:
        return ""
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "noscript", "template"]):
        tag.decompose()
    container = soup.find("main") or soup.find("article")
    if container is None:
        # No semantic container: strip the page chrome (nav/footer/
        # header/aside) from the whole body before matching, or
        # boilerplate phrases leak into the skills line as false hits.
        for tag in soup.find_all(["header", "footer", "nav", "aside"]):
            tag.decompose()
        container = soup.body or soup
    # Chrome can also sit INSIDE <main>/<article>:
    # strip it from the chosen container too.
    for tag in container.find_all(["header", "footer", "nav", "aside"]):
        tag.decompose()
    text = container.get_text(" ", strip=True)
    return re.sub(r"\s+", " ", text).strip()


def _eligible(job):
    """True only for a Tanqeeb job whose link is a known Tanqeeb host.

    LinkedIn/Wuzzuf are title-only by verdict; Radarak onward links
    are never fetched (arbitrary employer/ATS domains). The checks
    here are the whole contract: credentials and non-default ports
    are rejected here, not left to fetch_html, and
    a non-string link or source returns False instead of raising
    (the "never raises" contract).
    """
    if not isinstance(job, dict):
        return False
    source = job.get("source")
    if not isinstance(source, str) or source.lower() != "tanqeeb":
        return False
    link = job.get("link") or ""
    if not isinstance(link, str):
        return False
    try:
        parsed = urlparse(link)
    except (ValueError, TypeError):
        return False
    if parsed.scheme != "https":
        return False
    if parsed.username or parsed.password:
        return False
    try:
        port = parsed.port
    except ValueError:
        return False
    if port is not None and port != 443:
        return False
    return (parsed.hostname or "").lower().rstrip(".") in DESCRIPTION_HOSTS


def enrich_job(job, fetch=None, session=None):
    """Enrich ONE title-matched job with description-only skill hits.

    Always sets ``job["desc_optional_hits"]`` (list, profile order)
    and ``job["desc_bonus"]`` (int), and adds the bonus to
    ``job["score"]``. Returns True when a description was fetched
    and processed, False when the job was ineligible or the fetch
    failed (title-only ranking stands). Never raises — a non-dict
    job returns False immediately.
    """
    if not isinstance(job, dict):
        return False
    job["desc_optional_hits"] = []
    job["desc_bonus"] = 0
    if not _eligible(job):
        return False
    fetch = fetch or fetch_html
    own_session = session is None
    session = session or get_description_session()
    try:
        html = fetch(
            session,
            job["link"],
            timeout=DESCRIPTION_TIMEOUT_S,
            max_bytes=DESCRIPTION_MAX_BYTES,
        )
        text = extract_description_text(html)
        profile = _load_profiles().get(job.get("profile") or "")
        phrases = (profile or {}).get("optional", [])
        title_hits = set(job.get("optional_hits") or [])
        desc_only = [
            phrase
            for phrase in find_optional_hits(text, phrases)
            if phrase not in title_hits
        ]
        bonus = min(
            DESCRIPTION_BONUS_PER_PHRASE * len(desc_only),
            DESCRIPTION_BONUS_CAP,
        )
        job["desc_optional_hits"] = desc_only
        job["desc_bonus"] = bonus
        job["score"] = (job.get("score") or 0) + bonus
        return True
    except Exception as exc:  # noqa: BLE001 — degrade to title-only, keep going
        logger.info(
            "descriptions: fetch failed for %r (%s); title-only ranking",
            job.get("link"), type(exc).__name__,
        )
        return False
    finally:
        if own_session:
            try:
                session.close()
            except Exception:
                pass


def enrich_matched(jobs, fetch=None, session=None,
                   max_jobs=DESCRIPTION_MAX_JOBS,
                   total_budget_s=DESCRIPTION_TOTAL_BUDGET_S,
                   clock=None):
    """Enrich a run's title-matched jobs, within the budgets.

    At most ``max_jobs`` fetches; a job is only STARTED when the
    elapsed time plus one full per-job timeout still fits inside
    ``total_budget_s`` (so the budget is bounded at ~20 s plus
    DNS/parse overhead — a trickle feed can stretch one fetch past
    its 5 s timeout, so the bound is not literally hard).
    Ineligible jobs (non-Tanqeeb, off-host link) are skipped
    without counting against either budget, and a cap/budget break
    counts only the ELIGIBLE jobs left in the tail as skipped by
    that limit — the ineligible tail is counted as ineligible, not
    misattributed to the budget. Returns a stats dict
    (enriched / failed / skipped_cap / skipped_budget /
    skipped_ineligible). Never raises: one bad job never kills
    enrichment of the rest, and enrichment never kills the run
    (a non-dict job counts as failed).
    """
    clock = clock or time.monotonic
    start = clock()
    stats = {
        "enriched": 0,
        "failed": 0,
        "skipped_cap": 0,
        "skipped_budget": 0,
        "skipped_ineligible": 0,
    }
    own_session = session is None
    session = session or get_description_session()
    attempted = 0
    try:
        for index, job in enumerate(jobs):
            if not isinstance(job, dict):
                stats["failed"] += 1
                continue
            # Every job leaves with the description keys set
            # (defaults), even one skipped by the cap/budget or
            # ineligible — so the notifier can always read them and
            # a skipped job is visibly title-only.
            job.setdefault("desc_optional_hits", [])
            job.setdefault("desc_bonus", 0)
            if attempted >= max_jobs:
                _count_tail(jobs[index:], stats, "skipped_cap")
                break
            if clock() - start + DESCRIPTION_TIMEOUT_S > total_budget_s:
                _count_tail(jobs[index:], stats, "skipped_budget")
                break
            if not _eligible(job):
                stats["skipped_ineligible"] += 1
                continue
            attempted += 1
            try:
                ok = enrich_job(job, fetch=fetch, session=session)
            except Exception:  # noqa: BLE001 — belt-and-braces; enrich_job never raises
                stats["failed"] += 1
                continue
            if ok:
                stats["enriched"] += 1
            else:
                stats["failed"] += 1
    finally:
        if own_session:
            try:
                session.close()
            except Exception:
                pass
    return stats


def _count_tail(tail, stats, key):
    """Count a cap/budget tail split by eligibility.

    Only eligible jobs count against the limit that stopped the run;
    ineligible tail jobs count as skipped_ineligible.
    Tail jobs still leave with the description keys set (defaults),
    as the main loop does for jobs it reaches.
    """
    for job in tail:
        if isinstance(job, dict):
            job.setdefault("desc_optional_hits", [])
            job.setdefault("desc_bonus", 0)
        if _eligible(job):
            stats[key] += 1
        else:
            stats["skipped_ineligible"] += 1
