"""Tests for core/descriptions.py.

Description enrichment for RANKING only. Rules pinned here:

- Title-first: a description hit never rescues a title that fails
  required/reject rules and never vetoes a title match. (Enforced by
  design: enrichment runs only on jobs that already matched on title;
  these tests cover the enrichment half of that contract.)
- Per-source behaviour: Tanqeeb detail pages return HTTP 200 ->
  enrich. LinkedIn job-view pages return HTTP 403 -> title only.
  Wuzzuf detail pages are unreachable -> title only. Radarak onward
  links (arbitrary employer/ATS domains) -> NEVER fetched.
- Bounded: short per-job timeout, no retries, a per-run job cap and
  a total wall-clock budget. A slow/failed fetch degrades to
  title-only ranking for that job — it never blocks the alert.
- Bonus: +1 per description-ONLY optional phrase hit (a phrase
  already hit in the title does not count twice), capped at +4.
- All HTML here is SYNTHETIC (tests/fixtures/tanqeeb_detail_synthetic.html),
  hand-constructed, not a capture of a real Tanqeeb page.

No network in these tests: fetch is always injected as a fake.
"""
from pathlib import Path

import pytest

from core import descriptions
from core.matcher import match

FIXTURES = Path(__file__).resolve().parent / "fixtures"
SYNTHETIC_DETAIL = (FIXTURES / "tanqeeb_detail_synthetic.html").read_text(encoding="utf-8")

TANQEEB_JOB = {
    "title": "IT Support Engineer",
    "company": "Acme",
    "link": "https://egypt.tanqeeb.com/jobs-in-egypt/all/jobs/021269155.html",
    "source": "tanqeeb",
    "location": "Alexandria, Egypt",
    "posted_date": "2026-12-08",
}


def _matched(job=None):
    j = dict(TANQEEB_JOB if job is None else job)
    assert match(j) is True
    return j


def test_extract_prefers_main_and_drops_script_style_nav_footer():
    text = descriptions.extract_description_text(SYNTHETIC_DETAIL)
    assert "Active Directory" in text
    assert "VMware" in text
    # Script content must not leak in (it mentions vmware/dns/firewall).
    assert "tracking" not in text
    # Nav/footer boilerplate lives outside <main> and must not leak in.
    assert "Sign in" not in text
    assert "all rights reserved" not in text
    assert "Similar jobs" not in text


def test_extract_falls_back_to_body_without_main():
    html = ("<html><body><p>Support Active Directory users</p>"
            "<script>var x = 'vmware';</script></body></html>")
    text = descriptions.extract_description_text(html)
    assert "Active Directory" in text
    assert "vmware" not in text.lower()


def test_extract_returns_empty_for_empty_html():
    assert descriptions.extract_description_text("") == ""
    assert descriptions.extract_description_text("<html></html>") == ""


def test_enrich_tanqeeb_job_adds_desc_only_hits_and_capped_bonus():
    job = _matched()
    assert job["optional_hits"] == []  # title carries no optional phrase
    calls = []
    def fake_fetch(session, url, **kwargs):
        calls.append(url)
        return SYNTHETIC_DETAIL
    descriptions.enrich_job(job, fetch=fake_fetch)
    # Description-only optional hits, profile order. The synthetic
    # description mentions 10 optional phrases; the bonus caps at +4.
    assert job["desc_optional_hits"] == [
        "active directory", "windows server", "vmware", "network",
        "cisco", "hardware", "software", "ticket", "dns", "dhcp",
    ]
    assert job["desc_bonus"] == 4
    assert job["score"] == 10 + 4
    assert calls == [job["link"]]


def test_enrich_does_not_double_count_title_hits():
    job = _matched({"title": "IT Support Engineer Active Directory VMware",
                    "company": "Acme",
                    "link": TANQEEB_JOB["link"], "source": "tanqeeb"})
    assert job["optional_hits"] == ["active directory", "vmware"]
    assert job["score"] == 14
    descriptions.enrich_job(job, fetch=lambda s, u, **k: SYNTHETIC_DETAIL)
    # active directory / vmware already hit in the title: not counted
    # again. The remaining description-only hits still cap the bonus.
    assert "active directory" not in job["desc_optional_hits"]
    assert "vmware" not in job["desc_optional_hits"]
    assert job["desc_bonus"] == 4
    assert job["score"] == 14 + 4


def test_enrich_linkedin_job_never_fetches():
    job = _matched({"title": "IT Support Engineer", "company": "Acme",
                    "link": "https://www.linkedin.com/jobs/view/123456",
                    "source": "linkedin"})
    def boom(session, url, **kwargs):
        raise AssertionError("LinkedIn job-view must never be fetched")
    descriptions.enrich_job(job, fetch=boom)
    assert job["desc_optional_hits"] == []
    assert job["desc_bonus"] == 0
    assert job["score"] == 10


