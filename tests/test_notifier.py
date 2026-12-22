"""Tests for core/notifier.py — all mocked, no network, no Telegram.

Covers: POST (not GET) + timeout=10 + raise_for_status + ok==true,
TelegramError on any failure, generic env validation, host allowlist,
rich message format, --dry-run printing.
"""
import os
import sys
from pathlib import Path

import pytest
import requests

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core import notifier
from core.notifier import TelegramError, format_message, send, send_message, validate_env


JOB = {
    "title": "IT Support Engineer",
    "company": "Acme Ltd",
    "link": "https://www.linkedin.com/jobs/view/123456",
    "source": "LinkedIn",
    "location": "Alexandria, Egypt",
    "posted_date": "2026-12-08",
    "matched_phrase": "it support",
    "score": 3,
}


class FakeResponse:
    """Minimal stand-in for requests.Response."""

    def __init__(self, json_body=None, status=200, raise_error=None):
        self._json = json_body if json_body is not None else {"ok": True, "result": {}}
        self.status_code = status
        self._raise_error = raise_error

    def raise_for_status(self):
        if self._raise_error is not None:
            raise self._raise_error

    def json(self):
        return self._json


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("BOT_TOKEN", "test-token-123")
    monkeypatch.setenv("CHAT_ID", "12345")


def _capture_post(monkeypatch, response):
    calls = []

    def fake_post(url, **kwargs):
        calls.append({"url": url, "kwargs": kwargs})
        return response

    monkeypatch.setattr(notifier.requests, "post", fake_post)
    return calls


def test_send_message_uses_post_with_timeout_10(monkeypatch):
    calls = _capture_post(monkeypatch, FakeResponse())
    send_message("hello")
    assert len(calls) == 1
    call = calls[0]
    assert call["url"] == "https://api.telegram.org/bot" + "test-token-123" + "/sendMessage"
    assert call["kwargs"]["timeout"] == 10
    # POST body, never a GET query string carrying the payload.
    assert call["kwargs"]["json"]["chat_id"] == "12345"
    assert call["kwargs"]["json"]["text"] == "hello"
    assert "params" not in call["kwargs"]
    # The token lives only in the URL path (Telegram's documented shape);
    # it must never appear in a query string.
    assert "?" not in call["url"]


def test_send_message_raises_when_ok_is_false(monkeypatch):
    _capture_post(monkeypatch, FakeResponse({"ok": False, "description": "Forbidden: bot was blocked"}))
    with pytest.raises(TelegramError):
        send_message("hello")


def test_send_message_raises_on_http_error(monkeypatch):
    _capture_post(
        monkeypatch,
        FakeResponse(raise_error=requests.HTTPError("401 Client Error")),
    )
    with pytest.raises(TelegramError):
        send_message("hello")


def test_send_message_raises_on_transport_error(monkeypatch):
    def boom(url, **kwargs):
        raise requests.ConnectionError("network down")

    monkeypatch.setattr(notifier.requests, "post", boom)
    with pytest.raises(TelegramError):
        send_message("hello")


def test_validate_env_missing_is_generic_and_never_prints_secret(monkeypatch):
    monkeypatch.setenv("BOT_TOKEN", "SECRET-TOKEN-VALUE-XYZ")
    monkeypatch.delenv("CHAT_ID", raising=False)
    with pytest.raises(ValueError) as excinfo:
        validate_env()
    assert "SECRET-TOKEN-VALUE-XYZ" not in str(excinfo.value)
    assert "BOT_TOKEN" not in str(excinfo.value)
    assert "CHAT_ID" not in str(excinfo.value)


def test_validate_env_ok_when_both_set():
    validate_env()  # must not raise


@pytest.mark.parametrize(
    "host",
    ["www.linkedin.com", "linkedin.com", "eg.linkedin.com", "wuzzuf.net"],
)
def test_host_allowlist_allows_listed_hosts(monkeypatch, host):
    # naukrigulf.com / indeed.com / bayt.com were removed from
    # ALLOWED_HOSTS: no fetcher ships for them, so
    # the allowlist must match the shipped trust surface.
    calls = _capture_post(monkeypatch, FakeResponse())
    job = dict(JOB, link=f"https://{host}/jobs/view/1")
    assert send(job) is True
    assert len(calls) == 1


