"""Wiring tests: Wuzzuf sitemap adapter in the live path (main.py).

TDD note: these tests were written BEFORE the wiring existed and
watched failing first (no SITEMAP_SNAPSHOT_PATH on main, no
"wuzzuf-sitemap" in core.sources.SOURCES, no diff gate).

No network, no Telegram. The real matcher runs (profiles.json);
fetchers and the notifier are always faked. Snapshot + state.db
live under tmp_path.
"""
import os
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)  # matcher.py opens profiles.json relative to cwd

import main as main_mod
from core import dedup
from core import wuzzuf_sitemap

OLD_LINK = "https://wuzzuf.net/jobs/p/AAAAAAAAAAAA-it-support-engineer-cairo-egypt"
NEW_LINK = "https://wuzzuf.net/jobs/p/BBBBBBBBBBBB-it-support-specialist-alexandria-egypt"
THIRD_LINK = "https://wuzzuf.net/jobs/p/CCCCCCCCCCCC-help-desk-support-cairo-egypt"


def _sitemap_job(link, title="IT Support Engineer Cairo Egypt"):
    # Sitemap jobs: slug title, company/location/date all None.
    return {
        "title": title,
        "company": None,
        "link": link,
        "source": "wuzzuf",
        "location": None,
        "posted_date": None,
    }


class FakeBotControl:
    def __init__(self, paused=False):
        self.paused = paused
        self.poll_calls = 0

    def poll_commands(self, dry_run=False):
        self.poll_calls += 1
        return {"handled": 0}

    def is_paused(self):
        return self.paused


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """Isolated state.db + snapshot path + faked notifier/bot."""
    db = tmp_path / "state.db"
    snapshot = tmp_path / "wuzzuf_sitemap_snapshot.json"
    monkeypatch.setattr(dedup, "DB", str(db))
    monkeypatch.setattr(main_mod, "SITEMAP_SNAPSHOT_PATH", snapshot)
    monkeypatch.setenv("BOT_TOKEN", "test-token-123")
    monkeypatch.setenv("CHAT_ID", "12345")
    monkeypatch.setattr(time, "sleep", lambda _s: None)
    sent = []
    messages = []

    def fake_send(job, dry_run=False):
        sent.append((job, dry_run))
        return True

    def fake_send_message(text, dry_run=False):
        messages.append((text, dry_run))
        return {"ok": True}

    monkeypatch.setattr(main_mod, "notifier_send", fake_send)
    monkeypatch.setattr(main_mod, "notifier_send_message", fake_send_message)
    monkeypatch.setattr(main_mod, "get_keywords", lambda dry_run=False: ["it support"])
    bot = FakeBotControl()
    monkeypatch.setattr(main_mod, "bot_control", bot)
    return {"db": db, "snapshot": snapshot, "sent": sent,
            "messages": messages, "bot": bot}


def _run_sitemap(monkeypatch, jobs, argv=None, fail_fetch=False):
    calls = []

    def fake_fetch(keyword, **kwargs):
        calls.append(keyword)
        if fail_fetch:
            raise RuntimeError("sitemap down")
        return [dict(job) for job in jobs]

    monkeypatch.setattr(
        main_mod, "SOURCES", [("wuzzuf-sitemap", fake_fetch)])
    rc = main_mod.main(argv or [])
    return rc, calls


# ------------------------------------------------------- adapter shape ----

def test_adapter_callable_through_call_fetch_shape(monkeypatch):
    # Prototype review H1: the adapter must be callable through
    # main._call_fetch's shape (keyword + max_pages) and return the
    # cached inventory regardless of keyword.
    jobs = [_sitemap_job(OLD_LINK)]
    monkeypatch.setattr(
        wuzzuf_sitemap, "fetch_sitemap_jobs", lambda session=None: list(jobs))
    wuzzuf_sitemap._JOBS_CACHE["data"] = None
    wuzzuf_sitemap._JOBS_CACHE["error"] = None
    try:
        got = main_mod._call_fetch(
            wuzzuf_sitemap.fetch_jobs, "it support", {"max_pages": 3})
        assert [j["link"] for j in got] == [OLD_LINK]
        got2 = main_mod._call_fetch(
            wuzzuf_sitemap.fetch_jobs, "help desk", {"max_pages": 3})
        assert [j["link"] for j in got2] == [OLD_LINK]  # keyword ignored
    finally:
        wuzzuf_sitemap._JOBS_CACHE["data"] = None
        wuzzuf_sitemap._JOBS_CACHE["error"] = None


