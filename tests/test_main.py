"""Tests for main.py — dry-run end-to-end with mocked fetchers + notifier.

No network, no Telegram. The real matcher runs (profiles.json) unless a
test patches main.match; fetchers and the notifier are always faked.
"""
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)  # matcher.py opens profiles.json relative to cwd

import main as main_mod
from core import dedup


def _job(title="IT Support Engineer", company="Acme Ltd", link="https://wuzzuf.net/jobs/p/123-it-support", **extra):
    job = {
        "title": title,
        "company": company,
        "link": link,
        "source": "Wuzzuf",
        "location": "Alexandria",
        "posted_date": None,
    }
    job.update(extra)
    return job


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
    """Isolated state.db + faked notifier + faked bot control."""
    db = tmp_path / "state.db"
    monkeypatch.setattr(dedup, "DB", str(db))
    monkeypatch.setenv("BOT_TOKEN", "test-token-123")
    monkeypatch.setenv("CHAT_ID", "12345")
    # Code re-review nit N1 (2026-12-08): the suite doubled in time
    # because LinkedIn pacing (1.5 s/keyword) and the send delay
    # (1.5 s/send) run unmocked in main-level tests. Patch sleep out:
    # the pacing behaviour is covered by the delay constant + the
    # live dry run, not by wall-clock time in unit tests.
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
    return {"db": db, "sent": sent, "messages": messages, "bot": bot}


def _run(monkeypatch, jobs, argv=None, fail_fetch=False):
    def fake_fetch(keyword):
        if fail_fetch:
            raise RuntimeError("source down")
        return list(jobs)

    # SOURCES is a list of (name, fetch_fn) tuples (core/sources.py).
    monkeypatch.setattr(main_mod, "SOURCES", [("fake", fake_fetch)])
    return main_mod.main(argv or [])


def test_dry_run_prints_instead_of_sending(monkeypatch, env, capsys):
    rc = _run(monkeypatch, [_job()], argv=["--dry-run"])
    assert rc == 0
    # Dry run never touches Telegram: the fakes record calls, send_message
    # must not have been used for alerts/digest either.
    assert env["messages"] == []
    assert env["bot"].poll_calls == 0  # polling would consume real updates
    out = capsys.readouterr().out
    assert "DRY RUN" in out
    # ...and never marks the job seen: a dry run must not consume jobs.
    from core.matcher import canonical

    assert dedup.exists(dedup.job_id(canonical(_job()))) is False


def test_confirmed_send_marks_seen_and_second_run_skips(monkeypatch, env):
    job = _job()
    assert _run(monkeypatch, [job]) == 0
    assert len(env["sent"]) == 1
    from core.matcher import canonical

    assert dedup.exists(dedup.job_id(canonical(job))) is True
    assert _run(monkeypatch, [job]) == 0
    assert len(env["sent"]) == 1  # not re-sent


def test_send_failure_does_not_mark_seen(monkeypatch, env):
    def failing_send(job, dry_run=False):
        from core.notifier import TelegramError

        raise TelegramError("403 blocked")

    monkeypatch.setattr(main_mod, "notifier_send", failing_send)
    job = _job()
    assert _run(monkeypatch, [job]) == 0  # run continues despite the failure
    from core.matcher import canonical

    assert dedup.exists(dedup.job_id(canonical(job))) is False
    # A failure alert was attempted (Telegram itself may be down; the
    # attempt + the log + the run's error count carry that).
    assert any("failed" in text.lower() or "error" in text.lower() for text, _ in env["messages"])


def test_all_sources_fail_exits_nonzero(monkeypatch, env):
    assert _run(monkeypatch, [], fail_fetch=True) == 1


def test_one_source_failing_does_not_fail_run(monkeypatch, env):
    def ok_fetch(keyword):
        return [_job()]

    def bad_fetch(keyword):
        raise RuntimeError("boom")

    monkeypatch.setattr(main_mod, "SOURCES", [("bad", bad_fetch), ("ok", ok_fetch)])
    assert main_mod.main([]) == 0
    assert len(env["sent"]) == 1


