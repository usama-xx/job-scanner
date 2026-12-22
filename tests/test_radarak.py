"""Radarak fetcher tests — OFFLINE. Parsing runs against a saved real JSON
fixture in tests/fixtures/; no network is touched by any test in this file.

Fixture (provenance):
- radarak_jobs.json: EXCERPT of 5 verbatim records from the live static
  file https://radarak.online/data/jobs.json (fetched 2026-12-08, HTTP 200,
  2,631,003 bytes, 6,682 jobs; file regenerated daily, generated_at
  2026-12-07T15:30:21Z). The full file is too big to vendor (2.6 MB),
  so the fixture keeps 5 real records covering the filter branches:
  2 Egypt "IT Support" hits, 1 Egypt "Help Desk" hit, 1 Egypt
  non-support title, 1 non-Egypt support title (Riyadh).
  Record fields: id, t (title), c (company), l (location),
  co (countries), p (posted date, ISO), u (original posting URL).

TDD note: these tests were written before core/radarak.py existed and
watched failing first (ModuleNotFoundError).
"""
import json
import sys
from pathlib import Path
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.fetch import FetchError, fetch_html  # noqa: E402
import core.fetch as fetch_mod  # noqa: E402

FIXTURES = Path(__file__).resolve().parent / "fixtures"


def _load(name):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


@pytest.fixture(autouse=True)
def _reset_radarak_cache():
    # The fetcher caches jobs.json per process (one download per run);
    # reset it so tests cannot leak a warm cache into each other.
    # The cache holds the failure too, so reset both.
    import core.radarak as radarak_mod

    radarak_mod._JOBS_CACHE["data"] = None
    radarak_mod._JOBS_CACHE["error"] = None
    yield
    radarak_mod._JOBS_CACHE["data"] = None
    radarak_mod._JOBS_CACHE["error"] = None


class TestRadarakParsing:
    def test_it_support_returns_egypt_matches_only(self):
        from core.radarak import parse_jobs
        jobs = parse_jobs(_load("radarak_jobs.json"), "IT Support")
        assert len(jobs) == 2
        assert {(j["title"], j["company"]) for j in jobs} == {
            ("IT Support", "Hitachi"),
            ("IT Support Engineer", "Property Finder"),
        }

    def test_first_match_fields_match_real_record(self):
        from core.radarak import parse_jobs
        jobs = parse_jobs(_load("radarak_jobs.json"), "IT Support")
        hitachi = [j for j in jobs if j["company"] == "Hitachi"][0]
        assert hitachi["title"] == "IT Support"
        assert hitachi["location"] == "Cairo, Egypt"
        assert hitachi["posted_date"] == "2026-11-23"
        assert hitachi["link"].startswith(
            "https://hitachi.wd1.myworkdayjobs.com/")
        assert hitachi["source"] == "radarak"

    def test_keyword_matching_is_case_insensitive(self):
        from core.radarak import parse_jobs
        data = _load("radarak_jobs.json")
        assert len(parse_jobs(data, "it support")) == 2
        assert len(parse_jobs(data, "HELP DESK")) == 1

    def test_help_desk_match(self):
        from core.radarak import parse_jobs
        jobs = parse_jobs(_load("radarak_jobs.json"), "Help Desk")
        assert len(jobs) == 1
        assert jobs[0]["company"] == "Sutherland"
        assert jobs[0]["location"] == "Alexandria, Alexandria Governorate, Egypt"

    def test_non_egypt_support_job_is_excluded_by_country(self):
        from core.radarak import parse_jobs
        # The Riyadh "Technical Support Engineer" record must not match:
        # country filter, not just title, decides.
        assert parse_jobs(_load("radarak_jobs.json"), "Technical Support") == []

    def test_every_job_has_contract_keys(self):
        from core.radarak import parse_jobs
        jobs = parse_jobs(_load("radarak_jobs.json"), "IT Support")
        for job in jobs:
            assert set(job) == {
                "title", "company", "link", "source", "location", "posted_date",
            }
            assert job["source"] == "radarak"
            assert job["link"].startswith("https://")

    def test_empty_list_yields_no_jobs(self):
        from core.radarak import parse_jobs
        assert parse_jobs([], "IT Support") == []


