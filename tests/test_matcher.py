"""Regression tests for core/matcher.py — word-boundary reject cases
plus the matcher contract (score rule, matched phrase, keywords,
cross-source key, lazy profile loading).

One behaviour per test, literal hand-derived expectations (never
computed with the code under test), table-driven cases via
parametrize, real ``profiles.json`` (no mocks — the matcher reads
the real file).

Every test names the break it catches:
- the C2 table: a revert to substring rejects, or to matching the
  company name, fails these tests;
- the score tests: reverting to the old token-count score fails them;
- the loader tests: a revert to import-time cwd-relative loading
  fails them.
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest

from core import matcher

ROOT = Path(matcher.__file__).resolve().parent.parent


def job(title, company="Acme"):
    return {"title": title, "company": company}


# ---------------------------------------------------------------------------
# Word-boundary regression table. (title, company, expected match)
# (title, company, expected match)
# ---------------------------------------------------------------------------
C2_CASES = [
    # Required phrases that the old substring rejects killed.
    ("IT Operations Specialist", "Acme", True),
    ("IT Support Operations Engineer", "Acme", True),
    ("IT Support Supervisor", "Acme", True),
    # Hospital / medical / pharmacy employers: rejects must never look
    # at the company name.
    ("IT Support Engineer", "Quality Health Medical Center", True),
    ("IT Support Engineer", "ABC Medical Group", True),
    ("IT Support Engineer", "Pharmacy Plus", True),
    # Substring traps: "store" in "restore", "hr" in a company name,
    # "shop" in "workshop", "sales" in "Salesforce".
    ("Help Desk Support", "Restore Data Ltd", True),
    ("IT Support Engineer", "HR Systems Co", True),
    ("Desktop Support Technician", "Workshop Store", True),
    ("IT Support Engineer", "Salesforce", True),
    ("IT Support Engineer", "Throughline Ltd", True),
    # Word boundary inside the title itself: "shop" must not fire
    # inside "photoshop".
    ("Photoshop Support Engineer", "Acme", True),
    # Plain required-phrase matches.
    ("IT Specialist", "Acme", True),
    ("Help Desk Engineer", "Acme", True),
    ("IT Support Specialist", "Acme", True),
    # Bare "Technical Support" matches: "technical support" is a
    # required phrase — recall over precision (noise is fine,
    # missing a good job is not). See the matcher docstring.
    ("Technical Support", "Acme", True),
    # These match via the bare "technical support" required phrase.
    ("Technical Support Specialist Level 1 – VMware by Broadcom", "Acme", True),
    ("Technical Support Team Lead", "Acme", True),
    # Call-centre rejections still work.
    ("Technical Support Agent", "Acme", False),
    ("Customer Support Representative", "Acme", False),
    ("Call Center IT Support", "Acme", False),
    ("IT Support (Call Center)", "Acme", False),
    # Coordinator decision (integration): sector/industry words were
    # removed from the reject list — with title-only matching + a
    # mandatory IT required phrase they could only veto IT jobs in
    # that industry. Recall over precision (owner bias).
    ("Medical IT Support", "Acme", True),
    ("Quality Systems IT Support", "Acme", True),
    # ...but the call-centre / customer-service family still rejects.
    ("Customer Service IT Support", "Acme", False),
    # Review fix M2 (2026-12-08): required phrases match on word
    # boundaries, not substrings — "audit support" contains
    # "it support" as a substring but is not an IT job. The boundary
    # fix alone kills the substring accidents (Audit Specialist,
    # Benefit/Credit Support Officer, Wait Support Agent). "Audit
    # Support Engineer" still matched afterwards — not on a
    # substring, but on the whole required phrase "support engineer"
    # — so "audit support" is also a reject: an audit-domain support
    # engineer is not an IT job by any reading.
    ("Audit Support Engineer", "Acme", False),
    ("Audit Specialist", "Acme", False),
    ("Benefit Support Officer", "Acme", False),
    ("Credit Support Officer", "Acme", False),
    ("Wait Support Agent", "Acme", False),
    # ...while the real phrases still match. "Unit Support Engineer"
    # stays True: it matches on the whole phrase "support engineer"
    # (a genuine phrase match, not the "it support" substring).
    ("Unit Support Engineer", "Acme", True),
    ("IT Support Engineer", "Acme", True),
    ("IT Specialist", "Acme", True),
    # Review fix M3 (2026-12-08): "Help Desk Agent" (spaced) is the
    # common spelling of the call-centre title; only the one-word
    # spelling was rejected before.
    ("Help Desk Agent", "Acme", False),
    ("Helpdesk Agent", "Acme", False),
]


def test_www_linkedin_link_matches_no_eg_host_gate():
    # Integration (P0c): the old eg.linkedin.com host gate is gone.
    # Real LinkedIn links are www.linkedin.com (and eg.linkedin.com);
    # geoId scopes the search to Egypt, not the link host.
    j = job("IT Support Engineer", "Acme")
    j["link"] = "https://www.linkedin.com/jobs/view/it-support-engineer-at-acme-1234567890"
    assert matcher.match(j) is True
    j2 = job("IT Support Engineer", "Acme")
    j2["link"] = "https://eg.linkedin.com/jobs/view/it-support-engineer-at-acme-1234567890"
    assert matcher.match(j2) is True


@pytest.mark.parametrize("title,company,expected", C2_CASES)
def test_c2_regression_table(title, company, expected):
    assert matcher.match(job(title, company)) is expected


def test_match_records_profile_matched_phrase_and_score():
    j = job("IT Support Engineer", "Acme")
    assert matcher.match(j) is True
    assert j["profile"] == "IT_SUPPORT"
    assert j["matched_phrase"] == "it support"
    assert j["score"] == 10


def test_match_records_it_operations_as_matched_phrase():
    j = job("IT Operations Specialist", "Acme")
    assert matcher.match(j) is True
    assert j["matched_phrase"] == "it operations"
    assert j["score"] == 10


def test_score_is_ten_plus_two_per_matched_optional_phrase():
    # "active directory" + "windows server" are whole optional phrases.
    j = job("IT Support Engineer Active Directory Windows Server", "Acme")
    assert matcher.match(j) is True
    assert j["score"] == 10 + 2 + 2


def test_score_counts_each_optional_phrase_once():
    j = job("IT Support Troubleshooting Troubleshooting", "Acme")
    assert matcher.match(j) is True
    assert j["score"] == 10 + 2


def test_match_does_not_mutate_the_raw_title():
    # normalize() is for matching only: the stored job keeps its raw
    # title, parentheses, location and Arabic included.
    raw = "IT Support (Alexandria) - مسائي"
    j = job(raw, "Acme")
    assert matcher.match(j) is True
    assert j["title"] == raw


def test_normalize_keeps_parenthetical_content_for_matching():
    # Parentheses are stripped as characters, but their contents stay:
    # "(Call Center)" must still be visible to the reject check.
    assert matcher.normalize("IT Support (Call Center)") == "it support call center"
    assert matcher.normalize("IT Support (Alexandria) - مسائي") == "it support alexandria"


def test_keywords_from_profiles_is_sorted_required_phrases():
    assert matcher.keywords_from_profiles() == [
        "application support",
        "desktop support",
        "end user support",
        "help desk",
        "information systems officer",
        "information technology specialist",
        "infrastructure support",
        "it administrator",
        "it executive",
        "it officer",
        "it operations",
        "it specialist",
        "it support",
        "it technician",
        "linux administrator",
        "mis officer",
        "mis specialist",
        "network administrator",
        "service desk",
        "support engineer",
        "system admin",
        "system administrator",
        "technical support",
        "technical support engineer",
        "windows administrator",
    ]


def test_match_records_technical_support_as_matched_phrase():
    # Coordinator decision 2026-12-08: bare "technical support" is a
    # required phrase; the first matching phrase in profile order is
    # recorded (see test_keywords... for the full 25-phrase list).
    j = job("Technical Support Team Lead", "Acme")
    assert matcher.match(j) is True
    assert j["matched_phrase"] == "technical support"
    assert j["score"] == 10
    j2 = job("Technical Support", "Acme")
    assert matcher.match(j2) is True
    assert j2["matched_phrase"] == "technical support"


def test_cross_key_is_normalized_title_pipe_company():
    j = job("IT Support Engineer", "Salesforce")
    assert matcher.cross_key(j) == "it support engineer | salesforce"


def test_cross_key_is_case_insensitive():
    assert matcher.cross_key(job("IT Support Engineer", "Acme")) == (
        matcher.cross_key(job("it support engineer", "ACME"))
    )


def test_canonical_and_cross_key_tolerate_company_none():
    # Review fix H1 (2026-12-08): Tanqeeb/Radarak confidential
    # postings legitimately return company=None; canonical() used to
    # raise TypeError and the job was silently dropped every run.
    tanqeeb_job = {
        "title": "IT Support",
        "company": None,
        "link": "https://egypt.tanqeeb.com/jobs-in-egypt/all/jobs/123.html",
    }
    assert matcher.canonical(tanqeeb_job) == "it support"
    assert matcher.cross_key(tanqeeb_job) == "it support | "
    assert matcher.match(tanqeeb_job) is True
    radarak_job = {
        "title": "Help Desk Engineer",
        "company": None,
        "link": "https://careers.example.com/job/1",
    }
    assert matcher.canonical(radarak_job) == "help desk engineer"
    assert matcher.cross_key(radarak_job) == "help desk engineer | "
    assert matcher.match(radarak_job) is True


def test_canonical_and_cross_key_tolerate_title_none():
    # Defensive twin of the H1 fix: a job with no title at all must
    # not crash the matcher/dedup path either.
    j = {"title": None, "company": None, "link": "https://example.com/1"}
    assert matcher.canonical(j) == ""
    assert matcher.cross_key(j) == " | "
    assert matcher.match(j) is False


def test_canonical_tolerates_link_none():
    # Review fix R5 (2026-12-08): job.get("link", "") returns None
    # when the key exists with value None, and `in None` raises
    # TypeError. Missing key was already fine; None must be too.
    j = {"title": "IT Support", "company": "Acme", "link": None}
    assert matcher.canonical(j) == "it support acme"
    j2 = {"title": "IT Support", "company": "Acme"}
    assert matcher.canonical(j2) == "it support acme"


def test_profiles_load_from_any_working_directory(tmp_path):
    # Profiles are resolved relative to the matcher package, not the
    # cwd: a fresh interpreter started elsewhere must still match.
    code = (
        "import sys; sys.path.insert(0, %r);"
        "from core.matcher import match;"
        "print(match({'title': 'IT Support Engineer', 'company': 'Acme'}))"
        % str(ROOT)
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT)
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "True"


def test_missing_profiles_raises_a_clear_error(tmp_path, monkeypatch):
    monkeypatch.setattr(matcher, "_PROFILES_PATH", tmp_path / "no-such-profiles.json")
    monkeypatch.setattr(matcher, "_PROFILES_CACHE", None)
    with pytest.raises(RuntimeError, match="profiles.json"):
        matcher.match(job("IT Support Engineer", "Acme"))


def test_malformed_profiles_raises_a_clear_error(tmp_path, monkeypatch):
    bad = tmp_path / "profiles.json"
    bad.write_text("{not valid json", encoding="utf-8")
    monkeypatch.setattr(matcher, "_PROFILES_PATH", bad)
    monkeypatch.setattr(matcher, "_PROFILES_CACHE", None)
    with pytest.raises(RuntimeError, match="profiles.json"):
        matcher.match(job("IT Support Engineer", "Acme"))


# ---------------------------------------------------------------------------
# ranked alerts: record WHICH optional phrases hit.
# ---------------------------------------------------------------------------
def test_match_records_optional_hits_in_profile_order():
    # Title hits "vmware" before "active directory" in the title, but
    # the recorded list follows PROFILE order, not title order, so the
    # alert line is deterministic.
    j = job("IT Support Engineer VMware Active Directory", "Acme")
    assert matcher.match(j) is True
    assert j["optional_hits"] == ["active directory", "vmware"]
    assert j["score"] == 10 + 2 + 2


def test_match_records_empty_optional_hits_when_none_hit():
    j = job("IT Support Engineer", "Acme")
    assert matcher.match(j) is True
    assert j["optional_hits"] == []
    assert j["score"] == 10


def test_find_optional_hits_is_profile_order_and_dedupes():
    # "troubleshooting" twice still counts once; order is the order
    # of the phrase list passed in, not the order in the text.
    assert matcher.find_optional_hits(
        "Troubleshooting VMware troubleshooting",
        ["vmware", "active directory", "troubleshooting"],
    ) == ["vmware", "troubleshooting"]


def test_find_optional_hits_uses_word_boundaries():
    # "network" must not fire inside "networking"; "dns" must not
    # fire inside "dnssec"-style tokens.
    assert matcher.find_optional_hits(
        "IT Support Networking Dnssec", ["network", "dns"]
    ) == []


# ---------------------------------------------------------------------------
# recruiter-ad stripping (real Tanqeeb examples,
# 2026-12-08 live evidence; titles here are IT-titled variants so the
# reject — not the missing required phrase — is what decides).
# ---------------------------------------------------------------------------
RECRUITER_REJECT_CASES = [
    # Real: "Teacher of English (Talent Pool-Ismailia)",
    # "Node.js Developer (Talent Pool)", "Talent Pool - Store Supervisor".
    ("IT Support Engineer (Talent Pool)", "Acme"),
    ("IT Support Engineer - Join Our Talent Pool", "Acme"),
    ("IT Support Engineer - Talent Pool, Shape Future Opportunities", "Acme"),
    # Real: "(English C1) Customer Support Consultant (Future Openings)".
    ("IT Support Engineer (Future Openings)", "Acme"),
    # Real: "General Application (Future Opportunities) - Egypt".
    ("IT Support Engineer (Future Opportunities)", "Acme"),
    ("IT Support Engineer - General Application", "Acme"),
    ("IT Support Engineer (General Application)", "Acme"),
]


@pytest.mark.parametrize("title,company", RECRUITER_REJECT_CASES)
def test_recruiter_ads_are_rejected(title, company):
    assert matcher.match(job(title, company)) is False


def test_on_behalf_of_is_not_a_reject():
    # DECISION: the only live "on behalf" hit was
    # "Director of the Department of Project Follow-Up on Behalf of
    # Others" — a genuine job title, NOT a recruiter repost. A bare
    # "on behalf of" pattern would false-positive on genuine titles,
    # and the matcher has no conjunction logic to narrow it (e.g.
    # "on behalf of" + client/recruiter context), so the pattern is
    # DROPPED, not narrowed. This test pins that decision: a genuine
    # IT title carrying "on behalf of" still matches.
    assert matcher.match(job("IT Support Engineer on Behalf of the Department", "Acme")) is True


@pytest.mark.parametrize(
    "title,company",
    [
        # Genuine direct-employer jobs the new patterns must NOT catch.
        ("IT Support Engineer", "Acme"),
        ("IT Support Supervisor", "Acme"),
        ("Hospital IT Support Engineer", "Acme"),
        ("IT Support Engineer", "Talent Pool Recruitment Ltd"),
        ("IT Support Engineer", "Future Opportunities Group"),
        ("IT Support Engineer", "General Application Services"),
    ],
)
def test_genuine_jobs_not_caught_by_recruiter_rejects(title, company):
    # The last three pin the title-only rule: a recruiter-ish COMPANY
    # name must never veto an IT title (same rule as the C2 table).
    assert matcher.match(job(title, company)) is True