@pytest.mark.parametrize(
    "link",
    [
        "https://www.linkedin.com:443/jobs/view/1",  # port: hostname still matches
        "https://WWW.LINKEDIN.COM/jobs/view/1",  # uppercase host
        "https://linkedin.com./jobs/view/1",  # trailing dot
    ],
)
def test_host_allowlist_accepts_hostname_variants(monkeypatch, link):
    # Review fix L5: comparison uses parsed.hostname, not netloc, so
    # a port / trailing dot / uppercase host resolves to the same host.
    calls = _capture_post(monkeypatch, FakeResponse())
    job = dict(JOB, link=link)
    assert send(job) is True
    assert len(calls) == 1


@pytest.mark.parametrize(
    "link",
    [
        "https://www.linkedin.com@evil.com/jobs/view/1",  # userinfo: real host is evil.com
    ],
)
def test_host_allowlist_rejects_userinfo_tricks(monkeypatch, capsys, link):
    calls = _capture_post(monkeypatch, FakeResponse())
    job = dict(JOB, link=link)
    assert send(job) is False
    assert calls == []


@pytest.mark.parametrize(
    "link",
    [
        "https://evil-linkedin.com/jobs/view/1",
        "https://linkedin.com.evil.com/jobs/view/1",
        "https://wuzzuf.net.attacker.io/jobs/p/1",
        "https://notlinkedin.com/jobs/view/1",
        "http://192.168.1.1/jobs/1",
        "",
    ],
)
def test_host_allowlist_drops_everything_else(monkeypatch, capsys, link):
    calls = _capture_post(monkeypatch, FakeResponse())
    job = dict(JOB, link=link)
    assert send(job) is False
    assert calls == []  # nothing was sent
    assert "DROPPED" in capsys.readouterr().out


def test_send_dry_run_prints_and_never_posts(monkeypatch, capsys):
    calls = _capture_post(monkeypatch, FakeResponse())
    assert send(JOB, dry_run=True) is True
    assert calls == []
    out = capsys.readouterr().out
    assert "DRY RUN" in out
    assert "IT Support Engineer" in out


def test_send_message_dry_run_prints_and_never_posts(monkeypatch, capsys):
    calls = _capture_post(monkeypatch, FakeResponse())
    assert send_message("hello dry", dry_run=True) is None
    assert calls == []
    assert "DRY RUN" in capsys.readouterr().out


def test_format_message_includes_ref_when_present():
    msg = format_message(dict(JOB, ref="a1b2c3d4"))
    assert "Ref: a1b2c3d4" in msg


def test_format_message_strips_bare_urls_from_title_and_company():
    # Review fix L14 (2026-12-08): Telegram auto-links URLs in
    # message text, so a crafted title must not render as a clickable
    # link from the trusted bot. The real job link line is untouched.
    job = dict(JOB, title="IT Support see https://evil.com/x",
               company="Acme https://evil.com/y")
    msg = format_message(job)
    assert "https://evil.com/x" not in msg
    assert "https://evil.com/y" not in msg
    assert "IT Support see" in msg
    assert "Acme" in msg
    assert "https://www.linkedin.com/jobs/view/123456" in msg


def test_format_message_strips_bare_domains_from_all_fields():
    # Review fix N2 (2026-12-08): bare domains (no scheme) are
    # auto-linked by clients too, so www.phish.example and
    # phish.example must not survive in any untrusted field.
    job = dict(JOB,
               title="IT Support at www.phish.example",
               company="Acme phish.example",
               location="Cairo www.evil.test",
               posted_date="2026-12-08",
               matched_phrase="it support")
    msg = format_message(job)
    assert "www.phish.example" not in msg
    assert "phish.example" not in msg
    assert "www.evil.test" not in msg
    assert "IT Support at" in msg
    assert "Acme" in msg
    assert "Cairo" in msg
    # Dotted abbreviations and versions survive the strip.
    job2 = dict(JOB, title="IT Support e.g. v2.0", company="St. Mary Ltd")
    msg2 = format_message(job2)
    assert "e.g. v2.0" in msg2
    assert "St. Mary Ltd" in msg2


