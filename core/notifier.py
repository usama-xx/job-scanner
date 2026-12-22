"""Telegram notifier — POST only, fail-closed, host allowlist.

Security rules:
- Fail closed: any send failure raises TelegramError, so main.py never
  marks the job seen after a failed send.
- Secrets never appear in logs, errors, or printed output: the token is
  read from the environment at call time and the request URL is never
  logged.
- SSRF/allowlist: job links are parsed with urllib.parse and checked
  against an explicit host allowlist before sending; anything else is
  dropped and the drop is logged. A naive substring check
  ("linkedin.com" in url) would accept linkedin.com.evil.com — the
  parser does not.
- Untrusted job data (title/company) is sanitised before logging so a
  crafted title cannot forge log lines (SEC-09).
"""
import os
import re
from urllib.parse import urlparse

import requests

TELEGRAM_TIMEOUT = 10

ALLOWED_HOSTS = {
    "www.linkedin.com",
    "linkedin.com",
    "eg.linkedin.com",  # real LinkedIn job links are eg.linkedin.com
    "wuzzuf.net",
    "egypt.tanqeeb.com",
    "tanqeeb.com",
    "radarak.online",
}

# Radarak onward-link hosts:
# Radarak links point at the employer's own career page, which is
# usually hosted on an applicant-tracking system. The old rule
# accepted ANY https host for source == "radarak", which placed total
# trust in one third-party static file for link destinations — a
# compromised jobs.json could have delivered a phishing link with the
# trusted bot's identity. Now a Radarak link must land on a host in
# ALLOWED_HOSTS or on a known ATS suffix below (suffix match on the
# parsed hostname, never substring). Trade-off, recorded: a Radarak
# link to an employer's OWN domain (e.g. careers.example.com) is now
# dropped instead of sent — the runbook says so, and the owner can
# reverse it (warning line + explicit acceptance) if breadth matters
# more than the narrower trust surface.
RADARAK_HOST_SUFFIXES = (
    ".myworkdayjobs.com",
    ".smartrecruiters.com",
    ".greenhouse.io",
    ".lever.co",
    ".workable.com",
    ".ashbyhq.com",
    ".teamtailor.com",
    ".jazzhr.com",
    ".breezy.hr",
    ".recruitee.com",
)


class TelegramError(Exception):
    """Any failure to deliver a Telegram message (transport, HTTP, or ok != true)."""


def sanitize_log(value):
    """Strip control characters from untrusted text before it reaches a log line."""
    if value is None:
        return ""
    return "".join(ch if ch.isprintable() else " " for ch in str(value))


def _credentials():
    token = os.getenv("BOT_TOKEN")
    chat_id = os.getenv("CHAT_ID")
    if not token or not chat_id:
        # Generic message: never names which variable is missing and never
        # prints a secret value.
        raise ValueError("Telegram credentials are not configured")
    return token, chat_id


def validate_env():
    """Fail fast at startup when Telegram credentials are missing.

    Raises ValueError with a generic message (no secret, no variable name).
    main.py turns this into a non-zero exit.
    """
    _credentials()


def _api_url(token):
    # The token in the URL path is Telegram's documented shape for
    # sendMessage; it is never logged, never put in a query string, and
    # never sent with GET.
    return f"https://api.telegram.org/bot{token}/sendMessage"


def send_message(text, dry_run=False, reply_to_message_id=None):
    """Send one plain-text Telegram message. Returns the parsed response JSON.

    dry_run prints the message instead of sending (never touches Telegram).
    Raises TelegramError on any failure: transport error, HTTP error
    (raise_for_status), non-JSON body, or ok != true.
    reply_to_message_id threads the message as a reply (used for the
    /applied and /saved acknowledgements).
    """
    if dry_run:
        print("[DRY RUN] Telegram message (not sent):")
        print(text)
        return None
    token, chat_id = _credentials()
    payload = {"chat_id": chat_id, "text": text}
    if reply_to_message_id is not None:
        payload["reply_to_message_id"] = reply_to_message_id
    try:
        resp = requests.post(
            _api_url(token),
            json=payload,
            timeout=TELEGRAM_TIMEOUT,
        )
        resp.raise_for_status()
        body = resp.json()
    except requests.RequestException as exc:
        # Never include the URL (it carries the token) in the error.
        raise TelegramError(f"Telegram request failed: {type(exc).__name__}") from exc
    except ValueError as exc:  # resp.json() on a non-JSON body
        raise TelegramError("Telegram returned a non-JSON response") from exc
    if not isinstance(body, dict) or body.get("ok") is not True:
        raise TelegramError("Telegram did not confirm delivery (ok != true)")
    return body


