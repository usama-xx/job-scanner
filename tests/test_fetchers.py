"""Fetcher tests — OFFLINE. All parsing runs against saved real HTML fixtures
in tests/fixtures/; no network is touched by any test in this file.

Fixtures (provenance):
- linkedin_it_support.html: real guest-search page fetched live 2026-12-08
  (keywords="IT Support", location=Egypt, geoId=106155005, f_TPR=r86400),
  HTTP 200, 270 KB, 52 job cards.
- linkedin_429.html: real LinkedIn anti-bot response to a rapid repeat
  request (HTTP 429, JS-challenge page, 0 job cards), fetched 2026-12-08.
- wuzzuf_search.html: real Wuzzuf search page, Wayback snapshot
  2026-06-22 (live site is Cloudflare-blocked from this VM, see the
  Wuzzuf module docstring); 15 job cards, same card structure as the
  live page text verified 2026-12-08.

TDD note: these tests were written before the implementation modules
(core/fetch.py, rewritten fetchers) existed and watched failing first.
"""
import datetime
import sys
from pathlib import Path
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core import fetch as fetch_mod  # noqa: E402
from core.fetch import FetchError, fetch_html, get_session  # noqa: E402

FIXTURES = Path(__file__).resolve().parent / "fixtures"


def _read(name):
    return (FIXTURES / name).read_text(encoding="utf-8", errors="replace")


# ---------------------------------------------------------------- fetch.py ---

class TestGetSession:
    def test_retries_429_and_5xx_three_attempts_with_backoff(self):
        session = get_session()
        adapter = session.get_adapter("https://www.linkedin.com/")
        retry = adapter.max_retries
        assert retry.total == 3
        assert retry.backoff_factor > 0
        assert 429 in retry.status_forcelist
        assert 500 in retry.status_forcelist
        assert 503 in retry.status_forcelist

    def test_sends_a_current_browser_user_agent(self):
        session = get_session()
        ua = session.headers.get("User-Agent", "")
        assert "Chrome/" in ua
        assert "Chrome/120" not in ua  # stale UA from the old code (H8/M8)


