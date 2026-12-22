"""Wuzzuf sitemap backup route.

Reads the job-URL inventory from Wuzzuf's sitemap instead of its
Cloudflare-blocked search pages:

- Index: https://wuzzuf.net/sitemap.xml (200, 4,637 B, 38 children).
  Fetched ONLY to discover the job file(s). All job-pattern children
  are fetched and merged (a split file must
  never be half-ignored). The other children are NEVER fetched: a
  naive full-index download is 276 MiB (289,536,798 B; 27 talent
  files alone ≈255 MiB) and includes a nested careers index
  (https://wuzzuf.net/careers/sitemap_index.xml). The index is
  UNTRUSTED external data — only a child whose host is exactly
  wuzzuf.net and whose path matches the sitemap-job pattern is ever
  followed; anything else raises FetchError (allowlist
  destinations, never fetch an arbitrary <loc>).
- Job file: https://wuzzuf.net/sitemap-job-1.xml (~4,900 URLs,
  ~1.5 MB). Only /jobs/p/<12-char-token>-<slug>
  URLs become jobs; /saudi/jobs/p/... (63, mixed into the Egypt file)
  and /internship/... (65) are excluded.

FRESHNESS WARNING — this route CANNOT serve the scanner's 1-hour
window as published: the file is regenerated once daily in the early
hours and <lastmod> is
IDENTICAL on every URL (a generation stamp, not a posted date), so it
is IGNORED entirely and never written into job["posted_date"] (that
would fake freshness). New jobs can only be found by URL-set diff
against the previous run's snapshot (see new_urls() and the snapshot
helpers). Intraday new jobs do not appear until the next regeneration.

SLUG-ONLY titles: job detail pages are Cloudflare-blocked from
datacenter egress, so this module NEVER fetches job pages.
The title is recovered from the slug (12-char token stripped,
hyphens -> spaces); company and location are concatenated into the
slug with no separator, so company/location are None and
posted_date is None. Matching runs on the slug-derived title in
main.py like other sources — NOT inside the fetcher.

SIZE NOTE: sitemap-job-1.xml is 1,475,090 B and growing, over
fetch.py's 2 MiB default cap is not the issue yet but headroom is
needed, so fetch_sitemap_jobs passes max_bytes=4 MiB explicitly
(Radarak-style). The cap is still enforced while streaming, just
higher for this one known static file; the index is small and uses
the default cap. The fetched job-file byte size is logged on every
fetch_sitemap_jobs call, so growth toward the 4 MiB cap
is visible before it trips.

FIRST-RUN POLICY:
- The first run MUST SEED, not alert: call seed_url_snapshot()
  with the fetched URLs and send nothing. new_urls() reports every
  URL as "new" when the previous set is empty, and that result must
  NEVER be alerted on — the file is a once-daily inventory of
  unknown-age listings, so alerting the diff-vs-nothing would send
  up to dozens of matched jobs, some possibly weeks old, in one burst.
- posted_date is None on EVERY sitemap job (lastmod is a generation
  stamp, not a posted date). A sitemap job must therefore NEVER be
  treated as fresh: freshness comes ONLY from the URL-set diff
  against the seeded snapshot. In particular main.py gates on the
  diff, NOT on its cold-start cap —
  that cap only applies when a date is known
  (main.py applies it `if posted is not None`), and a job with an
  unknown date is notified by design there. That design is right
  for a search source returning today's jobs; it is wrong here.
- Snapshot storage: ``wuzzuf_sitemap_snapshot.json`` at the repo
  root (not inside state.db), next
  to state.db, persisted across GitHub Actions runs by the SAME
  actions/cache restore/save steps as state.db (same cache entry
  and key — see .github/workflows/job-scanner.yml). A restore miss
  for the snapshot alone just seeds safely. main.py owns the path
  (SITEMAP_SNAPSHOT_PATH) and the seed/diff/save calls; this module
  only provides the helpers. save_url_snapshot() takes a
  caller-chosen path for that reason.

DEDUP NOTE — cross-key suppression is kept as-is:
a second distinct-token job with an identical slug title IS
suppressed by main.py's dedup.exists(hid, ck) check, because with
company always None the cross key is title-only. Duplicate
slug-title groups exist in the file (e.g. "accountant cairo egypt"
several times), but matched IT titles have not collided. The same
title with the same company-words concatenated into the slug
usually IS a repost, and the primary key wuzzuf:<token>
(canonical()) still distinguishes the jobs for any caller that
needs the token-level view.

Wiring: ("wuzzuf-sitemap", wuzzuf_sitemap.fetch_jobs) is in
core/sources.py SOURCES; main.py diff-gates it via _sitemap_gate()
(seed-first, once per run) and advances the snapshot at the end of
a successful non-dry-run fetch.
"""
import json
import logging
import os
import re
import tempfile
from pathlib import Path
from urllib.parse import urlparse
from xml.etree import ElementTree as ET

