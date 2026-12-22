"""Tanqeeb fetcher tests — OFFLINE. Parsing runs against a saved real HTML
fixture in tests/fixtures/; no network is touched by any test in this file.

Fixture (provenance):
- tanqeeb_search.html: real Tanqeeb Egypt search page fetched live
  2026-12-08 (https://egypt.tanqeeb.com/en/jobs/search?keywords=IT+Support,
  HTTP 200, 612 KB, 20 job cards). Card structure: one
  <article class="card-list-item"> per job, fields in data-* attributes
  (data-job-name/company/location/date/url) with visible elements as
  fallback. Note the fixture also shows Tanqeeb is an aggregator:
  data-job-source is Wuzzuf (9 cards), Naukri Gulf (3), Bayt (3),
  LinkedIn (2), Gulf Talnet (2), Tanqeeb.com (1) — the same job can
  therefore appear here AND on another source with a different link,
  so cross-source dedup must match on title+company, not link.

TDD note: these tests were written before core/tanqeeb.py existed and
watched failing first (ModuleNotFoundError).
"""
import datetime
import sys
from pathlib import Path
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.fetch import FetchError  # noqa: E402

FIXTURES = Path(__file__).resolve().parent / "fixtures"


def _read(name):
    return (FIXTURES / name).read_text(encoding="utf-8", errors="replace")


class TestTanqeebParsing:
    def test_parses_all_cards_from_real_fixture(self):
        from core.tanqeeb import parse_jobs
        jobs = parse_jobs(_read("tanqeeb_search.html"))
        assert len(jobs) == 20

    def test_first_card_fields_match_real_markup(self):
        from core.tanqeeb import parse_jobs
        jobs = parse_jobs(_read("tanqeeb_search.html"))
        first = jobs[0]
        assert first["title"] == "IT Support Specialist"
        assert first["company"] == "zone mart"
        assert first["link"] == (
            "https://egypt.tanqeeb.com/jobs-in-egypt/all/jobs/021269155.html"
        )
        assert first["location"] == "Egypt - Giza"
        assert first["posted_date"] == "2026-09-27"
        assert first["source"] == "tanqeeb"

    def test_every_card_has_contract_keys_and_tanqeeb_link(self):
        from core.tanqeeb import parse_jobs
        jobs = parse_jobs(_read("tanqeeb_search.html"))
        for job in jobs:
            assert set(job) == {
                "title", "company", "link", "source", "location", "posted_date",
            }
            assert job["source"] == "tanqeeb"
            assert job["link"].startswith("https://egypt.tanqeeb.com/")
            assert job["link"].endswith(".html")

    def test_absolute_dates_become_iso_dates(self):
        from core.tanqeeb import parse_jobs
        jobs = parse_jobs(_read("tanqeeb_search.html"))
        # "IT Support Specialist" appears several times with different
        # dates, so pin the card by company, not title alone.
        zone_mart = [j for j in jobs if j["company"] == "zone mart"][0]
        assert zone_mart["title"] == "IT Support Specialist"
        assert zone_mart["posted_date"] == "2026-09-27"

    def test_relative_dates_become_iso_dates(self):
        from core.tanqeeb import parse_jobs
        today = datetime.date(2026, 12, 8)
        jobs = parse_jobs(_read("tanqeeb_search.html"), today=today)
        # The fixture has one "Yesterday" card.
        assert any(j["posted_date"] == "2026-12-07" for j in jobs)

    def test_date_parser(self):
        from core.tanqeeb import _parse_date
        today = datetime.date(2026, 12, 8)
        assert _parse_date("27 September 2026", today) == "2026-09-27"
        assert _parse_date("23 November 2026", today) == "2026-11-23"
        assert _parse_date("Yesterday", today) == "2026-12-07"
        assert _parse_date("Today", today) == "2026-12-08"
        assert _parse_date("21 hours ago", today) == "2026-12-08"
        assert _parse_date("2 days ago", today) == "2026-12-06"
        assert _parse_date("3 weeks ago", today) == "2026-11-17"
        assert _parse_date("garbage", today) is None
        assert _parse_date("", today) is None
        assert _parse_date(None, today) is None

    def test_empty_page_yields_no_jobs(self):
        from core.tanqeeb import parse_jobs
        assert parse_jobs("<html><body></body></html>") == []

    def test_card_without_data_attributes_falls_back_to_visible_text(self):
        from core.tanqeeb import parse_jobs
        html = """
        <html><body><article class="card-list-item">
          <div class="search-job-card-top">
            <h2 class="search-job-title"><a href="/jobs-in-egypt/all/jobs/099999999.html">
              IT Support Engineer</a></h2>
            <div class="search-job-meta-line">
              <span class="search-job-workplace-location">On-site - Egypt - Alexandria</span>
              <span class="search-job-date">5 December 2026</span>
            </div>
          </div>
          <div class="search-job-footer">
            <div class="search-job-company-name"><a href="/c/1-x">Acme Corp</a></div>
          </div>
        </article></body></html>
        """
        jobs = parse_jobs(html)
        assert len(jobs) == 1
        assert jobs[0]["title"] == "IT Support Engineer"
        assert jobs[0]["company"] == "Acme Corp"
        assert jobs[0]["location"] == "Egypt - Alexandria"
        assert jobs[0]["posted_date"] == "2026-12-05"
        assert jobs[0]["link"] == (
            "https://egypt.tanqeeb.com/jobs-in-egypt/all/jobs/099999999.html"
        )


