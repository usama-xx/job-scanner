"""Tests for core/dedup.py — SHA-256 ids, cross-source keys, prune, meta/pending.

All state lives in a tmp SQLite file; no network, no Telegram.
"""
import hashlib
import sqlite3
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core import dedup


@pytest.fixture()
def db(tmp_path, monkeypatch):
    path = tmp_path / "state.db"
    monkeypatch.setattr(dedup, "DB", str(path))
    dedup.init()
    return path


def test_job_id_is_sha256_not_md5():
    got = dedup.job_id("linkedin:123")
    assert got == hashlib.sha256(b"linkedin:123").hexdigest()
    assert len(got) == 64
    assert got != hashlib.md5(b"linkedin:123").hexdigest()


def test_exists_add_roundtrip(db):
    assert dedup.exists("linkedin:1") is False
    dedup.add("linkedin:1")
    assert dedup.exists("linkedin:1") is True
    dedup.add("linkedin:1")  # idempotent
    assert dedup.exists("linkedin:1") is True


def test_cross_key_checked_and_stored(db):
    dedup.add("linkedin:1", cross_key="cross:it support engineer acme ltd")
    # Same job from another source, different platform id, same cross key.
    assert dedup.exists("wuzzuf:99", cross_key="cross:it support engineer acme ltd") is True
    assert dedup.exists("wuzzuf:99", cross_key="cross:something else") is False
    assert dedup.exists("wuzzuf:99") is False


def test_cross_key_normalizes_title_and_company():
    a = dedup.cross_key({"title": "IT Support Engineer", "company": "Acme Ltd"})
    b = dedup.cross_key({"title": "  it support engineer ", "company": "ACME LTD"})
    assert a == b
    assert a.startswith("cross:")


def test_prune_removes_rows_older_than_ttl(db):
    now = int(time.time())
    with sqlite3.connect(str(db), timeout=30) as con:
        con.execute("INSERT INTO seen VALUES (?,?)", ("old-job", now - 100 * 86400))
        con.execute("INSERT INTO seen VALUES (?,?)", ("recent-job", now - 10 * 86400))
    removed = dedup.prune(days=90)
    assert removed == 1
    assert dedup.exists("old-job") is False
    assert dedup.exists("recent-job") is True


def test_prune_default_is_90_days(db):
    now = int(time.time())
    with sqlite3.connect(str(db), timeout=30) as con:
        con.execute("INSERT INTO seen VALUES (?,?)", ("old-job", now - 91 * 86400))
    assert dedup.prune() == 1


def test_log_status_reports_missing_db(tmp_path, monkeypatch, capsys):
    missing = tmp_path / "nope.db"
    monkeypatch.setattr(dedup, "DB", str(missing))
    dedup.log_status()
    out = capsys.readouterr().out
    assert "exists=False" in out


def test_log_status_reports_row_count(db, capsys):
    dedup.add("linkedin:1")
    dedup.add("linkedin:2")
    dedup.log_status()
    out = capsys.readouterr().out
    assert "exists=True" in out
    assert "2" in out


def test_meta_roundtrip(db):
    # Arbitrary meta key (no digest exists in this scanner).
    assert dedup.get_meta("last_successful_run") is None
    dedup.set_meta("last_successful_run", "2026-12-08")
    assert dedup.get_meta("last_successful_run") == "2026-12-08"


def test_pending_roundtrip(db):
    job = {"title": "IT Support", "company": "Acme", "link": "https://wuzzuf.net/jobs/p/1-x"}
    assert dedup.list_pending() == []
    dedup.add_pending("wuzzuf:1", job)
    dedup.add_pending("wuzzuf:1", job)  # idempotent, no duplicates
    pending = dedup.list_pending()
    assert len(pending) == 1
    pid, stored_job, _ts = pending[0]
    assert pid == "wuzzuf:1"
    assert stored_job["title"] == "IT Support"
    assert dedup.count_pending() == 1
    dedup.remove_pending("wuzzuf:1")
    assert dedup.list_pending() == []


