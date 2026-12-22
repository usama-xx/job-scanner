"""Shared HTTP fetching for all job sources.

Every fetcher goes through here so retries, timeouts, size limits and
error handling are uniform. Destinations are the
fetchers' own hardcoded HTTPS URLs only — no caller-supplied URLs are
ever fetched — which is the allowlist-by-construction form of the
backend-security outbound-fetch rules (fixed hosts, https only, no
credentials in the URL, bounded time and bytes, no cookies/auth headers
forwarded). See also: backend-security skill, references/ssrf-and-outbound.md.
"""
import logging
from urllib.parse import urlparse

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

logger = logging.getLogger(__name__)

# Cap on a single response body (~2 MB). Job-search pages are ~100-700 KB;
# anything larger is an error page, a dump, or abuse — refuse it while
# streaming instead of after buffering (backend-security: limits on responses).
MAX_BYTES = 2 * 1024 * 1024

DEFAULT_TIMEOUT = 15  # seconds, per request attempt

# Current-browser identity. (The old code sent Chrome/120, from late 2023.)
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

RETRY_TOTAL = 3
RETRY_BACKOFF_FACTOR = 1.0
RETRY_STATUS = (429, 500, 502, 503, 504)


class FetchError(Exception):
    """Raised when a fetch fails in a way the caller must not parse past.

    Carries the HTTP status when one was received (None for transport
    errors, oversize bodies, or rejected URLs). Fetchers must let this
    propagate or log it — never treat the error page as results (H3).
    """

    def __init__(self, message, status=None, url=None):
        super().__init__(message)
        self.status = status
        self.url = url


def get_session():
    """Return a requests.Session with retry/backoff on 429/5xx.

    3 attempts total, exponential backoff (factor 1s), honours the
    server's Retry-After header. Retries are GET-only (safe method).
    """
    session = requests.Session()
    retry = Retry(
        total=RETRY_TOTAL,
        backoff_factor=RETRY_BACKOFF_FACTOR,
        status_forcelist=RETRY_STATUS,
        allowed_methods=("GET",),
        respect_retry_after_header=True,
    )
    adapter = HTTPAdapter(max_retries=retry)
    session.mount("https://", adapter)
    # No http:// mount: _validate_url() rejects non-https URLs before
    # any request, so an http adapter would only ever serve a URL the
    # validator refused.
    session.headers.update({
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    })
    return session


def _validate_url(url):
    """Reject anything that is not a plain https URL without credentials."""
    parsed = urlparse(url)
    if parsed.scheme != "https":
        raise FetchError(f"refusing non-https URL: {url}", url=url)
    if parsed.username or parsed.password:
        raise FetchError(f"refusing URL with credentials: {url}", url=url)
    if not parsed.netloc:
        raise FetchError(f"refusing URL without host: {url}", url=url)


def _registrable_domain(host):
    """Registrable domain of a host ("www.linkedin.com" -> "linkedin.com").

    Used to judge whether a redirect stayed inside the same site.
    The naive last-two-labels rule is wrong for multi-label public
    suffixes: "evil.co.uk" and "example.co.uk" both reduce to "co.uk"
    and would be judged the same site.
    So a small set of well-known two-label public suffixes is
    recognised: when the last two labels are one of them, the
    registrable domain is the last THREE labels. This is a heuristic,
    not the full public suffix list — an exotic multi-label suffix
    falls back to last-two (documented limitation) — but it covers
    the common cases (uk/au/nz/za/br/jp/eg/in/...) and keeps
    legitimate same-site redirects working (www.linkedin.com and
    eg.linkedin.com both reduce to "linkedin.com", which a strict
    same-host/subdomain rule would have rejected).
    """
    host = (host or "").lower().rstrip(".")
    parts = host.split(".")
    if len(parts) < 2:
        return host
    if ".".join(parts[-2:]) in _TWO_LABEL_SUFFIXES and len(parts) >= 3:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