def test_jobs_sorted_best_first(monkeypatch, env):
    def matching(job):
        job["score"] = job.get("_score", 0)
        job["matched_phrase"] = "it support"
        return True

    monkeypatch.setattr(main_mod, "match", matching)
    weak = _job(title="IT Support", link="https://wuzzuf.net/jobs/p/1-a", _score=0)
    strong = _job(title="IT Support Engineer", link="https://wuzzuf.net/jobs/p/2-b", _score=5)
    mid = _job(title="IT Support Specialist", link="https://wuzzuf.net/jobs/p/3-c", _score=2)
    assert _run(monkeypatch, [weak, strong, mid]) == 0
    assert [job["link"] for job, _ in env["sent"]] == [
        "https://wuzzuf.net/jobs/p/2-b",
        "https://wuzzuf.net/jobs/p/3-c",
        "https://wuzzuf.net/jobs/p/1-a",
    ]


# ------------------------------------------- wiring ----
def test_enrichment_runs_before_send_and_in_dry_run(monkeypatch, env):
    # Enrichment must run in dry-run too, so extraction can be
    # verified without sending anything.
    calls = []

    def fake_enrich(jobs):
        calls.append([job["link"] for job in jobs])
        return {"enriched": 0, "skipped_cap": 0, "skipped_budget": 0, "failed": 0}

    monkeypatch.setattr(main_mod, "enrich_matched", fake_enrich)
    job = _job(link="https://egypt.tanqeeb.com/jobs-in-egypt/all/jobs/1.html",
               source="tanqeeb")
    assert _run(monkeypatch, [job], argv=["--dry-run"]) == 0
    assert len(calls) == 1
    assert calls[0] == [job["link"]]


def test_enrichment_failure_never_fails_run_or_blocks_alert(monkeypatch, env):
    # Description enrichment is ranking-only: if it explodes, the
    # title-matched alert still goes out in the same run.
    def boom(jobs):
        raise RuntimeError("description fetch exploded")

    monkeypatch.setattr(main_mod, "enrich_matched", boom)
    assert _run(monkeypatch, [_job()]) == 0
    assert len(env["sent"]) == 1


def _cfg(**overrides):
    # No digest, no quiet hours, no instant_alerts: instant pings
    # only; the heartbeat is an
    # immediate alert on failure + non-zero exit when all sources fail.
    cfg = {
        "max_pages": 3,
        "dedup_ttl_days": 90,
        "cold_start_max_age_hours": 24,
    }
    cfg.update(overrides)
    return cfg


def test_one_failing_source_triggers_immediate_alert(monkeypatch, env):
    # Heartbeat: a source failing on every
    # keyword triggers an immediate Telegram alert; the run still
    # succeeds because the other source worked.
    def ok_fetch(keyword):
        return [_job()]

    def bad_fetch(keyword):
        raise RuntimeError("boom")

    monkeypatch.setattr(main_mod, "SOURCES", [("bad", bad_fetch), ("ok", ok_fetch)])
    assert main_mod.main([]) == 0
    assert len(env["sent"]) == 1
    assert any("failed" in text.lower() for text, _ in env["messages"])


# ------------------------------------------------------- backfill window ----

def test_backfill_window_gap_to_bucket_mapping():
    # the LinkedIn f_TPR window is the
    # smallest bucket covering the gap since the last successful run.
    # Gap <= ~70 min -> r3600 (hourly cron on time); up to ~25h ->
    # r86400 (a skipped/delayed run); larger -> r604800 (past week).
    # No prior successful run (cold start) -> r86400, matching the
    # 24h cold-start cap. Dedup suppresses repeats, so widening is safe.
    from datetime import timedelta

    now = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)
    w = main_mod.backfill_window
    assert w(None, now) == "r86400"
    assert w(now - timedelta(minutes=10), now) == "r3600"
    assert w(now - timedelta(minutes=70), now) == "r3600"
    assert w(now - timedelta(minutes=71), now) == "r86400"
    assert w(now - timedelta(hours=3), now) == "r86400"
    assert w(now - timedelta(hours=25), now) == "r86400"
    assert w(now - timedelta(hours=25, minutes=1), now) == "r604800"
    assert w(now - timedelta(days=8), now) == "r604800"