class TestFetchHtml:
    def _mock_session(self, status=200, body=b"<html></html>", headers=None):
        resp = mock.Mock()
        resp.status_code = status
        resp.headers = headers or {}
        resp.encoding = "utf-8"
        resp.iter_content = mock.Mock(return_value=[body])
        session = mock.Mock()
        session.get.return_value = resp
        return session

    def test_returns_body_on_200(self):
        session = self._mock_session(body=b"<html>ok</html>")
        assert fetch_html(session, "https://example.com/") == "<html>ok</html>"

    def test_raises_fetch_error_on_non_200(self):
        session = self._mock_session(status=429, body=b"slow down")
        with pytest.raises(FetchError) as exc:
            fetch_html(session, "https://example.com/")
        assert exc.value.status == 429

    def test_raises_fetch_error_on_403(self):
        session = self._mock_session(status=403, body=b"blocked")
        with pytest.raises(FetchError):
            fetch_html(session, "https://example.com/")

    def test_rejects_non_https_url(self):
        session = self._mock_session()
        with pytest.raises(FetchError):
            fetch_html(session, "http://example.com/")

    def test_rejects_url_with_credentials(self):
        session = self._mock_session()
        with pytest.raises(FetchError):
            fetch_html(session, "https://user:pass@example.com/")

    def test_enforces_response_size_cap(self):
        big = b"x" * (fetch_mod.MAX_BYTES + 1)
        session = self._mock_session(body=big)
        with pytest.raises(FetchError):
            fetch_html(session, "https://example.com/")

    def test_passes_params_and_timeout_through(self):
        session = self._mock_session()
        fetch_html(session, "https://example.com/", params={"q": "x"}, timeout=7)
        _, kwargs = session.get.call_args
        assert kwargs["params"] == {"q": "x"}
        assert kwargs["timeout"] == 7

    def test_same_domain_redirect_is_followed(self):
        # Review fix L6 (2026-12-08): redirects are re-validated per
        # hop; a hop that stays on the same registrable domain is fine.
        resp = self._mock_session(body=b"<html>ok</html>").get.return_value
        resp.history = [mock.Mock(url="https://example.com/redirected")]
        resp.url = "https://example.com/final"
        session = mock.Mock()
        session.get.return_value = resp
        assert fetch_html(session, "https://example.com/") == "<html>ok</html>"

    def test_cross_domain_redirect_raises(self):
        resp = self._mock_session(body=b"<html>ok</html>").get.return_value
        resp.history = [mock.Mock(url="https://evil.com/landing")]
        resp.url = "https://evil.com/landing"
        session = mock.Mock()
        session.get.return_value = resp
        with pytest.raises(FetchError):
            fetch_html(session, "https://example.com/")

    def test_http_redirect_hop_raises(self):
        # Review fix R1 (2026-12-08): a real `requests` response
        # holds in `history` the URLs that were REQUESTED, so an http
        # URL can only appear in history[1:] — after a downgrade
        # already happened (the first downgrade shows only in
        # resp.url, covered by test_http_downgrade_as_final_url_raises).
        # The old mock put the http URL in history[0], a shape a real
        # response never produces.
        resp = self._mock_session(body=b"<html>ok</html>").get.return_value
        resp.history = [
            mock.Mock(url="https://example.com/a"),
            mock.Mock(url="http://example.com/b"),
        ]
        resp.url = "https://example.com/c"
        session = mock.Mock()
        session.get.return_value = resp
        with pytest.raises(FetchError):
            fetch_html(session, "https://example.com/")

    def test_multi_label_suffix_sites_are_different_sites(self):
        # Review fix R1 (2026-12-08): the last-two-labels rule judged
        # evil.co.uk and example.co.uk the "same site" (both "co.uk").
        resp = self._mock_session(body=b"<html>ok</html>").get.return_value
        resp.history = [mock.Mock(url="https://www.example.co.uk/a")]
        resp.url = "https://evil.co.uk/x"
        session = mock.Mock()
        session.get.return_value = resp
        with pytest.raises(FetchError):
            fetch_html(session, "https://www.example.co.uk/")

    def test_same_site_co_uk_redirect_is_followed(self):
        resp = self._mock_session(body=b"<html>ok</html>").get.return_value
        resp.history = [mock.Mock(url="https://www.example.co.uk/a")]
        resp.url = "https://example.co.uk/b"
        session = mock.Mock()
        session.get.return_value = resp
        assert fetch_html(session, "https://www.example.co.uk/") == "<html>ok</html>"

    def test_http_downgrade_as_final_url_raises(self):
        # Every URL in the redirect chain is scheme-checked,
        # including the final one — an http downgrade arriving as the
        # final URL must raise, not pass.
        resp = self._mock_session(body=b"<html>ok</html>").get.return_value
        resp.history = []
        resp.url = "http://example.com/final"
        session = mock.Mock()
        session.get.return_value = resp
        with pytest.raises(FetchError):
            fetch_html(session, "https://example.com/")

    def test_final_url_with_credentials_raises(self):
        # Every chain URL is credential-checked, including the final
        # one — credentials in the final URL must raise.
        resp = self._mock_session(body=b"<html>ok</html>").get.return_value
        resp.history = []
        resp.url = "https://user:pass@example.com/final"
        session = mock.Mock()
        session.get.return_value = resp
        with pytest.raises(FetchError):
            fetch_html(session, "https://example.com/")

    def test_detour_through_other_domain_and_back_raises(self):
        # Every hop's domain is checked — a chain that hops to
        # evil.example and back to example.com must raise.
        resp = self._mock_session(body=b"<html>ok</html>").get.return_value
        resp.history = [
            mock.Mock(url="https://evil.example/landing"),
            mock.Mock(url="https://example.com/back"),
        ]
        resp.url = "https://example.com/back"
        session = mock.Mock()
        session.get.return_value = resp
        with pytest.raises(FetchError):
            fetch_html(session, "https://example.com/")

    def test_response_is_closed_on_error(self):
        # Review fix L4 (2026-12-08): the response is closed on the
        # oversize / non-200 paths too, not just on success.
        session = self._mock_session(status=429, body=b"slow down")
        resp = session.get.return_value
        with pytest.raises(FetchError):
            fetch_html(session, "https://example.com/")
        resp.close.assert_called_once()


# ------------------------------------------------------------- LinkedIn -----