from core.fetch import FetchError, fetch_html, get_session
from core.matcher import match as _matcher_match

logger = logging.getLogger(__name__)

SITEMAP_INDEX_URL = "https://wuzzuf.net/sitemap.xml"

# sitemap-job-1.xml is ~1.5 MB and growing;
# 4 MiB leaves headroom while still bounding the response (see fetch_html).
JOB_SITEMAP_MAX_BYTES = 4 * 1024 * 1024

# A compromised index must not
# make the runner fetch an unbounded number of job files (4 MiB cap
# each). The real index lists exactly one job file; 3 leaves room
# for a legitimate split and refuses anything past it (fail closed).
MAX_JOB_FILES = 3

# A snapshot file past this size
# is treated as corrupt -> seed (fail closed), never parsed. The real
# snapshot is ~100 KB, so the bound is generous.
SNAPSHOT_MAX_BYTES = 16 * 1024 * 1024

# Only this host and this path shape may ever be followed from the
# (untrusted) sitemap index. Everything else — talent/company/saudi/
# browsing files, the nested careers index, foreign hosts — is refused.
_JOB_HOST = "wuzzuf.net"
_JOB_FILE_RE = re.compile(r"^/sitemap-job-\d+\.xml$")
_JOB_URL_RE = re.compile(r"^/jobs/p/([A-Za-z0-9]{12})-([^/]+)$")
_TOKEN_RE = re.compile(r"^[A-Za-z0-9]{12}$")

# Per-process cache for the shared-contract adapter (H1), Radarak-style:
# one hourly run is one process and main.py calls fetch_jobs once per
# keyword — without this the index + ~1.41 MiB job file would be
# downloaded ~25 times per run. The cache holds the FAILURE too: a
# down/oversize/malformed file is re-raised without another download.
_JOBS_CACHE = {"data": None, "error": None}


def _local(tag):
    """Local name of a possibly namespaced XML tag."""
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _parse_xml(xml_text, what):
    """Parse sitemap XML or raise FetchError — never return partial data.

    A non-str input is a type error (named as such, never reported as
    "empty"); a DOCTYPE is refused outright (a sitemap never
    legitimately carries one, and a DTD is the only
    route to entity expansion — ET already refuses billion-laughs /
    XXE with ParseError, this closes the door earlier).
    """
    if not isinstance(xml_text, str):
        raise FetchError(
            f"Wuzzuf sitemap: {what} XML must be str, "
            f"got {type(xml_text).__name__}"
        )
    if "<!DOCTYPE" in xml_text:
        raise FetchError(f"Wuzzuf sitemap: {what} XML carries a DOCTYPE")
    if not xml_text.strip():
        raise FetchError(f"Wuzzuf sitemap: empty {what} XML")
    try:
        return ET.fromstring(xml_text)
    except ET.ParseError as exc:
        raise FetchError(f"Wuzzuf sitemap: malformed {what} XML: {exc}") from exc


def _child_text(element, name):
    """Text of the first child with local name ``name``, stripped."""
    for child in element:
        if _local(child.tag) == name and child.text:
            text = child.text.strip()
            if text:
                return text
    return None


def _is_plain_wuzzuf_url(parsed):
    """True for a plain https://wuzzuf.net URL with no extras.

    Shared by the index-child gate (parse_sitemap_index) and the
    job-<loc> gate (_job_url_to_job) so the two validators cannot
    drift apart: exact https
    scheme, exact host, no username/password, default port only
    (443/None), no query, no fragment.
    """
    if parsed.scheme != "https" or parsed.hostname != _JOB_HOST:
        return False
    if parsed.username or parsed.password:
        return False
    try:
        port = parsed.port
    except ValueError:
        return False  # unparseable port (e.g. out of range)
    if port is not None and port != 443:
        return False
    if parsed.query or parsed.fragment:
        return False
    return True