def test_backfill_window_passed_to_linkedin_fetcher(monkeypatch, env):
    # A fetcher that accepts `window` receives the bucket computed from
    # the last-successful-run timestamp in state.db meta; a fetcher
    # without a window parameter (e.g. Wuzzuf) is called without it.
    # The legacy global key is read as a fallback when no per-source
    # key exists.
    from datetime import timedelta

    seen_windows = []
    seen_calls = []

    def linkedin_fetch(keyword, window="r3600", **kwargs):
        seen_windows.append(window)
        return [_job()]

    def wuzzuf_fetch(keyword, **kwargs):
        seen_calls.append(keyword)
        return []

    # Last successful run 3 hours ago -> r86400 bucket.
    dedup.init()
    last = datetime.now(timezone.utc) - timedelta(hours=3)
    dedup.set_meta("last_successful_run", str(int(last.timestamp())))
    monkeypatch.setattr(
        main_mod, "SOURCES",
        [("linkedin", linkedin_fetch), ("wuzzuf", wuzzuf_fetch)],
    )
    assert main_mod.main([]) == 0
    assert seen_windows and all(w == "r86400" for w in seen_windows)
    assert seen_calls  # wuzzuf still called (no window param needed)


def test_per_source_backfill_baseline(monkeypatch, env):
    # Review fix H2 (2026-12-08): the baseline is per source. LinkedIn
    # failing while Tanqeeb succeeds must not advance LinkedIn's
    # baseline — otherwise the next run uses r3600 and never re-fetches
    # the LinkedIn jobs posted during the outage.
    def bad_fetch(keyword):
        raise RuntimeError("boom")

    def ok_fetch(keyword):
        return [_job()]

    monkeypatch.setattr(main_mod, "SOURCES", [("linkedin", bad_fetch), ("tanqeeb", ok_fetch)])
    assert main_mod.main([]) == 0
    assert dedup.get_meta("last_successful_run:tanqeeb") is not None
    assert dedup.get_meta("last_successful_run:linkedin") is None
    assert dedup.get_meta("last_successful_run") is None  # no global key written anymore
    # Next run: LinkedIn has no baseline -> r86400 (backfill preserved),
    # even though Tanqeeb's baseline is seconds old.
    seen = []

    def recording_fetch(keyword, window="r3600", **kwargs):
        seen.append(window)
        return [_job()]

    monkeypatch.setattr(main_mod, "SOURCES", [("linkedin", recording_fetch)])
    assert main_mod.main([]) == 0
    assert seen == ["r86400"]


def test_linkedin_window_uses_its_own_baseline(monkeypatch, env):
    # Review fix H2: each source's window comes from its OWN baseline.
    from datetime import timedelta

    dedup.init()
    now = datetime.now(timezone.utc)
    dedup.set_meta("last_successful_run:linkedin",
                   str(int((now - timedelta(minutes=10)).timestamp())))
    dedup.set_meta("last_successful_run:tanqeeb",
                   str(int((now - timedelta(hours=3)).timestamp())))
    seen = []

    def recording_fetch(keyword, window="r3600", **kwargs):
        seen.append(window)
        return [_job()]

    monkeypatch.setattr(main_mod, "SOURCES", [("linkedin", recording_fetch)])
    assert main_mod.main([]) == 0
    assert seen == ["r3600"]  # LinkedIn's own 10-min gap, not Tanqeeb's 3h


def test_linkedin_pacing_runs_on_failure_path(monkeypatch, env):
    # Review fix R3 (2026-12-08): the 1.5 s LinkedIn inter-keyword
    # sleep must run after a RAISING keyword too — the old position
    # after the job loop was skipped by the except block's `continue`,
    # so pacing was absent exactly when 429s were happening.
    sleeps = []
    monkeypatch.setattr(time, "sleep", lambda s: sleeps.append(s))

    def bad_fetch(keyword):
        raise RuntimeError("boom")

    monkeypatch.setattr(main_mod, "SOURCES", [("linkedin", bad_fetch)])
    assert main_mod.main([]) == 1  # all sources failed
    assert sleeps == [1.5]  # literal: 1.5 s between keywords


