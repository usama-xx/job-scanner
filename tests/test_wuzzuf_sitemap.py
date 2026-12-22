"""Wuzzuf sitemap tests — OFFLINE. No network is touched.

Fixtures (provenance):
- wuzzuf_sitemap_job_1_excerpt.xml: verbatim <url> entries copied from
  the real sitemap-job-1.xml (HTTP 200, ~1.5 MB, ~4,900 URLs, lastmod
  identical on all entries). The excerpt keeps the first 30 entries
  verbatim plus 3 verbatim slug-matching entries. The first 30 already
  contain 1 verbatim /saudi/ entry and 3 verbatim /internship/ entries,
  so the exclusion branches are exercised on real data. Total 33 entries.
  The full file is 1,475,090 B and is not vendored.
- wuzzuf_sitemap_index_synthetic.xml: small hand-built index in the
  shape of the real https://wuzzuf.net/sitemap.xml (38 children in the
  real file; this one keeps the job file, a talent file, the nested
  careers index and the saudi file) to test child selection/refusal.
- wuzzuf_sitemap_index_real_excerpt.xml: verbatim excerpt from the
  prober's saved wuzzuf-sitemap-index.xml (same fetch as above):
  entries 1-11 verbatim (incl. the job file #2 and the first talent
  file #11) plus entry 38 verbatim (the nested careers index). The
  first 10 entries alone contain neither a talent file nor the nested
  index, so those two are included explicitly. Replaces the old test
  that read the absolute path under
  /home/hatch/workspace/job-scanner-audit/ (review M4) — the suite
  is now self-contained on any checkout.
"""
import json
import sys
from pathlib import Path
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.fetch import FetchError  # noqa: E402

FIXTURES = Path(__file__).resolve().parent / "fixtures"


def _read(name):
    return (FIXTURES / name).read_text(encoding="utf-8")


def _two_job_file_index(first="1", second="2"):
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <sitemap><loc>https://wuzzuf.net/sitemap-job-{first}.xml</loc></sitemap>
  <sitemap><loc>https://wuzzuf.net/sitemap-talent-1.xml</loc></sitemap>
  <sitemap><loc>https://wuzzuf.net/sitemap-job-{second}.xml</loc></sitemap>
</sitemapindex>"""


def _n_job_file_index(*numbers):
    children = "".join(
        f"<sitemap><loc>https://wuzzuf.net/sitemap-job-{n}.xml</loc></sitemap>"
        for n in numbers
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        f"{children}\n</sitemapindex>"
    )


def _one_job_file_index(loc):
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <sitemap><loc>{loc}</loc></sitemap>
</sitemapindex>"""