def test_sitemap_source_registered_in_sources():
    from core.sources import SOURCES

    names = dict(SOURCES)
    assert "wuzzuf-sitemap" in names
    assert names["wuzzuf-sitemap"] is wuzzuf_sitemap.fetch_jobs
    # The Wuzzuf SEARCH source stays registered as-is (it 403s and
    # alerts — that alert is the honest signal; do not silence it).
    assert "wuzzuf" in names


# ------------------------------------------------------- seed-first ----

def test_seed_first_run_sends_nothing_and_saves_snapshot(monkeypatch, env):
    jobs = [_sitemap_job(OLD_LINK),
            _sitemap_job(NEW_LINK, "IT Support Specialist Alexandria Egypt")]
    rc, _calls = _run_sitemap(monkeypatch, jobs)
    assert rc == 0
    assert env["sent"] == []  # first wired run seeds, never alerts
    assert env["snapshot"].exists()
    assert wuzzuf_sitemap.load_url_snapshot(env["snapshot"]) == {
        OLD_LINK, NEW_LINK}
    # A second run with the same inventory still sends nothing:
    # the diff vs the seeded snapshot is empty.
    rc, _calls = _run_sitemap(monkeypatch, jobs)
    assert rc == 0
    assert env["sent"] == []


def test_diff_gating_only_new_urls_eligible(monkeypatch, env):
    # Pre-seed with the old URL only; the run sees old + new.
    wuzzuf_sitemap.save_url_snapshot(env["snapshot"], {OLD_LINK})
    old = _sitemap_job(OLD_LINK)
    new = _sitemap_job(NEW_LINK, "IT Support Specialist Alexandria Egypt")
    rc, _calls = _run_sitemap(monkeypatch, [old, new])
    assert rc == 0
    assert [job["link"] for job, _ in env["sent"]] == [NEW_LINK]
    # The old URL is never re-alerted on the next run either, even
    # though its posted_date is None (the cold-start cap would allow
    # an unknown-date job — the diff gate, not the cap, decides here).
    rc, _calls = _run_sitemap(monkeypatch, [old, new])
    assert rc == 0
    assert len(env["sent"]) == 1  # only the first run's new-job send


def test_new_url_job_sent_on_cold_start_despite_unknown_date(monkeypatch, env):
    # Cold start (no state.db) + posted_date None + new URL: the diff
    # gate admits it. The cold-start cap only applies when a date is
    # known, so it must not block a genuinely new sitemap job.
    wuzzuf_sitemap.save_url_snapshot(env["snapshot"], {OLD_LINK})
    assert env["db"].exists() is False
    new = _sitemap_job(NEW_LINK, "IT Support Specialist Alexandria Egypt")
    rc, _calls = _run_sitemap(monkeypatch, [new])
    assert rc == 0
    assert [job["link"] for job, _ in env["sent"]] == [NEW_LINK]


def test_corrupt_snapshot_seeds_and_never_alerts(monkeypatch, env):
    env["snapshot"].write_text("{not json", encoding="utf-8")
    jobs = [_sitemap_job(OLD_LINK)]
    rc, _calls = _run_sitemap(monkeypatch, jobs)
    assert rc == 0
    assert env["sent"] == []  # corrupt snapshot -> treated as empty -> seed
    assert wuzzuf_sitemap.load_url_snapshot(env["snapshot"]) == {OLD_LINK}


def test_snapshot_saved_at_end_of_successful_run(monkeypatch, env):
    # Non-seed run: the snapshot advances to the CURRENT inventory
    # only after the run (so a crash mid-send cannot lose unsent
    # new jobs — same reason baselines are recorded at the end).
    wuzzuf_sitemap.save_url_snapshot(env["snapshot"], {OLD_LINK})
    # The real adapter returns the WHOLE inventory every call, so
    # the fake does too: old + new + third. Only the new ones send,
    # and the snapshot advances to the full current inventory.
    old = _sitemap_job(OLD_LINK)
    new = _sitemap_job(NEW_LINK, "IT Support Specialist Alexandria Egypt")
    third = _sitemap_job(THIRD_LINK, "Help Desk Support Cairo Egypt")
    rc, _calls = _run_sitemap(monkeypatch, [old, new, third])
    assert rc == 0
    assert [job["link"] for job, _ in env["sent"]] == [NEW_LINK, THIRD_LINK]
    assert wuzzuf_sitemap.load_url_snapshot(env["snapshot"]) == {
        OLD_LINK, NEW_LINK, THIRD_LINK}


# ------------------------------------------------------- dry-run / failure ----