def test_tanqeeb_pacing_runs_per_keyword(monkeypatch, env):
    # Owner decision 2026-12-08: Tanqeeb gets the same 1.5 s
    # inter-keyword pacing as LinkedIn, so the robots.txt-decision
    # reasoning ("slow, 1.5 s between keywords") is literally true
    # for the source the decision is about. One sleep per keyword.
    sleeps = []
    monkeypatch.setattr(time, "sleep", lambda s: sleeps.append(s))
    monkeypatch.setattr(
        main_mod, "get_keywords",
        lambda dry_run=False: ["it support", "help desk", "sysadmin"],
    )

    def ok_fetch(keyword):
        return []

    monkeypatch.setattr(main_mod, "SOURCES", [("tanqeeb", ok_fetch)])
    main_mod.main([])
    assert sleeps == [1.5, 1.5, 1.5]


def test_tanqeeb_pacing_runs_on_failure_path(monkeypatch, env):
    # Same `finally` guarantee as LinkedIn: the 1.5 s
    # Tanqeeb inter-keyword sleep must run after a RAISING keyword too,
    # so pacing is present exactly when the host is failing.
    sleeps = []
    monkeypatch.setattr(time, "sleep", lambda s: sleeps.append(s))

    def bad_fetch(keyword):
        raise RuntimeError("boom")

    monkeypatch.setattr(main_mod, "SOURCES", [("tanqeeb", bad_fetch)])
    assert main_mod.main([]) == 1  # all sources failed
    assert sleeps == [1.5]


def test_linkedin_pacing_runs_per_keyword(monkeypatch, env):
    # Success path, not just the failure path: one
    # 1.5 s sleep per LinkedIn keyword, unchanged by the Tanqeeb
    # extension. Empty fetch so no send-delay sleep pollutes the list.
    sleeps = []
    monkeypatch.setattr(time, "sleep", lambda s: sleeps.append(s))
    monkeypatch.setattr(
        main_mod, "get_keywords",
        lambda dry_run=False: ["it support", "help desk"],
    )

    def ok_fetch(keyword):
        return []

    monkeypatch.setattr(main_mod, "SOURCES", [("linkedin", ok_fetch)])
    main_mod.main([])
    assert sleeps == [1.5, 1.5]


def test_unpaced_source_gets_no_keyword_sleep(monkeypatch, env):
    # Scope pin: the 1.5 s pacing applies to LinkedIn and Tanqeeb
    # only. Other sources (here Radarak) must not pick up the delay.
    sleeps = []
    monkeypatch.setattr(time, "sleep", lambda s: sleeps.append(s))
    monkeypatch.setattr(
        main_mod, "get_keywords",
        lambda dry_run=False: ["it support", "help desk"],
    )

    def ok_fetch(keyword):
        return []

    monkeypatch.setattr(main_mod, "SOURCES", [("radarak", ok_fetch)])
    main_mod.main([])
    assert sleeps == []


def test_fetch_error_line_logs_http_status(monkeypatch, env, capsys):
    # Review fix R4 (2026-12-08): the 429 rate must be visible in run
    # logs so the pacing delay can be tuned — the error line carries
    # FetchError.status and the per-source summary counts 429s.
    from core.fetch import FetchError

    def bad_fetch(keyword):
        raise FetchError("rate limited", status=429, url="https://x/")

    monkeypatch.setattr(main_mod, "SOURCES", [("linkedin", bad_fetch)])
    assert main_mod.main([]) == 1
    out = capsys.readouterr().out
    assert "status=429" in out
    assert "(1 HTTP 429)" in out


def test_empty_source_counts_as_failure(monkeypatch, env):
    # Review fix H3 (2026-12-08): zero jobs across all keywords is a
    # source failure, not a quiet day — it gets the failure alert and
    # is excluded from sources_ok.
    def empty_fetch(keyword):
        return []

    def ok_fetch(keyword):
        return [_job()]

    monkeypatch.setattr(main_mod, "SOURCES", [("empty", empty_fetch), ("ok", ok_fetch)])
    assert main_mod.main([]) == 0  # the other source worked
    assert len(env["sent"]) == 1
    assert any(
        "empty" in text and ("no jobs" in text.lower() or "failed" in text.lower())
        for text, _ in env["messages"]
    )
    # All sources empty -> exit 1.
    monkeypatch.setattr(main_mod, "SOURCES", [("empty", empty_fetch)])
    assert main_mod.main([]) == 1