class TestLinkedInParsing:
    def test_parses_all_cards_from_real_fixture(self):
        from core.linkedin_jobs import parse_jobs
        jobs = parse_jobs(_read("linkedin_it_support.html"))
        assert len(jobs) == 52

    def test_first_card_fields_match_real_markup(self):
        from core.linkedin_jobs import parse_jobs
        jobs = parse_jobs(_read("linkedin_it_support.html"))
        first = jobs[0]
        assert first["title"] == "GTI | Sr. Associate - IT Help Desk | PCI"
        assert first["company"] == "Sutherland"
        assert first["link"] == (
            "https://eg.linkedin.com/jobs/view/"
            "gti-sr-associate-it-help-desk-pci-at-sutherland-4498156750"
        )
        assert first["location"] == "Alexandria, Alexandria, Egypt"
        assert first["posted_date"] == "2026-12-07"
        assert first["source"] == "linkedin"

    def test_every_card_has_contract_keys_and_eg_link(self):
        from core.linkedin_jobs import parse_jobs
        jobs = parse_jobs(_read("linkedin_it_support.html"))
        for job in jobs:
            assert set(job) == {
                "title", "company", "link", "source", "location", "posted_date",
            }
            assert job["source"] == "linkedin"
            assert job["link"].startswith("https://eg.linkedin.com/jobs/view/")
            assert job["posted_date"] is not None  # ISO date from <time datetime>

    def test_429_challenge_page_yields_no_cards(self):
        from core.linkedin_jobs import parse_jobs
        assert parse_jobs(_read("linkedin_429.html")) == []

    def test_empty_page_yields_no_jobs(self):
        from core.linkedin_jobs import parse_jobs
        assert parse_jobs("<html><body></body></html>") == []


class TestLinkedInPagination:
    def test_builds_start_param_pages_and_stops_when_empty(self):
        from core import linkedin_jobs
        pages = [_read("linkedin_it_support.html"), "<html></html>"]
        seen_urls = []

        def fake_fetch(session, url, params=None, timeout=None):
            seen_urls.append(dict(params or {}))
            return pages.pop(0)

        with mock.patch.object(linkedin_jobs, "fetch_html", side_effect=fake_fetch):
            jobs = linkedin_jobs.fetch_jobs("IT Support", session=mock.Mock(),
                                            max_pages=3, page_delay=0)
        assert len(jobs) == 52
        assert seen_urls[0]["start"] == 0
        assert seen_urls[1]["start"] == 25
        assert len(seen_urls) == 2  # stopped after the empty page
        # Default window is r3600 (1h, freshness by design — owner
        # decision 2026-12-08); r86400 is for backfill only.
        assert seen_urls[0]["f_TPR"] == "r3600"

    def test_window_parameter_passes_backfill_window_through(self):
        from core import linkedin_jobs
        seen_urls = []

        def fake_fetch(session, url, params=None, timeout=None):
            seen_urls.append(dict(params or {}))
            return "<html></html>"

        with mock.patch.object(linkedin_jobs, "fetch_html", side_effect=fake_fetch):
            linkedin_jobs.fetch_jobs("IT Support", session=mock.Mock(),
                                     max_pages=1, page_delay=0,
                                     window="r86400")
        assert seen_urls[0]["f_TPR"] == "r86400"

    def test_caps_pages_at_max_pages(self):
        from core import linkedin_jobs

        def fake_fetch(session, url, params=None, timeout=None):
            return _read("linkedin_it_support.html")

        with mock.patch.object(linkedin_jobs, "fetch_html", side_effect=fake_fetch):
            jobs = linkedin_jobs.fetch_jobs("IT Support", session=mock.Mock(),
                                            max_pages=3, page_delay=0)
        # same 52 cards on every page -> deduped by link, fetch called 3x
        assert len(jobs) == 52

    def test_returns_partial_results_when_a_later_page_fails(self):
        from core import linkedin_jobs
        calls = {"n": 0}

        def fake_fetch(session, url, params=None, timeout=None):
            calls["n"] += 1
            if calls["n"] == 1:
                return _read("linkedin_it_support.html")
            raise FetchError("rate limited", status=429, url=url)

        with mock.patch.object(linkedin_jobs, "fetch_html", side_effect=fake_fetch):
            jobs = linkedin_jobs.fetch_jobs("IT Support", session=mock.Mock(),
                                            max_pages=3, page_delay=0)
        assert len(jobs) == 52  # page-1 jobs kept, failure logged not raised

    def test_fetch_error_on_first_page_raises(self):
        # Review fix (2026-12-08, security M2 / code H3): a failed
        # first page RAISES FetchError (like Tanqeeb) so the caller
        # can tell "LinkedIn is blocked" from "no jobs today". The
        # old behaviour (return []) counted a blocked source as
        # healthy, sent no alert, and advanced the backfill baseline.
        from core import linkedin_jobs
        with mock.patch.object(linkedin_jobs, "fetch_html",
                               side_effect=FetchError("blocked", status=403,
                                                      url="https://x/")):
            with pytest.raises(FetchError):
                linkedin_jobs.fetch_jobs("IT Support", session=mock.Mock(),
                                         max_pages=3, page_delay=0)


# --------------------------------------------------------------- Wuzzuf -----