def parse_sitemap_index(xml_text):
    """Return ALL validated job-file URLs from a sitemap index (list).

    Today the real index has exactly one job file, but a split into
    sitemap-job-2.xml (or more) must never be half-ignored: every
    job-pattern child is returned, in index order, and the
    fetcher fetches + merges all of them.

    Raises FetchError when the XML is malformed, the root is not a
    <sitemapindex>, no usable job file is listed, or a job-pattern
    child points anywhere other than https://wuzzuf.net/sitemap-job-N.xml
    (the index is untrusted: fail closed, never fetch an arbitrary <loc>).
    """
    root = _parse_xml(xml_text, "index")
    if _local(root.tag) != "sitemapindex":
        raise FetchError(
            "Wuzzuf sitemap: index root is not <sitemapindex>, "
            f"got <{_local(root.tag)}>"
        )
    job_urls = []
    for sitemap in root:
        if _local(sitemap.tag) != "sitemap":
            continue
        loc = _child_text(sitemap, "loc")
        if not loc:
            continue
        parsed = urlparse(loc)
        if not _JOB_FILE_RE.match(parsed.path or ""):
            continue  # talent/company/saudi/browsing/nested: never followed
        if not _is_plain_wuzzuf_url(parsed):
            raise FetchError(
                f"Wuzzuf sitemap: refusing job-file URL off the allowlist: {loc}"
            )
        job_urls.append(loc)
    if not job_urls:
        raise FetchError("Wuzzuf sitemap: no sitemap-job file in index")
    if len(job_urls) > MAX_JOB_FILES:
        raise FetchError(
            f"Wuzzuf sitemap: index lists {len(job_urls)} job files "
            f"(cap {MAX_JOB_FILES}); refusing"
        )
    return job_urls


def parse_job_sitemap(xml_text):
    """Parse a job urlset into [{"loc": ..., "lastmod": str | None}].

    lastmod is returned verbatim (stripped) for inspection only — it
    must NEVER be used as a posted date (see module docstring).
    It is KEPT in the return value rather than dropped, so callers
    can inspect it (e.g. verify the generation-stamp uniformity)
    without re-parsing the raw XML.
    Nothing else in this module reads it, and the job-dict contract
    (jobs_from_sitemap) never carries it into job["posted_date"].
    Raises FetchError on malformed XML or a non-<urlset> root.
    Entries without a <loc> are skipped; entries without <lastmod>
    yield None.
    """
    root = _parse_xml(xml_text, "job sitemap")
    if _local(root.tag) != "urlset":
        raise FetchError(
            "Wuzzuf sitemap: job file root is not <urlset>, "
            f"got <{_local(root.tag)}>"
        )
    entries = []
    for url_el in root:
        if _local(url_el.tag) != "url":
            continue
        loc = _child_text(url_el, "loc")
        if not loc:
            continue
        entries.append({"loc": loc, "lastmod": _child_text(url_el, "lastmod")})
    return entries


def slug_to_title(slug):
    """Recover a title from a sitemap slug segment.

    Precondition: the input is the "<12-char-token>-<slug>"
    segment of a /jobs/p/ URL, exactly as _job_url_to_job passes it
    (token + "-" + slug). The function strips a leading 12-char token
    when the first hyphen-separated segment is exactly 12
    alphanumerics — so a bare title whose first word happens to be 12
    alphanumerics would lose a word. That cannot happen through
    _job_url_to_job (the first segment there is always the token),
    but do not call this on an arbitrary bare title.

    Strips the leading 12-char token (the first hyphen-separated
    segment, when it is exactly 12 alphanumerics) and turns hyphens
    into spaces. No attempt is made to split off company/location:
    they are concatenated into the slug with no separator, and any
    separator rule would be a guess.
    """
    if not slug:
        return ""
    parts = slug.split("-", 1)
    if len(parts) == 2 and _TOKEN_RE.match(parts[0]):
        slug = parts[1]
    return re.sub(r"\s+", " ", slug.replace("-", " ")).strip()