@pytest.mark.parametrize("silenced", ["wuzzuf", "tanqeeb"])
def test_known_blocked_source_failure_sends_no_alert(monkeypatch, env, silenced):
    # Wuzzuf search and Tanqeeb return HTTP 403 from GitHub Actions
    # on every run; their failure alerts are known noise and stay
    # silenced. The source still counts as failed (not sources_ok)
    # and the other source keeps the run at exit 0.
    def bad_fetch(keyword):
        raise RuntimeError("403 blocked")

    def ok_fetch(keyword):
        return [_job()]

    monkeypatch.setattr(
        main_mod, "SOURCES", [(silenced, bad_fetch), ("ok", ok_fetch)]
    )
    assert main_mod.main([]) == 0
    assert len(env["sent"]) == 1
    assert env["messages"] == []


def test_linkedin_failure_still_sends_alert(monkeypatch, env):
    # Silencing is scoped to the two known-blocked sources only:
    # a LinkedIn failure still raises its Telegram failure alert.
    def bad_fetch(keyword):
        raise RuntimeError("source down")

    def ok_fetch(keyword):
        return [_job()]

    monkeypatch.setattr(
        main_mod, "SOURCES", [("linkedin", bad_fetch), ("ok", ok_fetch)]
    )
    assert main_mod.main([]) == 0
    assert any("linkedin" in text for text, _ in env["messages"])


def test_crash_mid_send_leaves_baselines_unmoved(monkeypatch, env):
    # Review fix M5's actual property (code re-review R8, 2026-12-08):
    # a run that dies after fetching but during sending must not
    # advance any baseline — otherwise the next run shrinks its
    # window and loses the unsent jobs. A non-TelegramError from the
    # send loop is outside the per-job try, so it propagates out of
    # main() like a real crash/timeout.
    def crashing_send(job, dry_run=False):
        raise RuntimeError("runner died mid-send")

    monkeypatch.setattr(main_mod, "notifier_send", crashing_send)
    with pytest.raises(RuntimeError):
        _run(monkeypatch, [_job()])
    assert dedup.get_meta("last_successful_run:fake") is None
    # The job was never marked seen either, so it retries next run.
    from core.matcher import canonical

    assert dedup.exists(dedup.job_id(canonical(_job()))) is False


def test_last_successful_run_recorded_after_successful_run(monkeypatch, env):
    dedup.init()
    assert dedup.get_meta("last_successful_run:fake") is None
    assert _run(monkeypatch, [_job()]) == 0
    recorded = dedup.get_meta("last_successful_run:fake")
    assert recorded is not None
    # Epoch seconds, roughly now.
    assert abs(int(recorded) - int(datetime.now(timezone.utc).timestamp())) < 300
    # The old run-global key is no longer written.
    assert dedup.get_meta("last_successful_run") is None


def test_dry_run_does_not_record_last_successful_run(monkeypatch, env):
    # A dry run must not move the backfill baseline: it consumes no
    # jobs, so the next real run must still backfill from the last
    # REAL successful run.
    assert _run(monkeypatch, [_job()], argv=["--dry-run"]) == 0
    assert dedup.get_meta("last_successful_run:fake") is None
    # Review fix M6: a dry run must not create state.db at all.
    assert env["db"].exists() is False


def test_dry_run_creates_no_state_db(monkeypatch, env):
    # Review fix M6 (2026-12-08): a dry run on a fresh checkout used
    # to create state.db (dedup.init + sqlite3.connect side effects),
    # which consumed the cold-start protection of the next real run.
    assert env["db"].exists() is False
    assert _run(monkeypatch, [_job()], argv=["--dry-run"]) == 0
    assert env["db"].exists() is False


def test_legacy_md5_rows_trigger_cold_start_cap(monkeypatch, env):
    # Review fix M1 (2026-12-08): an existing state.db full of
    # MD5-length ids can never match a new SHA id, so the upgrade run
    # is a cold start for cap purposes — the old job must NOT
    # re-notify in a burst.
    monkeypatch.setattr(main_mod, "load_config", lambda path=None: _cfg())
    dedup.init()
    dedup.add("a" * 32)  # legacy MD5-length row
    old = _job(title="IT Support", link="https://wuzzuf.net/jobs/p/10-old", posted_date="2026-12-01T10:00:00")
    recent = _job(
        title="IT Support Specialist",
        link="https://wuzzuf.net/jobs/p/12-new",
        posted_date=datetime.now(timezone.utc).isoformat(),
    )
    assert _run(monkeypatch, [old, recent]) == 0
    sent_links = [job["link"] for job, _ in env["sent"]]
    assert "https://wuzzuf.net/jobs/p/10-old" not in sent_links
    assert "https://wuzzuf.net/jobs/p/12-new" in sent_links