def test_dry_run_writes_no_snapshot_and_no_state_db(monkeypatch, env, capsys):
    jobs = [_sitemap_job(OLD_LINK)]
    rc, _calls = _run_sitemap(monkeypatch, jobs, argv=["--dry-run"])
    assert rc == 0
    assert env["sent"] == []
    assert env["snapshot"].exists() is False  # seed simulated, not written
    assert env["db"].exists() is False
    out = capsys.readouterr().out
    assert "seed" in out.lower()


def test_dry_run_with_snapshot_does_not_rewrite_it(monkeypatch, env):
    wuzzuf_sitemap.save_url_snapshot(env["snapshot"], {OLD_LINK})
    before = env["snapshot"].read_bytes()
    new = _sitemap_job(NEW_LINK, "IT Support Specialist Alexandria Egypt")
    rc, _calls = _run_sitemap(monkeypatch, [new], argv=["--dry-run"])
    assert rc == 0
    assert env["snapshot"].read_bytes() == before


def test_fetch_failure_leaves_snapshot_untouched(monkeypatch, env):
    wuzzuf_sitemap.save_url_snapshot(env["snapshot"], {OLD_LINK})
    before = env["snapshot"].read_bytes()
    rc, _calls = _run_sitemap(monkeypatch, [], fail_fetch=True)
    assert rc == 1  # only source, all failed
    assert env["snapshot"].read_bytes() == before
    # The existing source-failure alert path handles it (0 jobs).
    assert any("wuzzuf-sitemap" in text for text, _ in env["messages"])


def test_sitemap_fetched_once_per_run_despite_many_keywords(monkeypatch, env):
    # The generic loop calls fetch once per keyword (25x); the
    # sitemap is a whole-file inventory, so it must be fetched and
    # processed ONCE per run — no 25x matching, no inflated counts.
    monkeypatch.setattr(
        main_mod, "get_keywords",
        lambda dry_run=False: ["it support", "help desk", "sysadmin"])
    wuzzuf_sitemap.save_url_snapshot(env["snapshot"], {OLD_LINK})
    new = _sitemap_job(NEW_LINK, "IT Support Specialist Alexandria Egypt")
    rc, calls = _run_sitemap(monkeypatch, [new])
    assert rc == 0
    assert calls == ["it support"]  # one fetch, first keyword only
    assert len(env["sent"]) == 1


def test_sitemap_gets_no_keyword_pacing_sleep(monkeypatch, env):
    # The sitemap is not a keyword host: no 1.5 s pacing sleeps
    # inside its fetch (the per-process cache already makes it one
    # download). Pin the scope: linkedin/tanqeeb only.
    sleeps = []
    monkeypatch.setattr(time, "sleep", lambda s: sleeps.append(s))
    monkeypatch.setattr(
        main_mod, "get_keywords",
        lambda dry_run=False: ["it support", "help desk"])
    wuzzuf_sitemap.save_url_snapshot(env["snapshot"], {OLD_LINK})
    new = _sitemap_job(NEW_LINK, "IT Support Specialist Alexandria Egypt")
    rc, _calls = _run_sitemap(monkeypatch, [new])
    assert rc == 0
    # Exactly one 1.5 s sleep: the Telegram send-rate delay for the
    # one sent job. Two keywords with pacing would add two more.
    assert sleeps == [1.5]


# ------------------------------------------------- fix round 2026-12-08 ----
# Reviews of the wiring (code + security, both PASS WITH FIXES) found
# one Medium: the end-of-run snapshot advance was unconditional on
# send outcome, so a sitemap job whose alert failed was consumed by
# the snapshot and never alerted (dedup never saw it). These tests
# were written BEFORE the fix and watched failing first.

def test_failed_send_does_not_consume_sitemap_job(monkeypatch, env):
    # M1 (both reviews): run 1, Telegram down for the new job -> the
    # snapshot must NOT advance past it and dedup must not know it;
    # run 2, Telegram healthy -> the job sends.
    from core.matcher import canonical
    from core.notifier import TelegramError

    wuzzuf_sitemap.save_url_snapshot(env["snapshot"], {OLD_LINK})
    old = _sitemap_job(OLD_LINK)
    new = _sitemap_job(NEW_LINK, "IT Support Specialist Alexandria Egypt")

    def failing_send(job, dry_run=False):
        raise TelegramError("simulated Telegram outage")

    monkeypatch.setattr(main_mod, "notifier_send", failing_send)
    rc, _calls = _run_sitemap(monkeypatch, [old, new])
    assert rc == 0
    assert env["sent"] == []
    assert wuzzuf_sitemap.load_url_snapshot(env["snapshot"]) == {OLD_LINK}
    hid = dedup.job_id(canonical(new))
    assert dedup.exists(hid, dedup.cross_key(new)) is False

    def healthy_send(job, dry_run=False):
        env["sent"].append((job, dry_run))
        return True

    monkeypatch.setattr(main_mod, "notifier_send", healthy_send)
    rc, _calls = _run_sitemap(monkeypatch, [old, new])
    assert rc == 0
    assert [job["link"] for job, _ in env["sent"]] == [NEW_LINK]
    assert wuzzuf_sitemap.load_url_snapshot(env["snapshot"]) == {
        OLD_LINK, NEW_LINK}