def _job_url_to_job(loc):
    """Build a shared-contract job dict from a /jobs/p/ URL, or None.

    Only https://wuzzuf.net/jobs/p/<12-char-token>-<slug> qualifies.
    /saudi/jobs/p/..., /internship/..., and anything off-host return
    None (excluded, not an error — they are expected file contents).
    The job-file <loc> path has no fetch_html gate (links are stored,
    not fetched), so this function is the gate (allowlist + reject
    credentials, unexpected
    ports, query/fragment — a credentialed loc would otherwise flow
    straight through the notifier's scheme+hostname-only allowlist
    into a Telegram message): a loc with a username/password, a
    non-default port, a query string, a fragment, or a "/" in the
    slug is rejected, not stripped.
    """
    parsed = urlparse(loc or "")
    if not _is_plain_wuzzuf_url(parsed):
        return None
    m = _JOB_URL_RE.match(parsed.path or "")
    if not m:
        return None
    slug = m.group(2)
    if not slug:
        return None
    return {
        "title": slug_to_title(f"{m.group(1)}-{slug}"),
        "company": None,
        "link": loc,
        "source": "wuzzuf",
        "location": None,
        # lastmod is a daily generation stamp, NOT a posted date.
        "posted_date": None,
    }


def jobs_from_sitemap(xml_text):
    """Parse a job sitemap file into shared-contract job dicts.

    Pure function. Only /jobs/p/ URLs become jobs; the matcher is
    NOT run here (matching happens in main.py like other sources).
    """
    return [
        job
        for entry in parse_job_sitemap(xml_text)
        if (job := _job_url_to_job(entry["loc"])) is not None
    ]


def select_matching(jobs):
    """Split jobs into (matched, unmatched) via matcher.match().

    Helper — NOT used by the fetcher itself.
    Runs the matcher on slug-derived titles exactly as main.py does
    for other sources (mutates each job with profile/matched_phrase/
    score on a hit, same as the live path).
    """
    matched, unmatched = [], []
    for job in jobs:
        (matched if _matcher_match(job) else unmatched).append(job)
    return matched, unmatched


def fetch_sitemap_jobs(session=None):
    """Fetch index + job file(s) and return shared-contract job dicts.

    Fetches the index (default size cap) and EVERY validated job
    file it lists (explicit 4 MiB cap each), merging the jobs.
    Raises FetchError on any non-200 status, oversize body, malformed
    XML, or a refused index child — an error page is never parsed as
    results. The fetched job-file byte size is logged per file (L4).
    """
    own_session = session is None
    session = session or get_session()
    try:
        index_xml = fetch_html(session, SITEMAP_INDEX_URL)
        job_urls = parse_sitemap_index(index_xml)
        jobs = []
        total_job_bytes = 0
        for job_url in job_urls:
            job_xml = fetch_html(
                session, job_url, max_bytes=JOB_SITEMAP_MAX_BYTES
            )
            job_bytes = len(job_xml.encode("utf-8"))
            total_job_bytes += job_bytes
            logger.info("Wuzzuf sitemap: %s -> %d B", job_url, job_bytes)
            jobs.extend(jobs_from_sitemap(job_xml))
    finally:
        if own_session:
            session.close()
    logger.info(
        "Wuzzuf sitemap: %d job file(s) -> %d jobs "
        "(%d B total, cap %d B per file)",
        len(job_urls), len(jobs), total_job_bytes, JOB_SITEMAP_MAX_BYTES,
    )
    return jobs


def _load_jobs(session):
    """Download + parse the sitemap inventory once per process.

    Radarak-style per-process cache (data + failure): a failed
    download is re-raised without another download, so a broken
    source is not re-fetched once per keyword.
    """
    if _JOBS_CACHE["error"] is not None:
        raise _JOBS_CACHE["error"]
    if _JOBS_CACHE["data"] is None:
        try:
            _JOBS_CACHE["data"] = fetch_sitemap_jobs(session=session)
        except FetchError as exc:
            _JOBS_CACHE["error"] = exc
            raise
    return _JOBS_CACHE["data"]