def test_format_message_without_ref_has_no_ref_line():
    assert "Ref:" not in format_message(JOB)


def test_send_message_reply_to_message_id(monkeypatch):
    calls = _capture_post(monkeypatch, FakeResponse())
    send_message("ack", reply_to_message_id=42)
    assert calls[0]["kwargs"]["json"]["reply_to_message_id"] == 42


def test_send_message_without_reply_to_omits_field(monkeypatch):
    calls = _capture_post(monkeypatch, FakeResponse())
    send_message("hello")
    assert "reply_to_message_id" not in calls[0]["kwargs"]["json"]


def test_format_message_contains_all_fields():
    msg = format_message(JOB)
    for expected in [
        "IT Support Engineer",
        "Acme Ltd",
        "LinkedIn",
        "Alexandria, Egypt",
        "2026-12-08",
        "it support",
        "3",
        "https://www.linkedin.com/jobs/view/123456",
    ]:
        assert expected in msg, f"missing from message: {expected!r}\n{msg}"


def test_format_message_tolerates_missing_optional_fields():
    msg = format_message({"title": "IT Support", "company": "X", "link": "https://wuzzuf.net/jobs/p/9-y"})
    assert "IT Support" in msg
    assert "X" in msg
    assert "wuzzuf.net/jobs/p/9-y" in msg


def test_log_output_never_contains_token(monkeypatch, capsys):
    calls = _capture_post(monkeypatch, FakeResponse())
    send(JOB)
    assert calls
    assert "test-token-123" not in capsys.readouterr().out


class TestAggregatorLinkRules:
    """Tanqeeb links live on its own host; Radarak links are onward links
    to employer career pages, so they follow a documented per-source
    rule (known ATS hosts + the strict allowlist) instead of the
    strict allowlist alone. The old rule (any https host for Radarak)
    was narrowed."""

    def test_tanqeeb_links_send(self, monkeypatch):
        calls = _capture_post(monkeypatch, FakeResponse())
        job = dict(JOB, source="tanqeeb",
                   link="https://egypt.tanqeeb.com/jobs-in-egypt/all/jobs/021269155.html")
        assert send(job) is True
        assert len(calls) == 1

    def test_radarak_employer_link_sends(self, monkeypatch):
        calls = _capture_post(monkeypatch, FakeResponse())
        job = dict(JOB, source="radarak",
                   link="https://hitachi.wd1.myworkdayjobs.com/job/1")
        assert send(job) is True
        assert len(calls) == 1

    @pytest.mark.parametrize(
        "link",
        [
            "https://jobs.smartrecruiters.com/acme/1",
            "https://acme.greenhouse.io/jobs/1",
            "https://jobs.lever.co/acme/1",
            "https://propertyfinder.teamtailor.com/jobs/1",
            "https://acme.workable.com/j/1",
        ],
    )
    def test_radarak_ats_hosts_send(self, monkeypatch, link):
        calls = _capture_post(monkeypatch, FakeResponse())
        job = dict(JOB, source="radarak", link=link)
        assert send(job) is True
        assert len(calls) == 1

    def test_radarak_link_to_allowlisted_host_sends(self, monkeypatch):
        # Radarak links that point back at a shipped board (e.g. a
        # LinkedIn posting) still pass via ALLOWED_HOSTS.
        calls = _capture_post(monkeypatch, FakeResponse())
        job = dict(JOB, source="radarak",
                   link="https://eg.linkedin.com/jobs/view/123456")
        assert send(job) is True
        assert len(calls) == 1

    @pytest.mark.parametrize(
        "link",
        [
            "https://evil.com/phish",
            "https://careers.example.com/job/1",  # employer's OWN domain: dropped (trade-off, see notifier.py)
            "https://myworkdayjobs.com.evil.com/job/1",  # suffix trick, not a real ATS host
        ],
    )
    def test_radarak_non_ats_host_dropped(self, monkeypatch, capsys, link):
        calls = _capture_post(monkeypatch, FakeResponse())
        job = dict(JOB, source="radarak", link=link)
        assert send(job) is False
        assert calls == []
        assert "DROPPED" in capsys.readouterr().out

    def test_same_employer_link_dropped_for_other_sources(self, monkeypatch, capsys):
        calls = _capture_post(monkeypatch, FakeResponse())
        job = dict(JOB, source="linkedin",
                   link="https://hitachi.wd1.myworkdayjobs.com/job/1")
        assert send(job) is False
        assert calls == []
        assert "DROPPED" in capsys.readouterr().out

    def test_radarak_plain_http_link_dropped(self, monkeypatch, capsys):
        calls = _capture_post(monkeypatch, FakeResponse())
        job = dict(JOB, source="radarak",
                   link="http://hitachi.wd1.myworkdayjobs.com/job/1")
        assert send(job) is False
        assert calls == []