def test_company_none_job_notifies(monkeypatch, env):
    # Review fix H1 (2026-12-08): a Tanqeeb/Radarak job with
    # company=None must notify, not crash canonical()/cross_key()
    # and drop silently every run.
    job = _job(title="IT Support", company=None,
               link="https://egypt.tanqeeb.com/jobs-in-egypt/all/jobs/123.html")
    assert _run(monkeypatch, [job]) == 0
    assert len(env["sent"]) == 1


def test_date_only_posted_date_ages_from_end_of_day(monkeypatch, env):
    # Review fix M7 (2026-12-08): a job dated "yesterday" (date-only,
    # which is what the fetchers produce) is hours old at a 01:00
    # run, not >24h — it must notify on a cold start.
    from datetime import timedelta

    monkeypatch.setattr(main_mod, "load_config", lambda path=None: _cfg())
    yesterday = (datetime.now(timezone.utc) - timedelta(days=1)).date().isoformat()
    job = _job(title="IT Support", link="https://wuzzuf.net/jobs/p/20-yday", posted_date=yesterday)
    assert env["db"].exists() is False  # cold start
    assert _run(monkeypatch, [job]) == 0
    assert [j["link"] for j, _ in env["sent"]] == ["https://wuzzuf.net/jobs/p/20-yday"]


# --------------------------------------------------- cross-source dedup ----

def test_same_job_from_two_sources_notifies_once(monkeypatch, env):
    # the same title+company on LinkedIn and
    # Wuzzuf (different platform links) notifies exactly once.
    linkedin_job = _job(
        title="IT Support Engineer", company="Acme Ltd",
        link="https://www.linkedin.com/jobs/view/it-support-engineer-at-acme-111",
    )
    wuzzuf_job = _job(
        title="IT Support Engineer", company="Acme Ltd",
        link="https://wuzzuf.net/jobs/p/999-it-support-engineer",
    )

    def linkedin_fetch(keyword):
        return [linkedin_job]

    def wuzzuf_fetch(keyword):
        return [wuzzuf_job]

    monkeypatch.setattr(
        main_mod, "SOURCES",
        [("linkedin", linkedin_fetch), ("wuzzuf", wuzzuf_fetch)],
    )
    assert main_mod.main([]) == 0
    assert len(env["sent"]) == 1


def test_paused_holds_notifications_as_pending(monkeypatch, env):
    env["bot"].paused = True
    monkeypatch.setattr(main_mod, "load_config", lambda path=None: _cfg())
    assert _run(monkeypatch, [_job()]) == 0
    assert env["sent"] == []
    assert dedup.count_pending() == 1


def test_cold_start_cap_skips_old_jobs_with_known_date(monkeypatch, env):
    monkeypatch.setattr(main_mod, "load_config", lambda path=None: _cfg())
    old = _job(title="IT Support", link="https://wuzzuf.net/jobs/p/10-old", posted_date="2026-12-01T10:00:00")
    unknown = _job(title="IT Support Engineer", link="https://wuzzuf.net/jobs/p/11-new", posted_date=None)
    recent = _job(
        title="IT Support Specialist",
        link="https://wuzzuf.net/jobs/p/12-new",
        posted_date=datetime.now(timezone.utc).isoformat(),
    )
    assert env["db"].exists() is False  # cold start: no state.db yet
    assert _run(monkeypatch, [old, unknown, recent]) == 0
    sent_links = [job["link"] for job, _ in env["sent"]]
    assert "https://wuzzuf.net/jobs/p/10-old" not in sent_links  # too old on cold start
    assert "https://wuzzuf.net/jobs/p/11-new" in sent_links  # unknown date: allowed
    assert "https://wuzzuf.net/jobs/p/12-new" in sent_links  # recent: allowed