def test_enrich_wuzzuf_job_never_fetches():
    job = _matched({"title": "IT Support Engineer", "company": "Acme",
                    "link": "https://wuzzuf.net/jobs/p/abc-xyz",
                    "source": "wuzzuf"})
    def boom(session, url, **kwargs):
        raise AssertionError("Wuzzuf must never be fetched for descriptions")
    descriptions.enrich_job(job, fetch=boom)
    assert job["desc_optional_hits"] == []
    assert job["score"] == 10


def test_enrich_radarak_job_never_fetches_onward_link():
    # Radarak links point at arbitrary employer/ATS domains — fetching
    # one for a description would trust a third-party file with an
    # outbound fetch. Never.
    job = _matched({"title": "IT Support Engineer", "company": "Acme",
                    "link": "https://hitachi.wd1.myworkdayjobs.com/job/1",
                    "source": "radarak"})
    def boom(session, url, **kwargs):
        raise AssertionError("Radarak onward link must never be fetched")
    descriptions.enrich_job(job, fetch=boom)
    assert job["desc_optional_hits"] == []
    assert job["score"] == 10


def test_enrich_non_tanqeeb_host_link_never_fetches():
    # Even a job labelled tanqeeb whose link points elsewhere is not
    # fetched: only known Tanqeeb hosts are description sources.
    job = _matched({"title": "IT Support Engineer", "company": "Acme",
                    "link": "https://evil.example/jobs/1",
                    "source": "tanqeeb"})
    def boom(session, url, **kwargs):
        raise AssertionError("off-host link must never be fetched")
    descriptions.enrich_job(job, fetch=boom)
    assert job["desc_optional_hits"] == []
    assert job["score"] == 10


def test_enrich_fetch_failure_degrades_to_title_only():
    job = _matched()
    def failing_fetch(session, url, **kwargs):
        raise RuntimeError("connection reset")
    descriptions.enrich_job(job, fetch=failing_fetch)
    assert job["desc_optional_hits"] == []
    assert job["desc_bonus"] == 0
    assert job["score"] == 10  # title-only ranking, alert unaffected


def test_enrich_uses_short_timeout_and_no_retry_session():
    # The fetch call must carry the short description timeout, and the
    # default session must not be the retry-heavy get_session() one:
    # a single slow description must never burn 30+ seconds.
    job = _matched()
    seen = {}
    def recording_fetch(session, url, **kwargs):
        seen["timeout"] = kwargs.get("timeout")
        seen["session_type"] = type(session).__name__
        return SYNTHETIC_DETAIL
    descriptions.enrich_job(job, fetch=recording_fetch)
    assert seen["timeout"] == descriptions.DESCRIPTION_TIMEOUT_S
    assert seen["timeout"] <= 5
    # The session handed to fetch_html is a plain Session (no Retry
    # adapter mounted): prove it by inspecting the adapter.
    from requests.adapters import HTTPAdapter
    import requests
    session = descriptions.get_description_session()
    assert isinstance(session.get_adapter("https://egypt.tanqeeb.com/"),
                      HTTPAdapter)
    assert session.get_adapter("https://egypt.tanqeeb.com/").max_retries.total == 0
    session.close()


def test_enrich_matched_respects_max_jobs_cap():
    jobs = [_matched(dict(TANQEEB_JOB, link=f"https://egypt.tanqeeb.com/jobs-in-egypt/all/jobs/{i}.html"))
            for i in range(3)]
    calls = []
    def fake_fetch(session, url, **kwargs):
        calls.append(url)
        return SYNTHETIC_DETAIL
    stats = descriptions.enrich_matched(jobs, fetch=fake_fetch, max_jobs=2)
    assert len(calls) == 2
    assert stats["enriched"] == 2
    assert stats["skipped_cap"] == 1
    assert jobs[2]["desc_optional_hits"] == []  # untouched, title-only


def test_enrich_matched_respects_total_budget():
    # Fake clock: each fetch advances it by 9s; budget is 20s with a
    # 5s per-job timeout reserve, so the third job must not be
    # attempted (after 2 fetches, 18s elapsed + 5s reserve > 20s).
    jobs = [_matched(dict(TANQEEB_JOB, link=f"https://egypt.tanqeeb.com/jobs-in-egypt/all/jobs/{i}.html"))
            for i in range(3)]
    now = [0.0]
    def fake_clock():
        return now[0]
    def fake_fetch(session, url, **kwargs):
        now[0] += 9.0
        return SYNTHETIC_DETAIL
    stats = descriptions.enrich_matched(
        jobs, fetch=fake_fetch, total_budget_s=20, clock=fake_clock)
    assert stats["enriched"] == 2
    assert stats["skipped_budget"] == 1
    assert jobs[2]["desc_optional_hits"] == []