def test_tracked_applied_saved_roundtrip(db):
    # reply-based /applied and /saved.
    job_id = dedup.job_id("linkedin:123")
    assert dedup.count_tracked("applied") == 0
    assert dedup.count_tracked("saved") == 0
    assert dedup.is_tracked(job_id, "applied") is False
    dedup.track_job(job_id, "applied")
    dedup.track_job(job_id, "applied")  # idempotent
    assert dedup.is_tracked(job_id, "applied") is True
    assert dedup.is_tracked(job_id, "saved") is False
    assert dedup.count_tracked("applied") == 1
    dedup.track_job(job_id, "saved")
    assert dedup.count_tracked("saved") == 1
    with pytest.raises(ValueError):
        dedup.track_job(job_id, "ignored")  # only applied/saved exist


def test_find_seen_by_prefix(db):
    full_id = dedup.job_id("linkedin:123")
    dedup.add(full_id)
    assert dedup.find_seen_by_prefix(full_id[:8]) == full_id
    assert dedup.find_seen_by_prefix("ffffffff") is None
    assert dedup.find_seen_by_prefix("not-hex!!") is None


def test_find_seen_by_prefix_picks_most_recent_on_collision(db):
    # Review fix L1/L8 (2026-12-08): refs are 8 chars now, and when
    # two ids share a prefix the most recently seen one wins instead
    # of an arbitrary LIMIT 1 row.
    now = int(time.time())
    older = "abcdef12" + "00" * 28
    newer = "abcdef12" + "11" * 28
    with sqlite3.connect(str(db), timeout=30) as con:
        con.execute("INSERT INTO seen VALUES (?,?)", (older, now - 100))
        con.execute("INSERT INTO seen VALUES (?,?)", (newer, now))
    assert dedup.find_seen_by_prefix("abcdef12") == newer
    assert dedup.find_seen_by_prefix("abcdef1200") == older
    assert dedup.find_seen_by_prefix("abcdef1211") == newer


def test_has_legacy_ids_detects_md5_length_rows(db):
    # Review fix M1 (2026-12-08): 32-hex-char rows are pre-Phase-2
    # MD5 ids; 64-hex rows are SHA-256; "cross:" keys are neither.
    assert dedup.has_legacy_ids() is False
    dedup.add(dedup.job_id("linkedin:1"))  # 64 hex
    dedup.add("cross:it support engineer acme")
    assert dedup.has_legacy_ids() is False
    dedup.add("a" * 32)  # legacy MD5-length id
    assert dedup.has_legacy_ids() is True


def test_has_legacy_ids_false_when_no_table(tmp_path, monkeypatch):
    missing = tmp_path / "nope.db"
    monkeypatch.setattr(dedup, "DB", str(missing))
    assert dedup.has_legacy_ids() is False


def test_list_pending_skips_corrupt_row(db, capsys):
    # Review fix L10 (2026-12-08): one corrupt pending row must not
    # abort the run — it is skipped and logged.
    import sqlite3 as _sqlite3

    job = {"title": "IT Support", "company": "Acme", "link": "https://wuzzuf.net/jobs/p/1-x"}
    dedup.add_pending("wuzzuf:1", job)
    with _sqlite3.connect(str(db), timeout=30) as con:
        con.execute(
            "INSERT INTO pending VALUES (?,?,?)",
            ("wuzzuf:bad", "{not valid json", int(time.time())),
        )
    pending = dedup.list_pending()
    assert [pid for pid, _, _ in pending] == ["wuzzuf:1"]
    assert "corrupt pending row" in capsys.readouterr().out


def test_reads_do_not_create_missing_db(tmp_path, monkeypatch):
    # Review fix M6 (2026-12-08): read helpers use a read-only
    # connection, so a dry run on a fresh checkout must not create
    # state.db as a side effect of a SELECT.
    missing = tmp_path / "state.db"
    monkeypatch.setattr(dedup, "DB", str(missing))
    assert dedup.exists("linkedin:1") is False
    assert dedup.get_meta("last_successful_run") is None
    assert dedup.count_seen() == 0
    assert dedup.list_pending() == []
    assert dedup.find_seen_by_prefix("abcdef12") is None
    assert dedup.has_legacy_ids() is False
    assert missing.exists() is False