def test_parse_posted_date():
    assert main_mod._parse_posted_date(None) is None
    assert main_mod._parse_posted_date("not a date") is None
    dt = main_mod._parse_posted_date("2026-12-08T10:00:00")
    assert dt is not None and dt.year == 2026 and dt.month == 12 and dt.day == 8
    dt2 = main_mod._parse_posted_date("2026-12-08")
    assert dt2 is not None and dt2.day == 8
    # Review fix M7 (2026-12-08): date-only values age from end of
    # day, not midnight.
    assert dt2.hour == 23 and dt2.minute == 59 and dt2.second == 59
    dt3 = main_mod._parse_posted_date("07 Dec 2026")
    assert dt3 is not None and dt3.hour == 23 and dt3.minute == 59
    # A full datetime keeps its own time.
    assert main_mod._parse_posted_date("2026-12-08T10:00:00").hour == 10
    # Review fix L10 (2026-12-08): absurd/un-parseable digit counts
    # return None instead of raising ValueError/OverflowError.
    assert main_mod._parse_posted_date("99999999999999999999999 hours ago") is None
    assert main_mod._parse_posted_date("100000 days ago") is None
    assert main_mod._parse_posted_date("9" * 5000 + " hours ago") is None


# ------------------------------------------------- presets/exclusions/saved ----

# Captured at import time (before any fixture patches main.get_keywords).
ORIG_GET_KEYWORDS = main_mod.get_keywords


def test_get_keywords_honours_active_preset(monkeypatch, env):
    # The env fixture fakes get_keywords and bot_control; restore the
    # real ones for this test so the preset path is exercised end to end.
    from core import bot_control

    monkeypatch.setattr(main_mod, "get_keywords", ORIG_GET_KEYWORDS)
    monkeypatch.setattr(main_mod, "bot_control", bot_control)
    dedup.init()
    dedup.set_meta("active_preset", "help-desk")
    got = main_mod.get_keywords()
    assert got == bot_control.preset_keywords("help-desk")
    assert "system administrator" not in got
    dedup.set_meta("active_preset", "all")
    assert len(main_mod.get_keywords()) == 25


def test_excluded_title_not_sent_but_genuine_match_is(monkeypatch, env):
    dedup.init()
    dedup.set_exclusions(["manager"])
    mgr = _job(title="IT Support Manager", link="https://wuzzuf.net/jobs/p/1-mgr")
    eng = _job(title="IT Support Engineer", link="https://wuzzuf.net/jobs/p/2-eng")
    assert _run(monkeypatch, [mgr, eng]) == 0
    assert [job["link"] for job, _ in env["sent"]] == ["https://wuzzuf.net/jobs/p/2-eng"]


def test_excluded_job_not_marked_seen_so_it_recovers(monkeypatch, env):
    # Exclusions are user-toggleable: an excluded job must NOT be
    # marked seen, or clearing the exclusion could never surface it.
    from core.matcher import canonical

    dedup.init()
    dedup.set_exclusions(["manager"])
    mgr = _job(title="IT Support Manager", link="https://wuzzuf.net/jobs/p/1-mgr")
    assert _run(monkeypatch, [mgr]) == 0
    assert env["sent"] == []
    assert dedup.exists(dedup.job_id(canonical(mgr))) is False
    dedup.set_exclusions([])
    assert _run(monkeypatch, [mgr]) == 0
    assert len(env["sent"]) == 1


def test_excluded_held_job_stays_pending_on_flush(monkeypatch, env):
    # A job held while paused, then excluded before resume, must not
    # be flushed: the exclusion was added before it was ever sent.
    env["bot"].paused = True
    job = _job(title="IT Support Manager", link="https://wuzzuf.net/jobs/p/1-mgr")
    assert _run(monkeypatch, [job]) == 0
    assert dedup.count_pending() == 1
    dedup.set_exclusions(["manager"])
    env["bot"].paused = False
    assert _run(monkeypatch, [job]) == 0
    assert env["sent"] == []
    assert dedup.count_pending() == 1


def test_snapshot_written_on_confirmed_send(monkeypatch, env):
    from core.matcher import canonical

    # The fixture date must stay inside the 24h cold-start cap on any
    # run date: a fixed 2026-12-07 aged out on 2026-12-09, the job was
    # skipped, and the run failed (Actions #3991/#3992).
    today = datetime.now(timezone.utc).date().isoformat()
    job = _job(posted_date=today)
    assert _run(monkeypatch, [job]) == 0
    assert len(env["sent"]) == 1
    snap = dedup.get_job_snapshot(dedup.job_id(canonical(job)))
    assert snap is not None
    assert snap["title"] == "IT Support Engineer"
    assert snap["company"] == "Acme Ltd"
    assert snap["posted_date"] == today