def test_dropped_sitemap_job_not_consumed_by_snapshot(monkeypatch, env):
    # M1, allowlist-drop variant: notifier_send returning False means
    # "not marked seen; will be re-evaluated next run" — the snapshot
    # must honour that promise too.
    wuzzuf_sitemap.save_url_snapshot(env["snapshot"], {OLD_LINK})
    old = _sitemap_job(OLD_LINK)
    new = _sitemap_job(NEW_LINK, "IT Support Specialist Alexandria Egypt")

    monkeypatch.setattr(main_mod, "notifier_send", lambda job, dry_run=False: False)
    rc, _calls = _run_sitemap(monkeypatch, [old, new])
    assert rc == 0
    assert env["sent"] == []
    assert wuzzuf_sitemap.load_url_snapshot(env["snapshot"]) == {OLD_LINK}

    def healthy_send(job, dry_run=False):
        env["sent"].append((job, dry_run))
        return True

    monkeypatch.setattr(main_mod, "notifier_send", healthy_send)
    rc, _calls = _run_sitemap(monkeypatch, [old, new])
    assert rc == 0
    assert [job["link"] for job, _ in env["sent"]] == [NEW_LINK]


def test_excluded_sitemap_job_not_consumed_by_snapshot(monkeypatch, env):
    # Security L4: an excluded sitemap job is never marked seen, so
    # clearing the exclusion must let it notify later — the snapshot
    # must not consume it in the meantime.
    dedup.init()
    dedup.set_exclusions(["specialist"])
    wuzzuf_sitemap.save_url_snapshot(env["snapshot"], {OLD_LINK})
    old = _sitemap_job(OLD_LINK)
    new = _sitemap_job(NEW_LINK, "IT Support Specialist Alexandria Egypt")
    rc, _calls = _run_sitemap(monkeypatch, [old, new])
    assert rc == 0
    assert env["sent"] == []
    assert wuzzuf_sitemap.load_url_snapshot(env["snapshot"]) == {OLD_LINK}

    dedup.set_exclusions([])
    rc, _calls = _run_sitemap(monkeypatch, [old, new])
    assert rc == 0
    assert [job["link"] for job, _ in env["sent"]] == [NEW_LINK]


def test_matcher_rejected_sitemap_job_is_consumed(monkeypatch, env):
    # The other side of M1: a new URL the matcher rejects WAS
    # evaluated (it would only be rejected again), so the snapshot
    # DOES advance past it — otherwise it would re-diff every run.
    wuzzuf_sitemap.save_url_snapshot(env["snapshot"], {OLD_LINK})
    old = _sitemap_job(OLD_LINK)
    new = _sitemap_job(NEW_LINK, "IT Support Specialist Alexandria Egypt")
    nonmatch = _sitemap_job(
        "https://wuzzuf.net/jobs/p/DDDDDDDDDDDD-accountant-cairo-egypt",
        "Accountant Cairo Egypt")
    rc, _calls = _run_sitemap(monkeypatch, [old, new, nonmatch])
    assert rc == 0
    assert [job["link"] for job, _ in env["sent"]] == [NEW_LINK]
    assert wuzzuf_sitemap.load_url_snapshot(env["snapshot"]) == {
        OLD_LINK, NEW_LINK, nonmatch["link"]}


def test_held_sitemap_job_is_consumed_and_flushes_next_run(monkeypatch, env):
    # Paused/holding was already safe and must stay safe: a held
    # sitemap job goes to pending, the snapshot advances past it
    # (the pending row is the delivery record), and the next
    # unpaused run flushes it exactly once.
    env["bot"].paused = True
    wuzzuf_sitemap.save_url_snapshot(env["snapshot"], {OLD_LINK})
    old = _sitemap_job(OLD_LINK)
    new = _sitemap_job(NEW_LINK, "IT Support Specialist Alexandria Egypt")
    rc, _calls = _run_sitemap(monkeypatch, [old, new])
    assert rc == 0
    assert env["sent"] == []
    assert dedup.count_pending() == 1
    assert wuzzuf_sitemap.load_url_snapshot(env["snapshot"]) == {
        OLD_LINK, NEW_LINK}

    env["bot"].paused = False
    rc, _calls = _run_sitemap(monkeypatch, [old, new])
    assert rc == 0
    assert [job["link"] for job, _ in env["sent"]] == [NEW_LINK]
    assert dedup.count_pending() == 0