class TestTanqeebFetch:
    def test_searches_most_recent_first_and_paginates_until_empty(self):
        from core import tanqeeb
        pages = [_read("tanqeeb_search.html"), "<html></html>"]
        seen = []

        def fake_fetch(session, url, params=None, timeout=None):
            seen.append((url, dict(params or {})))
            return pages.pop(0)

        with mock.patch.object(tanqeeb, "fetch_html", side_effect=fake_fetch):
            jobs = tanqeeb.fetch_jobs("IT Support", session=mock.Mock(),
                                      max_pages=3)
        assert len(jobs) == 20
        assert len(seen) == 2  # stopped after the empty page
        assert seen[0][1]["keywords"] == "IT Support"
        assert seen[0][1]["order_by"] == "most_recent"
        assert "/page/2" in seen[1][0]
        assert seen[1][1]["keywords"] == "IT Support"

    def test_caps_pages_at_max_pages_and_dedupes_by_link(self):
        from core import tanqeeb

        def fake_fetch(session, url, params=None, timeout=None):
            return _read("tanqeeb_search.html")

        with mock.patch.object(tanqeeb, "fetch_html", side_effect=fake_fetch):
            jobs = tanqeeb.fetch_jobs("IT Support", session=mock.Mock(),
                                      max_pages=3)
        # Same 20 cards on every page -> deduped by link.
        assert len(jobs) == 20

    def test_raises_on_first_page_error_instead_of_parsing_it(self):
        from core import tanqeeb
        with mock.patch.object(tanqeeb, "fetch_html",
                               side_effect=FetchError("blocked", status=403,
                                                      url="https://egypt.tanqeeb.com/")):
            with pytest.raises(FetchError):
                tanqeeb.fetch_jobs("IT Support", session=mock.Mock())

    def test_returns_partial_results_when_a_later_page_fails(self):
        from core import tanqeeb
        calls = {"n": 0}

        def fake_fetch(session, url, params=None, timeout=None):
            calls["n"] += 1
            if calls["n"] == 1:
                return _read("tanqeeb_search.html")
            raise FetchError("rate limited", status=429, url=url)

        with mock.patch.object(tanqeeb, "fetch_html", side_effect=fake_fetch):
            jobs = tanqeeb.fetch_jobs("IT Support", session=mock.Mock(),
                                      max_pages=3)
        assert len(jobs) == 20  # page-1 jobs kept, failure logged not raised