def _strip_bare_urls(text):
    """Strip URLs and bare domains from untrusted text.

    Telegram clients auto-link URLs in message text, so a crafted job
    title containing a URL would render as a clickable link inside a
    message from the trusted bot. The first version
    removed only ``https?://…`` — a bare ``www.phish.example`` (or
    ``phish.example``) survived verbatim and clients auto-link bare
    domains too. Now bare dotted domains are stripped
    as well: a token of dot-separated labels whose last label is at
    least two letters (so "e.g.", "U.S.A" and "v2.0" survive, but
    "acme.com", "www.phish.example" and "sub.acme.co.uk" do not).
    Known cosmetic edge: a dotted tech name whose last label is two
    letters ("Node.js") is stripped too — the job still notifies,
    only the displayed title loses that token. Applied to every
    untrusted field in format_message; the real job link line is
    never stripped (it is the point of the message).
    """
    text = re.sub(r"https?://\S+", "", text or "")
    text = re.sub(
        r"\b(?:www\.)?[a-z0-9](?:[a-z0-9-]*[a-z0-9])?"
        r"(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)*\.[a-z]{2,}\b(?:/[^\s]*)?",
        "",
        text,
        flags=re.IGNORECASE,
    )
    return re.sub(r"\s{2,}", " ", text).strip()


def _host_allowed(link, source=None):
    """True if the job link's host may be sent.

    Host comparison uses the parsed hostname (not netloc): a port
    (www.linkedin.com:443), a trailing dot (linkedin.com.), or
    uppercase all resolve to the same host instead of failing closed
   . Radarak links are onward links to employer
    career pages, so for source == "radarak" only, a host in
    ALLOWED_HOSTS or on a known ATS suffix (RADARAK_HOST_SUFFIXES)
    is accepted — see the comment above that list for the residual
    risk and the trade-off. Every other source must match
    ALLOWED_HOSTS exactly.
    """
    try:
        parsed = urlparse(link or "")
    except ValueError:
        return False
    if parsed.scheme != "https":
        return False
    host = (parsed.hostname or "").lower().rstrip(".")
    if not host:
        return False
    if source == "radarak":
        if host in ALLOWED_HOSTS:
            return True
        return any(
            host == suffix[1:] or host.endswith(suffix)
            for suffix in RADARAK_HOST_SUFFIXES
        )
    return host in ALLOWED_HOSTS


# Max optional phrases shown on the alert's skills line.
_MAX_SKILLS_SHOWN = 5


def _skills_suffix(job):
    """Compact "skills you have" suffix for the Matched line.

    Format:
        · also: active directory, vmware
    Title optional hits first, then description-only hits,
    each in profile order. At most 5 phrases are shown, then a count
    ("+2 more"), so a long title never turns the alert into a wall of
    skills. No missing-skills list: with 20 optional phrases a full
    missing list would be noise in every alert. Empty when nothing
    hit, so the Matched line is unchanged for plain matches.
    """
    hits = list(job.get("optional_hits") or []) + list(
        job.get("desc_optional_hits") or [])
    if not hits:
        return ""
    shown = hits[:_MAX_SKILLS_SHOWN]
    # Phrases are profile-controlled, but treat them uniformly:
    # strip control characters as well as bare URLs.
    suffix = ", ".join(
        sanitize_log(_strip_bare_urls(phrase)) for phrase in shown
    )
    if len(hits) > _MAX_SKILLS_SHOWN:
        suffix += f" +{len(hits) - _MAX_SKILLS_SHOWN} more"
    return f" · also: {suffix}"


def format_message(job):
    """Rich job alert: every field the user needs to triage without opening the link."""
    # Untrusted job fields: strip control characters/newlines AND
    # bare URLs before rendering — a crafted
    # title must not render as forged extra lines (e.g. a fake
    # "Ref:" line) from the trusted bot. The real job link line
    # below is never stripped.
    title = sanitize_log(_strip_bare_urls(job.get("title") or "Untitled"))
    company = sanitize_log(_strip_bare_urls(job.get("company") or "Unknown"))
    source = job.get("source") or "Unknown source"
    location = sanitize_log(_strip_bare_urls(job.get("location") or "—"))
    posted = sanitize_log(_strip_bare_urls(job.get("posted_date") or "—"))
    phrase = sanitize_log(
        _strip_bare_urls(job.get("matched_phrase") or job.get("profile") or "—")
    )
    score = job.get("score")
    score = str(score) if score is not None else "—"
    link = job.get("link") or ""
    lines = [
        f"🆕 {title}",
        f"🏢 {company}",
        f"📌 Source: {source}",
        f"📍 Location: {location}",
        f"🗓 Posted: {posted}",
        f"🎯 Matched: {phrase} (score {score}){_skills_suffix(job)}",
    ]
    # Short job ref (first 8 chars of the SHA dedup id, set by main.py
    # as job["ref"]): the user replies to this message with /applied
    # or /saved and the bot records the job by this ref.
    if job.get("ref"):
        lines.append(f"🔖 Ref: {job['ref']}")
    if link:
        lines.append(f"🔗 {link}")
    return "\n".join(lines)


def send(job, dry_run=False):
    """Send one job alert. Returns True if sent, False if dropped by the allowlist.

    A dropped job is logged (title sanitised) and NOT sent; main.py must
    not mark it seen, so it stays eligible if the allowlist later grows.
    Raises TelegramError on any delivery failure — main.py then skips
    dedup.add() and the job retries next run.
    """
    link = job.get("link", "")
    if not _host_allowed(link, job.get("source")):
        print(f"[DROPPED] Job link host not allowlisted, not sending: {sanitize_log(job.get('title'))}")
        return False
    send_message(format_message(job), dry_run=dry_run)
    return True