def fetch_jobs(keyword, session=None, max_pages=3):
    """Shared-contract adapter: the sitemap route as a main.py source.

    Signature matches what main._call_fetch passes
    (keyword, max_pages=...). The keyword is IGNORED — this route is
    a whole-file inventory, not a keyword search — and max_pages is
    accepted for the shared contract but there is only one inventory
    to fetch. Returns a fresh copy of the cached job dicts on every
    call (the cache itself is never handed out, so matcher mutations
    in main.py cannot poison later keyword calls). Raises FetchError
    on a failed download (cached failure re-raises, see _load_jobs).
    Do NOT put fetch_sitemap_jobs itself in SOURCES — it is not the
    shared contract shape.
    """
    own_session = session is None
    session = session or get_session()
    try:
        jobs = _load_jobs(session)
    finally:
        if own_session:
            session.close()
    logger.info("Wuzzuf sitemap: %r -> %d jobs (cached inventory)", keyword, len(jobs))
    return [dict(job) for job in jobs]


def new_urls(current_set, previous_set):
    """Sorted URLs in ``current_set`` that were not in ``previous_set``.

    The only freshness signal this route has (lastmod is useless).
    An empty ``previous_set`` (first run, no snapshot yet) means
    everything is "new" — the CALLER must handle that (e.g. seed the
    snapshot without alerting), this helper only reports the fact.
    """
    return sorted(set(current_set) - set(previous_set))


def seed_url_snapshot(path, urls):
    """Seed a URL snapshot WITHOUT alerting (first-run policy, H2).

    The first wired run must call this with the fetched URLs and send
    nothing — new_urls() would otherwise report the whole inventory
    as "new" (see module docstring, FIRST-RUN POLICY). This helper
    only saves; it never notifies, and it never reads the previous
    snapshot. Returns the number of URLs seeded. The path is
    caller-chosen; the production location is
    ``wuzzuf_sitemap_snapshot.json`` at the repo root (not inside
    state.db — see module docstring).
    """
    urls = set(urls)
    save_url_snapshot(path, urls)
    logger.info(
        "Wuzzuf sitemap: seeded snapshot with %d URLs "
        "(first run — no alerts sent)",
        len(urls),
    )
    return len(urls)


def save_url_snapshot(path, urls):
    """Save a URL set as JSON ({"urls": [...sorted...]}) for the next run.

    The path is caller-chosen: this module must not touch
    production state, and the production snapshot location is
    ``wuzzuf_sitemap_snapshot.json`` at the repo root (see
    FIRST-RUN POLICY in the module docstring) — not inside state.db.
    Writes atomically (temp file in the same directory + rename) and
    creates parent directories, so a crash mid-write cannot leave a
    torn snapshot behind.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps({"urls": sorted(urls)}, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent), prefix=path.name + ".", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(payload)
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def load_url_snapshot(path):
    """Load a snapshot saved by save_url_snapshot; missing file -> set().

    A missing file is the first-run case, not an error. Anything else
    that is not a dict with "urls" a list of strings logs a warning
    and returns set() — never raise, never silently build a wrong set
    (M2; dedup.py corrupt-row policy: skip + log, never raise). In
    particular {"urls": "abc"} must NOT become the character set
    {'a', 'b', 'c'}, and non-string items must NOT pass through.
    """
    path = Path(path)
    if not path.exists():
        return set()
    try:
        size = path.stat().st_size
        if size > SNAPSHOT_MAX_BYTES:
            logger.warning(
                "Wuzzuf sitemap: oversize URL snapshot %s (%d B > %d B cap); "
                "treating as empty",
                path, size, SNAPSHOT_MAX_BYTES,
            )
            return set()
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError, OSError) as exc:
        logger.warning(
            "Wuzzuf sitemap: corrupt URL snapshot %s (%s); treating as empty",
            path, exc,
        )
        return set()
    if not isinstance(data, dict):
        logger.warning(
            "Wuzzuf sitemap: corrupt URL snapshot %s (not a dict); "
            "treating as empty",
            path,
        )
        return set()
    urls = data.get("urls")
    if not isinstance(urls, list) or not all(
        isinstance(u, str) for u in urls
    ):
        logger.warning(
            "Wuzzuf sitemap: corrupt URL snapshot %s "
            '("urls" is not a list of strings); treating as empty',
            path,
        )
        return set()
    return set(urls)