def test_snapshot_written_when_held_job_flushes(monkeypatch, env):
    from core.matcher import canonical

    # Same relative date as test_snapshot_written_on_confirmed_send:
    # a fixed date ages past the 24h cold-start cap and the held job
    # is skipped instead of flushed (Actions #3991/#3992).
    today = datetime.now(timezone.utc).date().isoformat()
    env["bot"].paused = True
    job = _job(posted_date=today)
    assert _run(monkeypatch, [job]) == 0
    assert env["sent"] == []
    env["bot"].paused = False
    assert _run(monkeypatch, [job]) == 0
    assert len(env["sent"]) == 1
    snap = dedup.get_job_snapshot(dedup.job_id(canonical(job)))
    assert snap is not None and snap["title"] == "IT Support Engineer"


def test_get_keywords_falls_back_to_all_on_stale_preset(tmp_path, monkeypatch):
    # Review fix H1: a stale stored preset (renamed in profiles.json)
    # must not kill the run — fall back to "all" with a loud log and
    # a Telegram failure alert naming the stale preset.
    from core import bot_control

    monkeypatch.setattr(dedup, "DB", str(tmp_path / "state.db"))
    dedup.init()
    dedup.set_meta("active_preset", "renamed-preset")
    alerts = []
    monkeypatch.setattr(main_mod, "_send_alert",
                        lambda text, dry_run: alerts.append((text, dry_run)))
    keywords = ORIG_GET_KEYWORDS(dry_run=True)
    assert keywords == bot_control.preset_keywords("all")
    assert len(keywords) == 25
    assert len(alerts) == 1
    assert "renamed-preset" in alerts[0][0]
    assert alerts[0][1] is True  # dry_run passed through to the alert


def test_get_keywords_still_fails_loudly_on_broken_preset_definition(tmp_path, monkeypatch):
    # Review fix H1: only the unknown-NAME case falls back. A broken
    # preset definition (load_presets raises) is a config error and
    # still fails loudly — /preset cannot repair it either.
    import pytest

    from core import bot_control

    monkeypatch.setattr(dedup, "DB", str(tmp_path / "state.db"))
    dedup.init()
    dedup.set_meta("active_preset", "help-desk")
    monkeypatch.setattr(bot_control, "load_presets",
                        lambda: (_ for _ in ()).throw(ValueError("bad preset")))
    with pytest.raises(RuntimeError, match="could not derive"):
        ORIG_GET_KEYWORDS()


def test_get_keywords_still_fails_loudly_on_unreadable_profiles(tmp_path, monkeypatch):
    # Review fix H1: a missing/corrupt profiles.json still fails
    # loudly — the fallback must never mask it.
    import pytest

    from core import bot_control

    monkeypatch.setattr(dedup, "DB", str(tmp_path / "state.db"))
    dedup.init()
    monkeypatch.setattr(bot_control, "keywords_from_profiles",
                        lambda: (_ for _ in ()).throw(RuntimeError("profiles.json unreadable")))
    with pytest.raises(RuntimeError, match="could not derive"):
        ORIG_GET_KEYWORDS()


def test_get_keywords_fallback_alert_strips_bare_urls(tmp_path, monkeypatch):
    # Review fix L8: the stale-preset alert echoes the stored name —
    # a bare domain in it must not render as a clickable link. The
    # log line still carries the raw name for debugging.
    from core import bot_control

    monkeypatch.setattr(dedup, "DB", str(tmp_path / "state.db"))
    dedup.init()
    dedup.set_meta("active_preset", "evil.com")
    alerts = []
    monkeypatch.setattr(main_mod, "_send_alert",
                        lambda text, dry_run: alerts.append((text, dry_run)))
    keywords = ORIG_GET_KEYWORDS(dry_run=True)
    assert keywords == bot_control.preset_keywords("all")
    assert len(alerts) == 1
    assert "evil.com" not in alerts[0][0]
    assert "unknown" in alerts[0][0].lower()