# ------------------------------------------------ exclusions ----

def test_exclusions_roundtrip_and_clear(db):
    assert dedup.get_exclusions() == []
    dedup.set_exclusions(["manager", "call center"])
    assert dedup.get_exclusions() == ["manager", "call center"]
    dedup.set_exclusions([])
    assert dedup.get_exclusions() == []


def test_exclusions_corrupt_meta_returns_empty(db, capsys):
    dedup.set_meta("exclusions", "{not json")
    assert dedup.get_exclusions() == []
    assert "exclusions" in capsys.readouterr().out.lower()


def test_exclusions_survive_init(db):
    dedup.set_exclusions(["manager"])
    dedup.init()
    assert dedup.get_exclusions() == ["manager"]


def test_exclusions_do_not_create_missing_db(tmp_path, monkeypatch):
    # Read helpers use the read-only connection: listing exclusions
    # on a fresh checkout must not create state.db.
    missing = tmp_path / "state.db"
    monkeypatch.setattr(dedup, "DB", str(missing))
    assert dedup.get_exclusions() == []
    assert missing.exists() is False


# ------------------------------------------- job snapshots ----

def test_job_snapshot_roundtrip(db):
    job = {
        "title": "IT Support",
        "company": "Acme",
        "link": "https://wuzzuf.net/jobs/p/1-x",
        "posted_date": "2026-12-07",
        "source": "Wuzzuf",
    }
    assert dedup.get_job_snapshot("nope") is None
    dedup.save_job_snapshot("jid1", job)
    snap = dedup.get_job_snapshot("jid1")
    assert snap["title"] == "IT Support"
    assert snap["company"] == "Acme"
    assert snap["posted_date"] == "2026-12-07"
    assert snap["source"] == "Wuzzuf"
    # A later send overwrites the snapshot with the newer job dict.
    dedup.save_job_snapshot("jid1", dict(job, title="IT Support Engineer"))
    assert dedup.get_job_snapshot("jid1")["title"] == "IT Support Engineer"


def test_job_snapshot_skips_corrupt_row(db, capsys):
    dedup.save_job_snapshot("jid1", {"title": "IT Support"})
    with sqlite3.connect(str(db), timeout=30) as con:
        con.execute(
            "INSERT INTO job_snapshots VALUES (?,?,?)",
            ("jid-bad", "{not valid json", int(time.time())),
        )
    assert dedup.get_job_snapshot("jid-bad") is None
    assert "corrupt job snapshot" in capsys.readouterr().out


def test_list_tracked_newest_first(db):
    now = int(time.time())
    with sqlite3.connect(str(db), timeout=30) as con:
        con.execute("INSERT INTO tracked VALUES (?,?,?)", ("old-id", "saved", now - 100))
        con.execute("INSERT INTO tracked VALUES (?,?,?)", ("new-id", "saved", now))
        con.execute("INSERT INTO tracked VALUES (?,?,?)", ("applied-id", "applied", now))
    rows = dedup.list_tracked("saved")
    assert [row[0] for row in rows] == ["new-id", "old-id"]
    assert dedup.list_tracked("applied") == [("applied-id", "applied", now)]


def test_init_creates_snapshot_table_on_existing_db(tmp_path, monkeypatch):
    # Simulate a pre-feature state.db (old schema only): init() must
    # add the job_snapshots table, not assume a fresh database.
    path = tmp_path / "state.db"
    monkeypatch.setattr(dedup, "DB", str(path))
    with sqlite3.connect(str(path), timeout=30) as con:
        con.executescript(
            "CREATE TABLE seen (id TEXT PRIMARY KEY, ts INTEGER);"
            "CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);"
            "CREATE TABLE pending (id TEXT PRIMARY KEY, job_json TEXT NOT NULL, ts INTEGER NOT NULL);"
            "CREATE TABLE tracked (id TEXT NOT NULL, kind TEXT NOT NULL, ts INTEGER NOT NULL,"
            " PRIMARY KEY (id, kind));"
        )
    dedup.init()
    dedup.save_job_snapshot("jid", {"title": "IT Support"})
    assert dedup.get_job_snapshot("jid")["title"] == "IT Support"