class TestWuzzufParsing:
    def test_parses_all_cards_from_real_fixture(self):
        from core.wuzzuf import parse_jobs
        jobs = parse_jobs(_read("wuzzuf_search.html"))
        assert len(jobs) == 15

    def test_company_comes_from_careers_link_not_first_anchor(self):
        from core.wuzzuf import parse_jobs
        jobs = parse_jobs(_read("wuzzuf_search.html"))
        first = jobs[0]
        assert first["title"] == "Cost Accountant ( E-Commerce )"
        assert first["company"] == "El Tawheed We El Noor - التوحيد والنور"
        assert first["link"].startswith("https://wuzzuf.net/jobs/p/")
        assert first["location"] == "Giza, Egypt"
        assert first["source"] == "wuzzuf"

    def test_hyphenated_company_names_are_not_mangled(self):
        from core.wuzzuf import parse_jobs
        jobs = parse_jobs(_read("wuzzuf_search.html"))
        # inner " - " separator between English and Arabic names is kept;
        # only the trailing " -" separator is stripped.
        assert jobs[0]["company"] == "El Tawheed We El Noor - التوحيد والنور"
        assert jobs[1]["company"] == "AlMaraag for Real Estate Development"

    def test_confidential_job_has_company_none_never_wuzzuf(self):
        from core.wuzzuf import parse_jobs
        jobs = parse_jobs(_read("wuzzuf_search.html"))
        it_specialist = [j for j in jobs if j["title"] == "IT Specialist"][0]
        assert it_specialist["company"] is None
        assert all(j["company"] != "Wuzzuf" for j in jobs)

    def test_every_card_has_contract_keys(self):
        from core.wuzzuf import parse_jobs
        jobs = parse_jobs(_read("wuzzuf_search.html"))
        for job in jobs:
            assert set(job) == {
                "title", "company", "link", "source", "location", "posted_date",
            }
            assert job["source"] == "wuzzuf"
            # Links are kept verbatim; some carry a country prefix
            # (e.g. https://wuzzuf.net/saudi/jobs/p/...) — the stable
            # part is "/jobs/p/<id>-<slug>".
            assert "/jobs/p/" in job["link"]
            assert job["link"].startswith("https://wuzzuf.net/")

    def test_relative_posted_dates_become_iso_dates(self):
        from core.wuzzuf import parse_jobs
        today = datetime.date(2026, 12, 8)
        jobs = parse_jobs(_read("wuzzuf_search.html"), today=today)
        by_title = {j["title"]: j for j in jobs}
        assert by_title["Cost Accountant ( E-Commerce )"]["posted_date"] == "2026-12-08"
        assert by_title["Production Manager - Custom Furniture"]["posted_date"] == "2026-12-08"

    def test_relative_date_parser(self):
        from core.wuzzuf import _relative_to_iso
        today = datetime.date(2026, 12, 8)
        assert _relative_to_iso("49 minutes ago", today) == "2026-12-08"
        assert _relative_to_iso("2 hours ago", today) == "2026-12-08"
        assert _relative_to_iso("1 day ago", today) == "2026-12-07"
        assert _relative_to_iso("3 days ago", today) == "2026-12-05"
        assert _relative_to_iso("2 weeks ago", today) == "2026-11-24"
        assert _relative_to_iso("garbage", today) is None


class TestWuzzufFetch:
    def test_raises_on_error_page_instead_of_parsing_it(self):
        from core import wuzzuf
        with mock.patch.object(wuzzuf, "fetch_html",
                               side_effect=FetchError("blocked", status=403,
                                                      url="https://wuzzuf.net/")):
            with pytest.raises(FetchError):
                wuzzuf.fetch_jobs("IT Support", session=mock.Mock())

    def test_fetches_one_page_only(self):
        # No page param exists in the live Wuzzuf HTML (verified from the
        # fixture: no link contains "page"; results load via JS infinite
        # scroll), so a plain scraper can only see page 1.
        from core import wuzzuf
        calls = []

        def fake_fetch(session, url, params=None, timeout=None):
            calls.append(params)
            return _read("wuzzuf_search.html")

        with mock.patch.object(wuzzuf, "fetch_html", side_effect=fake_fetch):
            jobs = wuzzuf.fetch_jobs("IT Support", session=mock.Mock())
        assert len(jobs) == 15
        assert len(calls) == 1
        assert calls[0] == {"q": "IT Support"}


# --------------------------------------------------------------- sources ----

def test_sources_registry_lists_only_shipped_sources():
    from core.sources import SOURCES
    names = [name for name, _ in SOURCES]
    assert names == ["linkedin", "wuzzuf", "tanqeeb", "radarak", "wuzzuf-sitemap"]  # naukrigulf/indeed/bayt/apply-edge/referso blocked; wuzzuf-sitemap wired 2026-12-08 (daily safety net, diff-gated)
    for _, fn in SOURCES:
        assert callable(fn)