def test_enrich_matched_never_raises_on_bad_job():
    # One bad job (no link at all) must not kill enrichment of the rest.
    good = _matched()
    bad = _matched(dict(TANQEEB_JOB, link=None))
    stats = descriptions.enrich_matched(
        [bad, good], fetch=lambda s, u, **k: SYNTHETIC_DETAIL)
    assert stats["enriched"] == 1
    assert good["desc_bonus"] == 4
    assert bad["desc_optional_hits"] == []


# --------------------------------- Regression tests ----

def test_extract_body_fallback_strips_nav_footer_header_aside():
    # Review fix M1: with no <main>/<article>, the whole <body> is
    # used — but nav/footer/header/aside boilerplate must be
    # decomposed first, or its phrases leak into the skills line as
    # false description-only hits (up to +4).
    html = (
        "<html><body>"
        "<header>Jobs portal — network hardware software</header>"
        "<nav>Browse jobs: vmware, dns, active directory</nav>"
        "<aside>Recommended: firewall engineer, o365 administrator</aside>"
        "<p>Support Active Directory users on site</p>"
        "<footer>Contact us — firewall engineer, o365 administrator</footer>"
        "</body></html>"
    )
    text = descriptions.extract_description_text(html)
    assert "Active Directory" in text
    assert "vmware" not in text.lower()
    assert "firewall engineer" not in text.lower()
    assert "o365 administrator" not in text.lower()
    assert "network hardware" not in text.lower()


def test_eligible_edge_cases():
    # Review fixes L3/L6: the eligibility gate is a security
    # boundary — pin every edge. Subdomains are NOT in the host set;
    # ports, credentials and http are rejected here, not downstream.
    base = dict(TANQEEB_JOB)
    ok = descriptions._eligible
    assert ok(base) is True
    assert ok(dict(base, link="https://sub.egypt.tanqeeb.com/jobs/1.html")) is False
    assert ok(dict(base, link="https://egypt.tanqeeb.com:8443/jobs/1.html")) is False
    assert ok(dict(base, link="https://egypt.tanqeeb.com:443/jobs/1.html")) is True
    assert ok(dict(base, link="https://egypt.tanqeeb.com./jobs/1.html")) is True
    assert ok(dict(base, link="https://EGYPT.TANQEEB.COM/jobs/1.html")) is True
    assert ok(dict(base, link="http://egypt.tanqeeb.com/jobs/1.html")) is False
    assert ok(dict(base, link="https://user:pass@egypt.tanqeeb.com/jobs/1.html")) is False
    assert ok(dict(base, link=None)) is False
    assert ok(dict(base, link=123)) is False
    assert ok(dict(base, source="linkedin")) is False
    assert ok(dict(base, source=123)) is False
    assert ok("not a dict") is False
    assert ok(None) is False


def test_enrich_matched_never_raises_on_non_dict_job():
    # Review fix M3: the docstring says "Never raises" — the old
    # setdefault loop raised AttributeError on a non-dict job before
    # any try. A non-dict job now counts as failed; the rest enrich.
    good = _matched()
    stats = descriptions.enrich_matched(
        ["not a dict", good], fetch=lambda s, u, **k: SYNTHETIC_DETAIL)
    assert stats["enriched"] == 1
    assert stats["failed"] == 1
    assert good["desc_bonus"] == 4


def test_enrich_job_non_dict_returns_false():
    assert descriptions.enrich_job("not a dict") is False
    assert descriptions.enrich_job(None) is False


def test_cap_break_counts_only_eligible_tail_jobs():
    # Review fix L1: when the per-run cap stops the run, only the
    # ELIGIBLE jobs left in the tail count as skipped_cap; the
    # ineligible tail counts as skipped_ineligible, not misattributed.
    first = _matched()
    ineligible = _matched(dict(TANQEEB_JOB, source="linkedin",
                               link="https://www.linkedin.com/jobs/view/1"))
    last = _matched(dict(TANQEEB_JOB,
                         link="https://egypt.tanqeeb.com/jobs-in-egypt/all/jobs/9.html"))
    stats = descriptions.enrich_matched(
        [first, ineligible, last], fetch=lambda s, u, **k: SYNTHETIC_DETAIL,
        max_jobs=1)
    assert stats["enriched"] == 1
    assert stats["skipped_cap"] == 1  # only `last` is eligible
    assert stats["skipped_ineligible"] == 1
    assert last["desc_optional_hits"] == []  # tail job keeps defaults


def test_extract_strips_chrome_inside_main():
    # Review fix R2-L1: nav/footer/aside can sit INSIDE <main> too —
    # the M1 fix only stripped them in the body fallback. Chrome
    # inside the chosen container must go as well.
    html = (
        "<html><body><main>"
        "<nav>Browse jobs: vmware, dns</nav>"
        "<p>Support Active Directory users on site</p>"
        "<aside>Recommended: firewall engineer</aside>"
        "</main></body></html>"
    )
    text = descriptions.extract_description_text(html)
    assert "Active Directory" in text
    assert "vmware" not in text.lower()
    assert "firewall engineer" not in text.lower()