# Well-known two-label public suffixes (see _registrable_domain).
_TWO_LABEL_SUFFIXES = frozenset({
    "co.uk", "org.uk", "ac.uk", "gov.uk", "me.uk", "net.uk", "sch.uk",
    "com.au", "net.au", "org.au", "edu.au", "gov.au",
    "co.nz", "org.nz", "net.nz", "ac.nz", "govt.nz",
    "co.za", "org.za", "net.za",
    "com.br", "net.br", "org.br",
    "co.jp", "ne.jp", "or.jp", "ac.jp",
    "com.eg", "net.eg", "edu.eg", "org.eg",
    "co.in", "net.in", "org.in",
    "com.mx", "com.ar", "com.co", "com.tr", "com.pl", "com.ru",
    "co.kr", "or.kr", "ne.kr",
    "com.cn", "net.cn", "org.cn",
    "com.tw", "com.hk", "com.sg", "com.my", "com.ph", "com.vn",
    "com.ng", "com.gh", "com.ke",
    "co.il", "org.il",
    "com.ua", "com.ro", "com.bg", "com.hr",
})


def _validate_redirect_chain(url, resp):
    """Re-validate every URL in the redirect chain.

    requests follows redirects by default and _validate_url only saw
    the initial URL, so a hop to http://, to a URL with credentials,
    or off to a different registrable domain would have been fetched
    unchecked. The first version of this check only validated each
    hop's scheme/credentials and the FINAL URL's domain — which still
    accepted an http downgrade as the final URL, credentials in the
    final URL, and a detour through an evil domain that redirected
    back. Now EVERY URL in the chain (each hop + the final URL) must
    be https, credential-free, hosted, and on the same registrable
    domain as the initial URL. Mock responses without a real
    history/url are skipped (history must be a list/tuple, url a str).
    """
    initial_host = urlparse(url).hostname
    initial_domain = _registrable_domain(initial_host)
    urls = []
    history = getattr(resp, "history", None)
    if isinstance(history, (list, tuple)):
        for hop in history:
            hop_url = getattr(hop, "url", None)
            if isinstance(hop_url, str) and hop_url:
                urls.append(hop_url)
    final_url = getattr(resp, "url", None)
    if isinstance(final_url, str) and final_url:
        urls.append(final_url)
    for hop_url in urls:
        parsed = urlparse(hop_url)
        if (parsed.scheme != "https" or parsed.username
                or parsed.password or not parsed.hostname):
            raise FetchError(f"redirect hop rejected: {hop_url}", url=url)
        if _registrable_domain(parsed.hostname) != initial_domain:
            raise FetchError(
                f"redirect left {initial_host} for {parsed.hostname}", url=url)


def fetch_html(session, url, params=None, timeout=DEFAULT_TIMEOUT,
                max_bytes=MAX_BYTES):
    """GET url and return the response body as text.

    Raises FetchError on any non-200 status, on transport errors, on a
    body larger than max_bytes, on a rejected URL, or on a redirect
    that leaves the initial site (see _validate_redirect_chain). The
    size cap is enforced while streaming, not after buffering.
    max_bytes defaults to MAX_BYTES (2 MB); a caller fetching a known,
    larger static file (Radarak's jobs.json, ~2.6 MB) may pass an
    explicit larger bound — the cap is still enforced, just higher,
    and the larger value must be recorded in the caller's module
    docstring. The response is always closed, including
    on the error paths.
    """
    _validate_url(url)
    try:
        resp = session.get(url, params=params, timeout=timeout, stream=True)
    except requests.RequestException as exc:
        raise FetchError(f"request failed for {url}: {exc}", url=url) from exc

    try:
        _validate_redirect_chain(url, resp)

        if resp.status_code != 200:
            raise FetchError(
                f"unexpected status {resp.status_code} for {url}",
                status=resp.status_code,
                url=url,
            )

        chunks = []
        size = 0
        try:
            for chunk in resp.iter_content(chunk_size=64 * 1024):
                if not chunk:
                    continue
                size += len(chunk)
                if size > max_bytes:
                    raise FetchError(
                        f"response exceeds {max_bytes} bytes for {url}",
                        status=resp.status_code,
                        url=url,
                    )
                chunks.append(chunk)
        except requests.RequestException as exc:
            raise FetchError(f"request failed for {url}: {exc}",
                             status=resp.status_code, url=url) from exc
    finally:
        close = getattr(resp, "close", None)
        if callable(close):
            try:
                close()
            except Exception:
                pass

    raw = b"".join(chunks)
    encoding = resp.encoding or "utf-8"
    try:
        return raw.decode(encoding)
    except (LookupError, UnicodeDecodeError):
        return raw.decode("utf-8", errors="replace")