def test_successful_empty_fetch_leaves_snapshot_untouched(monkeypatch, env):
    # Code L3: a fetch that SUCCEEDS with zero jobs (0 errors) must
    # leave the snapshot byte-identical and fire the failure alert —
    # the exception path is pinned, this path was only code-read.
    wuzzuf_sitemap.save_url_snapshot(env["snapshot"], {OLD_LINK})
    before = env["snapshot"].read_bytes()
    rc, _calls = _run_sitemap(monkeypatch, [])
    assert rc == 1  # only source, all failed
    assert env["snapshot"].read_bytes() == before
    assert any("wuzzuf-sitemap" in text for text, _ in env["messages"])


def test_linkless_fetch_does_not_overwrite_snapshot(monkeypatch, env):
    # Code L1: sitemap_ok must measure the link set the snapshot
    # stores, not the raw job count — a fetch returning jobs with no
    # usable links must not overwrite a good snapshot with an empty
    # set (which would re-seed and swallow a day's new jobs).
    wuzzuf_sitemap.save_url_snapshot(env["snapshot"], {OLD_LINK})
    linkless = {
        "title": "IT Support Engineer Cairo Egypt",
        "company": None,
        "link": None,
        "source": "wuzzuf",
        "location": None,
        "posted_date": None,
    }
    rc, _calls = _run_sitemap(monkeypatch, [linkless])
    assert rc == 0  # inventory non-empty: source counts healthy
    assert wuzzuf_sitemap.load_url_snapshot(env["snapshot"]) == {OLD_LINK}


def test_snapshot_write_failure_at_gate_degrades_run(monkeypatch, env):
    # Code L2, gate side: a snapshot write failure (seed path — the
    # diff branch never writes) must degrade to a sitemap fetch
    # failure for this run, not abort the whole run.
    def boom(path, urls):
        raise OSError("disk full")

    monkeypatch.setattr(wuzzuf_sitemap, "save_url_snapshot", boom)
    old = _sitemap_job(OLD_LINK)
    new = _sitemap_job(NEW_LINK, "IT Support Specialist Alexandria Egypt")
    rc, _calls = _run_sitemap(monkeypatch, [old, new])
    assert rc == 1  # only source, degraded to failed
    assert env["sent"] == []
    assert any("wuzzuf-sitemap" in text for text, _ in env["messages"])
    assert env["snapshot"].exists() is False


def test_snapshot_write_failure_at_end_of_run_does_not_fail_run(
        monkeypatch, env, capsys):
    # Code L2, end-of-run side: the sends already succeeded and are
    # deduped, so a snapshot write failure must log and continue,
    # not fail the run.
    wuzzuf_sitemap.save_url_snapshot(env["snapshot"], {OLD_LINK})

    def boom(path, urls):
        raise OSError("disk full")

    monkeypatch.setattr(wuzzuf_sitemap, "save_url_snapshot", boom)
    old = _sitemap_job(OLD_LINK)
    new = _sitemap_job(NEW_LINK, "IT Support Specialist Alexandria Egypt")
    rc, _calls = _run_sitemap(monkeypatch, [old, new])
    assert rc == 0
    assert [job["link"] for job, _ in env["sent"]] == [NEW_LINK]
    out = capsys.readouterr().out
    assert "snapshot" in out.lower() and "fail" in out.lower()


def test_sitemap_log_line_does_not_claim_keyword_fetch(monkeypatch, env, capsys):
    # Nit N1: the per-source line said the sitemap was fetched
    # "across N keywords" although the inventory is fetched once.
    monkeypatch.setattr(
        main_mod, "get_keywords",
        lambda dry_run=False: ["it support", "help desk", "sysadmin"])
    wuzzuf_sitemap.save_url_snapshot(env["snapshot"], {OLD_LINK})
    new = _sitemap_job(NEW_LINK, "IT Support Specialist Alexandria Egypt")
    rc, _calls = _run_sitemap(monkeypatch, [new])
    assert rc == 0
    out = capsys.readouterr().out
    line = [l for l in out.splitlines()
            if l.startswith("[wuzzuf-sitemap] fetched")]
    assert len(line) == 1
    assert "keywords" not in line[0]
    assert "fetched once" in line[0]