class TestRadarakFetch:
    def test_fetches_static_json_and_filters_by_keyword(self):
        from core import radarak
        fixture_text = (FIXTURES / "radarak_jobs.json").read_text(encoding="utf-8")
        seen = {}

        def fake_fetch(session, url, params=None, timeout=None, max_bytes=None):
            seen["url"] = url
            seen["max_bytes"] = max_bytes
            return fixture_text

        with mock.patch.object(radarak, "fetch_html", side_effect=fake_fetch):
            jobs = radarak.fetch_jobs("IT Support", session=mock.Mock())
        assert len(jobs) == 2
        assert seen["url"] == "https://radarak.online/data/jobs.json"
        # The live file is ~2.6 MB, over the 2 MB default cap — the
        # fetcher must pass an explicit larger bound (see fetch_html).
        assert seen["max_bytes"] is not None
        assert seen["max_bytes"] > fetch_mod.MAX_BYTES

    def test_second_call_reuses_downloaded_file(self):
        # One hourly run is one process and calls fetch_jobs once per
        # keyword: the 2.6 MB file must be downloaded once, not 25 times.
        from core import radarak

        fixture_text = (FIXTURES / "radarak_jobs.json").read_text(encoding="utf-8")
        fake = mock.Mock(return_value=fixture_text)
        with mock.patch.object(radarak, "fetch_html", side_effect=fake):
            radarak.fetch_jobs("IT Support", session=mock.Mock())
            radarak.fetch_jobs("Help Desk", session=mock.Mock())
        assert fake.call_count == 1

    def test_raises_on_error_page_instead_of_parsing_it(self):
        from core import radarak
        with mock.patch.object(radarak, "fetch_html",
                               side_effect=FetchError("blocked", status=403,
                                                      url="https://radarak.online/")):
            with pytest.raises(FetchError):
                radarak.fetch_jobs("IT Support", session=mock.Mock())

    def test_failed_download_is_cached_across_keywords(self):
        # Review fix M4 (2026-12-08): a failed download used to be
        # retried once per keyword (~25 x 2.6 MB per run). The cached
        # failure re-raises without another download.
        from core import radarak
        fake = mock.Mock(side_effect=FetchError("down", status=503,
                                                url="https://radarak.online/"))
        with mock.patch.object(radarak, "fetch_html", side_effect=fake):
            with pytest.raises(FetchError):
                radarak.fetch_jobs("IT Support", session=mock.Mock())
            with pytest.raises(FetchError):
                radarak.fetch_jobs("Help Desk", session=mock.Mock())
        assert fake.call_count == 1

    def test_malformed_json_raises_and_is_cached(self):
        # Review fix (2026-12-08, security M2): malformed jobs.json is
        # a broken source, not a quiet day — it must raise (and not
        # re-download per keyword), not return [].
        from core import radarak
        fake = mock.Mock(return_value="{not valid json")
        with mock.patch.object(radarak, "fetch_html", side_effect=fake):
            with pytest.raises(FetchError):
                radarak.fetch_jobs("IT Support", session=mock.Mock())
            with pytest.raises(FetchError):
                radarak.fetch_jobs("Help Desk", session=mock.Mock())
        assert fake.call_count == 1


class TestFetchHtmlMaxBytesOverride:
    def _mock_session(self, body):
        resp = mock.Mock()
        resp.status_code = 200
        resp.headers = {}
        resp.encoding = "utf-8"
        resp.iter_content = mock.Mock(return_value=[body])
        session = mock.Mock()
        session.get.return_value = resp
        return session

    def test_default_cap_still_rejects_oversize_body(self):
        big = b"x" * (fetch_mod.MAX_BYTES + 1)
        with pytest.raises(FetchError):
            fetch_html(self._mock_session(big), "https://example.com/")

    def test_explicit_larger_cap_accepts_the_same_body(self):
        big = b"x" * (fetch_mod.MAX_BYTES + 1)
        body = fetch_html(self._mock_session(big), "https://example.com/",
                          max_bytes=4 * 1024 * 1024)
        assert len(body) == len(big)

    def test_explicit_cap_is_still_enforced(self):
        big = b"x" * (5 * 1024 * 1024)
        with pytest.raises(FetchError):
            fetch_html(self._mock_session(big), "https://example.com/",
                       max_bytes=4 * 1024 * 1024)