class TestParseSitemapIndex:
    def test_returns_job_file_url(self):
        from core.wuzzuf_sitemap import parse_sitemap_index

        url = parse_sitemap_index(_read("wuzzuf_sitemap_index_synthetic.xml"))
        assert url == ["https://wuzzuf.net/sitemap-job-1.xml"]

    def test_returns_job_file_url_from_real_index_excerpt(self):
        # M4: vendored verbatim excerpt — no absolute path outside the
        # repo. The excerpt holds the job file, a talent file and the
        # nested careers index; only the job file is returned.
        from core.wuzzuf_sitemap import parse_sitemap_index

        xml = _read("wuzzuf_sitemap_index_real_excerpt.xml")
        assert "sitemap-talent-1.xml" in xml
        assert "careers/sitemap_index.xml" in xml
        assert parse_sitemap_index(xml) == [
            "https://wuzzuf.net/sitemap-job-1.xml"
        ]

    def test_returns_all_job_files_both_orderings(self):
        # M1: a split index must not silently drop a job file.
        from core.wuzzuf_sitemap import parse_sitemap_index

        assert parse_sitemap_index(_two_job_file_index("1", "2")) == [
            "https://wuzzuf.net/sitemap-job-1.xml",
            "https://wuzzuf.net/sitemap-job-2.xml",
        ]
        assert parse_sitemap_index(_two_job_file_index("2", "1")) == [
            "https://wuzzuf.net/sitemap-job-2.xml",
            "https://wuzzuf.net/sitemap-job-1.xml",
        ]

    def test_refuses_index_with_no_job_file(self):
        from core.wuzzuf_sitemap import parse_sitemap_index

        xml = """<?xml version="1.0" encoding="UTF-8"?>
<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <sitemap><loc>https://wuzzuf.net/sitemap-talent-1.xml</loc></sitemap>
  <sitemap><loc>https://wuzzuf.net/sitemap-company-1.xml</loc></sitemap>
</sitemapindex>"""
        with pytest.raises(FetchError):
            parse_sitemap_index(xml)

    def test_refuses_nested_index_child(self):
        # The real index lists https://wuzzuf.net/careers/sitemap_index.xml
        # (a nested sitemap index, not allowed per spec). It must never
        # be followed, and an index containing ONLY it has no job file.
        from core.wuzzuf_sitemap import parse_sitemap_index

        xml = """<?xml version="1.0" encoding="UTF-8"?>
<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <sitemap><loc>https://wuzzuf.net/careers/sitemap_index.xml</loc></sitemap>
</sitemapindex>"""
        with pytest.raises(FetchError):
            parse_sitemap_index(xml)

    def test_refuses_foreign_host_job_pattern(self):
        # An index is UNTRUSTED external data: a job-pattern <loc> on
        # another host must not be fetched.
        from core.wuzzuf_sitemap import parse_sitemap_index

        xml = """<?xml version="1.0" encoding="UTF-8"?>
<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <sitemap><loc>https://evil.example.com/sitemap-job-1.xml</loc></sitemap>
  <sitemap><loc>https://wuzzuf.net.evil.example.com/sitemap-job-1.xml</loc></sitemap>
</sitemapindex>"""
        with pytest.raises(FetchError):
            parse_sitemap_index(xml)

    def test_refuses_non_https_job_url(self):
        from core.wuzzuf_sitemap import parse_sitemap_index

        xml = """<?xml version="1.0" encoding="UTF-8"?>
<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <sitemap><loc>http://wuzzuf.net/sitemap-job-1.xml</loc></sitemap>
</sitemapindex>"""
        with pytest.raises(FetchError):
            parse_sitemap_index(xml)

    def test_refuses_index_with_more_than_three_job_files(self):
        # Security L1 (fix round 2026-12-08): a compromised index
        # listing e.g. 100 job files would force ~400 MB of fetching
        # (4 MiB cap each) until the workflow timeout kills the run.
        # Refuse the index (fail closed) past a small bound. The real
        # index lists exactly one job file today.
        from core.wuzzuf_sitemap import parse_sitemap_index

        with pytest.raises(FetchError):
            parse_sitemap_index(_n_job_file_index("1", "2", "3", "4"))

    def test_three_job_files_accepted(self):
        # The bound is 3: a legitimate split into three files still
        # parses (a split must never be half-ignored, review M1).
        from core.wuzzuf_sitemap import parse_sitemap_index

        assert parse_sitemap_index(_n_job_file_index("1", "2", "3")) == [
            "https://wuzzuf.net/sitemap-job-1.xml",
            "https://wuzzuf.net/sitemap-job-2.xml",
            "https://wuzzuf.net/sitemap-job-3.xml",
        ]

    def test_refuses_job_file_child_with_userinfo(self):
        # Security L2 (fix round 2026-12-08): index job-file children
        # get the same userinfo/port/query/fragment rejects as the
        # job-<loc> gate (_job_url_to_job), not scheme+host only.
        from core.wuzzuf_sitemap import parse_sitemap_index

        with pytest.raises(FetchError):
            parse_sitemap_index(_one_job_file_index(
                "https://user:pass@wuzzuf.net/sitemap-job-1.xml"))

    def test_refuses_job_file_child_with_non_default_port(self):
        from core.wuzzuf_sitemap import parse_sitemap_index

        with pytest.raises(FetchError):
            parse_sitemap_index(_one_job_file_index(
                "https://wuzzuf.net:8443/sitemap-job-1.xml"))

    def test_refuses_job_file_child_with_query(self):
        from core.wuzzuf_sitemap import parse_sitemap_index

        with pytest.raises(FetchError):
            parse_sitemap_index(_one_job_file_index(
                "https://wuzzuf.net/sitemap-job-1.xml?x=1"))

    def test_refuses_job_file_child_with_fragment(self):
        from core.wuzzuf_sitemap import parse_sitemap_index

        with pytest.raises(FetchError):
            parse_sitemap_index(_one_job_file_index(
                "https://wuzzuf.net/sitemap-job-1.xml#frag"))

    def test_accepts_job_file_child_with_default_port(self):
        # The default https port is still a plain wuzzuf.net URL.
        from core.wuzzuf_sitemap import parse_sitemap_index

        assert parse_sitemap_index(_one_job_file_index(
            "https://wuzzuf.net:443/sitemap-job-1.xml")) == [
            "https://wuzzuf.net:443/sitemap-job-1.xml"
        ]

    def test_malformed_index_xml_raises_not_empty(self):
        from core.wuzzuf_sitemap import parse_sitemap_index

        with pytest.raises(FetchError):
            parse_sitemap_index("<sitemapindex><sitemap><loc>oops")

    def test_urlset_root_is_not_an_index(self):
        from core.wuzzuf_sitemap import parse_sitemap_index

        with pytest.raises(FetchError):
            parse_sitemap_index(_read("wuzzuf_sitemap_job_1_excerpt.xml"))

    def test_doctype_is_rejected(self):
        # L3 (optional hardening, kept: 3-line change): a sitemap
        # never legitimately carries a DOCTYPE, and a DTD is the only
        # route to entity expansion — refuse it outright.
        from core.wuzzuf_sitemap import parse_sitemap_index

        xml = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE sitemapindex [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>
<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <sitemap><loc>https://wuzzuf.net/sitemap-job-1.xml</loc></sitemap>
</sitemapindex>"""
        with pytest.raises(FetchError):
            parse_sitemap_index(xml)


class TestParseXmlErrors:
    def test_non_str_input_names_the_type(self):
        # L6: bytes input used to report "empty ... XML" — misleading
        # for a type error. The message must name the type instead.
        from core.wuzzuf_sitemap import parse_job_sitemap

        with pytest.raises(FetchError) as excinfo:
            parse_job_sitemap(b"<urlset></urlset>")
        assert "empty" not in str(excinfo.value).lower()
        assert "bytes" in str(excinfo.value)

    def test_empty_string_still_reports_empty(self):
        from core.wuzzuf_sitemap import parse_job_sitemap

        with pytest.raises(FetchError) as excinfo:
            parse_job_sitemap("   ")
        assert "empty" in str(excinfo.value).lower()


class TestParseJobSitemap:
    def test_excerpt_entry_count_and_lastmod(self):
        from core.wuzzuf_sitemap import parse_job_sitemap

        entries = parse_job_sitemap(_read("wuzzuf_sitemap_job_1_excerpt.xml"))
        # 30 first entries + 3 matching = 33 entries.
        assert len(entries) == 33
        assert all(set(e) == {"loc", "lastmod"} for e in entries)
        assert entries[0]["loc"] == (
            "https://wuzzuf.net/jobs/p/eoemj3gwktfz-cost-accountant-"
            "supervisor-construction-industry-is-required-aswaq-cairo-egypt"
        )
        assert entries[0]["lastmod"] == "2026-12-08T02:05:24+02:00"

    def test_entry_without_lastmod_yields_none(self):
        from core.wuzzuf_sitemap import parse_job_sitemap

        xml = """<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <url><loc>https://wuzzuf.net/jobs/p/abcdefghijkl-some-job-cairo-egypt</loc></url>
</urlset>"""
        entries = parse_job_sitemap(xml)
        assert entries == [{
            "loc": "https://wuzzuf.net/jobs/p/abcdefghijkl-some-job-cairo-egypt",
            "lastmod": None,
        }]

    def test_entry_without_loc_is_skipped(self):
        from core.wuzzuf_sitemap import parse_job_sitemap

        xml = """<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <url><lastmod>2026-12-08T02:05:24+02:00</lastmod></url>
  <url><loc>https://wuzzuf.net/jobs/p/abcdefghijkl-some-job-cairo-egypt</loc></url>
</urlset>"""
        assert len(parse_job_sitemap(xml)) == 1

    def test_malformed_job_xml_raises_not_empty(self):
        # A broken sitemap is a broken source, not a quiet day.
        from core.wuzzuf_sitemap import parse_job_sitemap

        with pytest.raises(FetchError):
            parse_job_sitemap("<urlset><url><loc>oops")

    def test_lastmod_whitespace_is_stripped(self):
        # Tanqeeb's sitemaps carry whitespace inside <lastmod>; the
        # parser must tolerate it (probe finding, kept for robustness).
        from core.wuzzuf_sitemap import parse_job_sitemap

        xml = """<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <url><loc>https://wuzzuf.net/jobs/p/abcdefghijkl-some-job-cairo-egypt</loc>
  <lastmod> 2026-12-08T02:05:24+02:00
</lastmod></url>
</urlset>"""
        assert parse_job_sitemap(xml)[0]["lastmod"] == "2026-12-08T02:05:24+02:00"


class TestSlugToTitle:
    def test_strips_12_char_token_and_hyphens_to_spaces(self):
        from core.wuzzuf_sitemap import slug_to_title

        assert slug_to_title(
            "mnid0dwpk0i2-it-support-specialist-la-poire-cairo-egypt"
        ) == "it support specialist la poire cairo egypt"

    def test_bare_slug_without_token(self):
        from core.wuzzuf_sitemap import slug_to_title

        assert slug_to_title("it-support-specialist") == "it support specialist"

    def test_short_first_segment_is_not_a_token(self):
        # A 12-char token is stripped; a shorter first segment is part
        # of the title and must be kept.
        from core.wuzzuf_sitemap import slug_to_title

        assert slug_to_title("it-support") == "it support"

    def test_empty_slug(self):
        from core.wuzzuf_sitemap import slug_to_title

        assert slug_to_title("") == ""


class TestJobUrlValidation:
    """M3: _job_url_to_job must reject credentialed / ported / query /
    fragment / slash-bearing locs. The review's measured examples are
    the test cases; all must yield None (excluded, not an error)."""

    def test_userinfo_loc_rejected(self):
        from core.wuzzuf_sitemap import _job_url_to_job

        assert _job_url_to_job(
            "https://user:pass@wuzzuf.net/jobs/p/abcdefghijkl-it-support-cairo-egypt"
        ) is None

    def test_non_default_port_rejected(self):
        from core.wuzzuf_sitemap import _job_url_to_job

        assert _job_url_to_job(
            "https://wuzzuf.net:8443/jobs/p/abcdefghijkl-it-support-cairo-egypt"
        ) is None

    def test_default_https_port_allowed(self):
        from core.wuzzuf_sitemap import _job_url_to_job

        assert _job_url_to_job(
            "https://wuzzuf.net:443/jobs/p/abcdefghijkl-it-support-cairo-egypt"
        ) is not None

    def test_query_string_rejected(self):
        from core.wuzzuf_sitemap import _job_url_to_job

        assert _job_url_to_job(
            "https://wuzzuf.net/jobs/p/abcdefghijkl-it-support-cairo-egypt?utm_source=x"
        ) is None

    def test_fragment_rejected(self):
        from core.wuzzuf_sitemap import _job_url_to_job

        assert _job_url_to_job(
            "https://wuzzuf.net/jobs/p/abcdefghijkl-it-support-cairo-egypt#top"
        ) is None

    def test_slash_in_slug_rejected(self):
        from core.wuzzuf_sitemap import _job_url_to_job

        assert _job_url_to_job(
            "https://wuzzuf.net/jobs/p/abcdefghijkl-foo/bar"
        ) is None

    def test_11_char_token_rejected(self):
        # L5: only the 12-char rule was exercised before; 11- and
        # 13-char tokens are correctly rejected (measured in review).
        from core.wuzzuf_sitemap import _job_url_to_job

        assert _job_url_to_job(
            "https://wuzzuf.net/jobs/p/abcdefghijk-it-support-cairo-egypt"
        ) is None

    def test_13_char_token_rejected(self):
        from core.wuzzuf_sitemap import _job_url_to_job

        assert _job_url_to_job(
            "https://wuzzuf.net/jobs/p/abcdefghijklm-it-support-cairo-egypt"
        ) is None

    def test_12_char_token_accepted(self):
        from core.wuzzuf_sitemap import _job_url_to_job

        job = _job_url_to_job(
            "https://wuzzuf.net/jobs/p/abcdefghijkl-it-support-cairo-egypt"
        )
        assert job is not None
        assert job["title"] == "it support cairo egypt"


class TestJobsFromSitemap:
    def test_excludes_saudi_and_internship_urls(self):
        from core.wuzzuf_sitemap import jobs_from_sitemap

        jobs = jobs_from_sitemap(_read("wuzzuf_sitemap_job_1_excerpt.xml"))
        links = [j["link"] for j in jobs]
        assert not any("/saudi/" in link for link in links)
        assert not any("/internship/" in link for link in links)
        assert all("/jobs/p/" in link for link in links)
        # 33 entries - 1 saudi - 3 internship = 29 jobs.
        assert len(jobs) == 29

    def test_job_dict_contract_and_lastmod_ignored(self):
        # lastmod is a daily generation stamp, identical on every URL
        # (probe: 2026-12-08T02:05:24+02:00 on all 4,926). It is NOT a
        # posted date and must never become job["posted_date"].
        from core.wuzzuf_sitemap import jobs_from_sitemap

        jobs = jobs_from_sitemap(_read("wuzzuf_sitemap_job_1_excerpt.xml"))
        for job in jobs:
            assert set(job) == {
                "title", "company", "link", "source", "location", "posted_date",
            }
            assert job["source"] == "wuzzuf"
            assert job["company"] is None
            assert job["location"] is None
            assert job["posted_date"] is None
            assert job["link"].startswith("https://wuzzuf.net/jobs/p/")
        it_support = [j for j in jobs if "it support specialist" in j["title"]]
        assert len(it_support) == 1
        assert it_support[0]["title"] == (
            "it support specialist la poire cairo egypt"
        )

    def test_matching_slug_jobs_present_in_excerpt(self):
        from core.wuzzuf_sitemap import jobs_from_sitemap

        jobs = jobs_from_sitemap(_read("wuzzuf_sitemap_job_1_excerpt.xml"))
        titles = [j["title"] for j in jobs]
        assert any("technical support specialist" in t for t in titles)
        assert any(t.startswith("it officer") for t in titles)

    def test_malformed_xml_raises(self):
        from core.wuzzuf_sitemap import jobs_from_sitemap

        with pytest.raises(FetchError):
            jobs_from_sitemap("<urlset><url><loc>oops")


class TestCanonicalDedupKey:
    def test_matcher_canonical_uses_token(self):
        from core.matcher import canonical
        from core.wuzzuf_sitemap import jobs_from_sitemap

        jobs = jobs_from_sitemap(_read("wuzzuf_sitemap_job_1_excerpt.xml"))
        hit = [j for j in jobs if j["link"].startswith(
            "https://wuzzuf.net/jobs/p/mnid0dwpk0i2-")][0]
        assert canonical(hit) == "wuzzuf:mnid0dwpk0i2"

    def test_cross_key_with_none_company(self):
        from core.matcher import cross_key
        from core.wuzzuf_sitemap import jobs_from_sitemap

        jobs = jobs_from_sitemap(_read("wuzzuf_sitemap_job_1_excerpt.xml"))
        # company None -> "" in the cross key; must not raise.
        assert cross_key(jobs[0]).endswith(" | ")


class TestSelectMatching:
    def test_matching_helper_accepts_slug_titles(self):
        # Helper for a future main.py wiring: runs matcher.match() on
        # slug-derived titles; matching happens here, NOT in the fetcher.
        from core.wuzzuf_sitemap import jobs_from_sitemap, select_matching

        jobs = jobs_from_sitemap(_read("wuzzuf_sitemap_job_1_excerpt.xml"))
        matched, unmatched = select_matching(jobs)
        assert len(matched) == 3
        assert all(j["matched_phrase"] for j in matched)
        assert len(matched) + len(unmatched) == len(jobs)
        assert any("it support specialist" in j["title"] for j in matched)


class TestFetchSitemapJobs:
    def _fake_fetch(self, index_xml, job_xml, job2_xml=None):
        seen = {}

        def fake(session, url, params=None, timeout=None, max_bytes=None):
            seen.setdefault("calls", []).append((url, max_bytes))
            if url == "https://wuzzuf.net/sitemap.xml":
                return index_xml
            if url == "https://wuzzuf.net/sitemap-job-1.xml":
                return job_xml
            if job2_xml is not None and url == "https://wuzzuf.net/sitemap-job-2.xml":
                return job2_xml
            raise AssertionError(f"unexpected fetch: {url}")

        return fake, seen

    def test_refuses_index_with_too_many_job_files_without_fetching_any(self):
        # Security L1, fetch level: the refusal happens in
        # parse_sitemap_index, before any job file is fetched.
        from core import wuzzuf_sitemap

        calls = []

        def fake(session, url, params=None, timeout=None, max_bytes=None):
            calls.append(url)
            if url == "https://wuzzuf.net/sitemap.xml":
                return _n_job_file_index("1", "2", "3", "4")
            raise AssertionError(f"unexpected fetch: {url}")

        with mock.patch.object(wuzzuf_sitemap, "fetch_html", side_effect=fake):
            with pytest.raises(FetchError):
                wuzzuf_sitemap.fetch_sitemap_jobs(session=mock.Mock())
        assert calls == ["https://wuzzuf.net/sitemap.xml"]

    def test_fetches_index_then_job_file_only(self):
        from core import wuzzuf_sitemap

        fake, seen = self._fake_fetch(
            _read("wuzzuf_sitemap_index_synthetic.xml"),
            _read("wuzzuf_sitemap_job_1_excerpt.xml"),
        )
        with mock.patch.object(wuzzuf_sitemap, "fetch_html", side_effect=fake):
            jobs = wuzzuf_sitemap.fetch_sitemap_jobs(session=mock.Mock())
        assert [url for url, _ in seen["calls"]] == [
            "https://wuzzuf.net/sitemap.xml",
            "https://wuzzuf.net/sitemap-job-1.xml",
        ]
        assert len(jobs) == 29
        assert all(j["source"] == "wuzzuf" for j in jobs)

    def test_fetches_and_merges_all_job_files(self):
        # M1: a two-job-file index fetches + merges BOTH files.
        from core import wuzzuf_sitemap

        job2_xml = """<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <url><loc>https://wuzzuf.net/jobs/p/zzzzzzzzzzzz-it-support-alexandria-egypt</loc>
  <lastmod>2026-12-08T02:05:24+02:00</lastmod></url>
</urlset>"""
        fake, seen = self._fake_fetch(
            _two_job_file_index("1", "2"),
            _read("wuzzuf_sitemap_job_1_excerpt.xml"),
            job2_xml,
        )
        with mock.patch.object(wuzzuf_sitemap, "fetch_html", side_effect=fake):
            jobs = wuzzuf_sitemap.fetch_sitemap_jobs(session=mock.Mock())
        assert [url for url, _ in seen["calls"]] == [
            "https://wuzzuf.net/sitemap.xml",
            "https://wuzzuf.net/sitemap-job-1.xml",
            "https://wuzzuf.net/sitemap-job-2.xml",
        ]
        assert len(jobs) == 30  # 29 from job-1 + 1 from job-2
        assert any("it support alexandria egypt" in j["title"] for j in jobs)

    def test_job_file_fetched_with_explicit_4mb_cap(self):
        from core import fetch as fetch_mod
        from core import wuzzuf_sitemap

        fake, seen = self._fake_fetch(
            _read("wuzzuf_sitemap_index_synthetic.xml"),
            _read("wuzzuf_sitemap_job_1_excerpt.xml"),
        )
        with mock.patch.object(wuzzuf_sitemap, "fetch_html", side_effect=fake):
            wuzzuf_sitemap.fetch_sitemap_jobs(session=mock.Mock())
        job_call = [c for c in seen["calls"]
                    if c[0] == "https://wuzzuf.net/sitemap-job-1.xml"][0]
        assert job_call[1] == 4 * 1024 * 1024
        assert job_call[1] > fetch_mod.MAX_BYTES

    def test_fetch_error_propagates_not_empty(self):
        from core import wuzzuf_sitemap

        with mock.patch.object(
            wuzzuf_sitemap, "fetch_html",
            side_effect=FetchError("blocked", status=403,
                                   url="https://wuzzuf.net/sitemap.xml"),
        ):
            with pytest.raises(FetchError):
                wuzzuf_sitemap.fetch_sitemap_jobs(session=mock.Mock())

    def test_oversize_job_file_propagates(self):
        from core import wuzzuf_sitemap

        def fake(session, url, params=None, timeout=None, max_bytes=None):
            if url == "https://wuzzuf.net/sitemap.xml":
                return _read("wuzzuf_sitemap_index_synthetic.xml")
            raise FetchError(f"response exceeds {max_bytes} bytes for {url}",
                             status=200, url=url)

        with mock.patch.object(wuzzuf_sitemap, "fetch_html", side_effect=fake):
            with pytest.raises(FetchError):
                wuzzuf_sitemap.fetch_sitemap_jobs(session=mock.Mock())

    def test_oversize_job_file_enforced_end_to_end_through_real_fetch_html(self):
        # M4: the cap must be proven through the REAL fetch_html
        # streaming enforcement (no network), not just a mock raising.
        # A fake session streams >4 MiB for the job file; the real
        # fetch_html must raise FetchError mid-stream.
        from core import wuzzuf_sitemap

        class _TextResponse:
            def __init__(self, url, text):
                self.status_code = 200
                self.history = []
                self.url = url
                self.encoding = "utf-8"
                self._body = text.encode("utf-8")

            def iter_content(self, chunk_size=64 * 1024):
                yield self._body

            def close(self):
                pass

        class _OversizeResponse:
            def __init__(self, url):
                self.status_code = 200
                self.history = []
                self.url = url
                self.encoding = "utf-8"

            def iter_content(self, chunk_size=64 * 1024):
                # 65 x 64 KiB = 4,259,840 B > 4 MiB cap.
                for _ in range(65):
                    yield b"x" * (64 * 1024)

            def close(self):
                pass

        class _FakeSession:
            def get(self, url, params=None, timeout=None, stream=True):
                if url == "https://wuzzuf.net/sitemap.xml":
                    return _TextResponse(
                        url, _read("wuzzuf_sitemap_index_synthetic.xml"))
                return _OversizeResponse(url)

        with pytest.raises(FetchError) as excinfo:
            wuzzuf_sitemap.fetch_sitemap_jobs(session=_FakeSession())
        assert "exceeds" in str(excinfo.value)

    def test_no_matching_inside_fetcher(self):
        # The fetcher returns ALL /jobs/p/ jobs unfiltered; the matcher
        # runs in main.py (or via select_matching), never here.
        from core import wuzzuf_sitemap

        fake, _ = self._fake_fetch(
            _read("wuzzuf_sitemap_index_synthetic.xml"),
            _read("wuzzuf_sitemap_job_1_excerpt.xml"),
        )
        with mock.patch.object(wuzzuf_sitemap, "fetch_html", side_effect=fake):
            jobs = wuzzuf_sitemap.fetch_sitemap_jobs(session=mock.Mock())
        assert not any("matched_phrase" in j for j in jobs)
        assert not any("profile" in j for j in jobs)

    def test_own_session_closed_on_success(self):
        # L5: own-session close on the success path.
        from core import wuzzuf_sitemap

        session = mock.Mock()
        fake, _ = self._fake_fetch(
            _read("wuzzuf_sitemap_index_synthetic.xml"),
            _read("wuzzuf_sitemap_job_1_excerpt.xml"),
        )
        with mock.patch.object(wuzzuf_sitemap, "fetch_html", side_effect=fake):
            with mock.patch.object(
                wuzzuf_sitemap, "get_session", return_value=session
            ):
                wuzzuf_sitemap.fetch_sitemap_jobs()
        session.close.assert_called_once()

    def test_own_session_closed_on_error(self):
        # L5: own-session close on the error path (the finally branch).
        from core import wuzzuf_sitemap

        session = mock.Mock()
        with mock.patch.object(wuzzuf_sitemap, "fetch_html",
                               side_effect=FetchError("blocked", status=403)):
            with mock.patch.object(
                wuzzuf_sitemap, "get_session", return_value=session
            ):
                with pytest.raises(FetchError):
                    wuzzuf_sitemap.fetch_sitemap_jobs()
        session.close.assert_called_once()

    def test_logs_job_file_byte_size(self, caplog):
        # L4: the fetched job-file byte size is logged on every call,
        # so growth toward the 4 MiB cap is visible before it trips.
        import logging

        from core import wuzzuf_sitemap

        job_xml = _read("wuzzuf_sitemap_job_1_excerpt.xml")
        fake, _ = self._fake_fetch(
            _read("wuzzuf_sitemap_index_synthetic.xml"), job_xml
        )
        with mock.patch.object(wuzzuf_sitemap, "fetch_html", side_effect=fake):
            with caplog.at_level(logging.INFO, logger="core.wuzzuf_sitemap"):
                wuzzuf_sitemap.fetch_sitemap_jobs(session=mock.Mock())
        assert str(len(job_xml.encode("utf-8"))) in caplog.text


class TestFetchJobsAdapter:
    """H1: shared-contract adapter fetch_jobs(keyword, session=None,
    max_pages=3) wrapping fetch_sitemap_jobs, with a Radarak-style
    per-process cache (data + failure)."""

    @pytest.fixture(autouse=True)
    def _reset_cache(self):
        from core import wuzzuf_sitemap

        wuzzuf_sitemap._JOBS_CACHE["data"] = None
        wuzzuf_sitemap._JOBS_CACHE["error"] = None
        yield
        wuzzuf_sitemap._JOBS_CACHE["data"] = None
        wuzzuf_sitemap._JOBS_CACHE["error"] = None

    def _fake_fetch(self):
        seen = {}

        def fake(session, url, params=None, timeout=None, max_bytes=None):
            seen.setdefault("calls", []).append(url)
            if url == "https://wuzzuf.net/sitemap.xml":
                return _read("wuzzuf_sitemap_index_synthetic.xml")
            if url == "https://wuzzuf.net/sitemap-job-1.xml":
                return _read("wuzzuf_sitemap_job_1_excerpt.xml")
            raise AssertionError(f"unexpected fetch: {url}")

        return fake, seen

    def test_callable_through_main_call_fetch_shape(self):
        # main.py _call_fetch calls every source as src(keyword,
        # max_pages=...) when the signature accepts it; the adapter
        # must work through exactly that shape, keyword ignored.
        from core import wuzzuf_sitemap
        from main import _call_fetch

        fake, seen = self._fake_fetch()
        with mock.patch.object(wuzzuf_sitemap, "fetch_html", side_effect=fake):
            jobs = _call_fetch(
                wuzzuf_sitemap.fetch_jobs, "IT Support", {"max_pages": 3}
            )
        assert len(jobs) == 29
        assert all(j["source"] == "wuzzuf" for j in jobs)

    def test_second_call_in_same_process_does_not_refetch(self):
        from core import wuzzuf_sitemap

        fake, seen = self._fake_fetch()
        with mock.patch.object(wuzzuf_sitemap, "fetch_html", side_effect=fake):
            first = wuzzuf_sitemap.fetch_jobs("IT Support")
            second = wuzzuf_sitemap.fetch_jobs("Technical Support")
        assert len(seen["calls"]) == 2  # index + job file, once only
        assert first == second

    def test_keyword_is_ignored(self):
        from core import wuzzuf_sitemap

        fake, _ = self._fake_fetch()
        with mock.patch.object(wuzzuf_sitemap, "fetch_html", side_effect=fake):
            jobs = wuzzuf_sitemap.fetch_jobs("something nobody matches")
        assert len(jobs) == 29  # whole-file inventory, not a search

    def test_cached_failure_reraises_without_refetch(self):
        from core import wuzzuf_sitemap

        calls = []

        def failing(session, url, params=None, timeout=None, max_bytes=None):
            calls.append(url)
            raise FetchError("blocked", status=403, url=url)

        with mock.patch.object(wuzzuf_sitemap, "fetch_html", side_effect=failing):
            with pytest.raises(FetchError):
                wuzzuf_sitemap.fetch_jobs("IT Support")
            with pytest.raises(FetchError):
                wuzzuf_sitemap.fetch_jobs("Help Desk")
        assert len(calls) == 1  # cached failure: no second download

    def test_fetch_sitemap_jobs_still_works_directly(self):
        # The adapter wraps fetch_sitemap_jobs; the wrapped function
        # itself must keep working (and stays uncached).
        from core import wuzzuf_sitemap

        fake, seen = self._fake_fetch()
        with mock.patch.object(wuzzuf_sitemap, "fetch_html", side_effect=fake):
            jobs = wuzzuf_sitemap.fetch_sitemap_jobs(session=mock.Mock())
        assert len(jobs) == 29
        assert len(seen["calls"]) == 2


class TestNewUrls:
    def test_diff_returns_sorted_new_only(self):
        from core.wuzzuf_sitemap import new_urls

        current = {"b", "a", "c"}
        previous = {"a"}
        assert new_urls(current, previous) == ["b", "c"]

    def test_empty_previous_means_everything_is_new(self):
        # First run: no snapshot exists, so every URL is "new". The
        # helper just reports the fact — the CALLER must seed instead
        # of alerting (see seed_url_snapshot, H2); never alert on
        # this result when the previous set is empty.
        from core.wuzzuf_sitemap import new_urls

        assert new_urls({"b", "a"}, set()) == ["a", "b"]

    def test_empty_current_is_empty(self):
        from core.wuzzuf_sitemap import new_urls

        assert new_urls(set(), {"a"}) == []

    def test_inputs_not_mutated(self):
        from core.wuzzuf_sitemap import new_urls

        current, previous = {"b", "a"}, {"a"}
        new_urls(current, previous)
        assert current == {"b", "a"} and previous == {"a"}


class TestSeedUrlSnapshot:
    """H2: first-run seeding saves the snapshot WITHOUT alerting."""

    def test_seed_saves_snapshot_and_returns_count(self, tmp_path):
        from core.wuzzuf_sitemap import load_url_snapshot, seed_url_snapshot

        path = tmp_path / "snapshot.json"
        assert seed_url_snapshot(path, {"b", "a", "c"}) == 3
        assert load_url_snapshot(path) == {"a", "b", "c"}
        assert json.loads(path.read_text(encoding="utf-8")) == {
            "urls": ["a", "b", "c"]
        }

    def test_seed_creates_missing_parent_dirs(self, tmp_path):
        from core.wuzzuf_sitemap import load_url_snapshot, seed_url_snapshot

        path = tmp_path / "deep" / "nested" / "snapshot.json"
        seed_url_snapshot(path, {"a"})
        assert load_url_snapshot(path) == {"a"}


class TestUrlSnapshot:
    def test_save_load_round_trip(self, tmp_path):
        from core.wuzzuf_sitemap import load_url_snapshot, save_url_snapshot

        path = tmp_path / "snapshot.json"
        save_url_snapshot(path, {"b", "a"})
        assert load_url_snapshot(path) == {"a", "b"}
        # Saved file is plain JSON with a sorted list.
        assert json.loads(path.read_text(encoding="utf-8")) == {
            "urls": ["a", "b"]
        }

    def test_load_oversize_snapshot_returns_empty(self, tmp_path, caplog):
        # Security L3 (fix round 2026-12-08): a snapshot file past
        # the 16 MiB cap is treated as corrupt -> seed (fail closed),
        # never parsed. Real snapshot is ~100 KB, so the bound is
        # generous; the test builds a genuinely oversize file.
        import logging

        from core.wuzzuf_sitemap import SNAPSHOT_MAX_BYTES, load_url_snapshot

        path = tmp_path / "snapshot.json"
        urls = [
            f"https://wuzzuf.net/jobs/p/{i:012d}-job-cairo-egypt"
            for i in range(400_000)
        ]
        path.write_text(json.dumps({"urls": urls}), encoding="utf-8")
        assert path.stat().st_size > SNAPSHOT_MAX_BYTES
        with caplog.at_level(logging.WARNING, logger="core.wuzzuf_sitemap"):
            assert load_url_snapshot(path) == set()
        assert "oversize" in caplog.text.lower()

    def test_load_missing_file_is_empty_set(self, tmp_path):
        from core.wuzzuf_sitemap import load_url_snapshot

        assert load_url_snapshot(tmp_path / "nope.json") == set()

    def test_load_corrupt_json_returns_empty_and_warns(self, tmp_path, caplog):
        # M2: corrupt state is "seed fresh + log", never a crash.
        import logging

        from core.wuzzuf_sitemap import load_url_snapshot

        path = tmp_path / "snapshot.json"
        path.write_text("{not json", encoding="utf-8")
        with caplog.at_level(logging.WARNING, logger="core.wuzzuf_sitemap"):
            assert load_url_snapshot(path) == set()
        assert "warning" in caplog.text.lower() or "corrupt" in caplog.text.lower()

    def test_load_json_list_returns_empty(self, tmp_path):
        # M2: a JSON list has no .get — must not raise AttributeError.
        from core.wuzzuf_sitemap import load_url_snapshot

        path = tmp_path / "snapshot.json"
        path.write_text("[1, 2]", encoding="utf-8")
        assert load_url_snapshot(path) == set()

    def test_load_urls_string_returns_empty_not_char_set(self, tmp_path):
        # M2: {"urls": "abc"} silently built {'a','b','c'} before —
        # a character set that would mark every URL new. Never again.
        from core.wuzzuf_sitemap import load_url_snapshot

        path = tmp_path / "snapshot.json"
        path.write_text(json.dumps({"urls": "abc"}), encoding="utf-8")
        assert load_url_snapshot(path) == set()

    def test_load_urls_dict_returns_empty(self, tmp_path):
        # M2: {"urls": {"a": 1}} silently built {'a'} (dict keys).
        from core.wuzzuf_sitemap import load_url_snapshot

        path = tmp_path / "snapshot.json"
        path.write_text(json.dumps({"urls": {"a": 1}}), encoding="utf-8")
        assert load_url_snapshot(path) == set()

    def test_load_urls_non_string_items_returns_empty(self, tmp_path):
        # M2: ints / None must not pass through into the "URL set".
        from core.wuzzuf_sitemap import load_url_snapshot

        path = tmp_path / "snapshot.json"
        path.write_text(json.dumps({"urls": [1, 2]}), encoding="utf-8")
        assert load_url_snapshot(path) == set()
        path.write_text(json.dumps({"urls": ["a", 2, None]}), encoding="utf-8")
        assert load_url_snapshot(path) == set()

    def test_save_creates_missing_parent_dirs(self, tmp_path):
        # M2: save to a missing parent dir used to raise FileNotFoundError.
        from core.wuzzuf_sitemap import load_url_snapshot, save_url_snapshot

        path = tmp_path / "deep" / "nested" / "snapshot.json"
        save_url_snapshot(path, {"a"})
        assert load_url_snapshot(path) == {"a"}

    def test_save_is_atomic_no_temp_files_left(self, tmp_path):
        # M2: torn-file safety — the write goes via a temp file +
        # rename, so no temp file lingers and the final file is
        # complete valid JSON, even when overwriting an old snapshot.
        from core.wuzzuf_sitemap import save_url_snapshot

        path = tmp_path / "snapshot.json"
        path.write_text(json.dumps({"urls": ["old"]}), encoding="utf-8")
        save_url_snapshot(path, {"b", "a"})
        assert [p.name for p in tmp_path.iterdir()] == ["snapshot.json"]
        assert json.loads(path.read_text(encoding="utf-8")) == {
            "urls": ["a", "b"]
        }