# ---------------------------------------------------------------------------
# ranked alerts: the Matched line shows which
# optional phrases hit ("skills you have"), on the SAME line, capped
# so the message stays phone-readable. Format decided 2026-12-08:
#   🎯 Matched: it support (score 14) · also: active directory, vmware
# No missing-skills list: with 20 optional phrases a full missing
# list would be noise in every alert.
# ---------------------------------------------------------------------------
def test_format_message_shows_optional_hits_on_matched_line():
    job = dict(JOB, matched_phrase="it support", score=14,
               optional_hits=["active directory", "vmware"])
    msg = format_message(job)
    assert "🎯 Matched: it support (score 14) · also: active directory, vmware" in msg
    # Still exactly one Matched line — no extra line added.
    assert msg.count("Matched:") == 1


def test_format_message_without_optional_hits_is_unchanged():
    job = dict(JOB, matched_phrase="it support", score=10, optional_hits=[])
    msg = format_message(job)
    assert "🎯 Matched: it support (score 10)" in msg
    assert "also:" not in msg


def test_format_message_without_optional_hits_key_is_unchanged():
    # Old jobs / jobs matched before this change carry no key at all.
    msg = format_message(JOB)
    assert "🎯 Matched: it support (score 3)" in msg
    assert "also:" not in msg


def test_format_message_includes_description_only_hits():
    # Optional phrases found ONLY in the description
    # join the same skills line (title hits first, then description
    # hits, each in profile order).
    job = dict(JOB, matched_phrase="it support", score=15,
               optional_hits=["active directory"],
               desc_optional_hits=["vmware", "dns"])
    msg = format_message(job)
    assert "🎯 Matched: it support (score 15) · also: active directory, vmware, dns" in msg


def test_format_message_caps_long_skills_list():
    # At most 5 phrases shown, then a count — a long title must not
    # turn the alert into a wall of skills.
    hits = ["active directory", "windows server", "vmware", "hyper v",
            "network", "cisco", "dns"]
    job = dict(JOB, matched_phrase="it support", score=24, optional_hits=hits)
    msg = format_message(job)
    assert "also: active directory, windows server, vmware, hyper v, network +2 more" in msg
    assert "cisco" not in msg
    assert "dns" not in msg


def test_format_message_strips_control_chars_from_title():
    # A crafted title with a newline + fake
    # "Ref:" line must not render as forged extra lines from the
    # trusted bot. The real ref line stays intact.
    job = dict(JOB, title="IT Support Engineer\n🔖 Ref: deadbeef", ref="a1b2c3d4")
    lines = format_message(job).split("\n")
    assert lines[0].startswith("🆕 IT Support Engineer")
    assert not any(line == "🔖 Ref: deadbeef" for line in lines)
    assert "🔖 Ref: a1b2c3d4" in lines
