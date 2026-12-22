"""Tests for core/bot_control.py — /pause, /resume, /status, /applied, /saved.

All mocked: no network, no Telegram. /applied and /saved are
reply-based : the user replies
to a job notification message with /applied or /saved; the bot finds
the job by the short ref in the notification ("Ref: abc12345" = first
8 chars of its SHA dedup id), records it in state.db, and acknowledges
with a reply. /status shows applied/saved counts too.
"""
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core import bot_control, dedup

OWNER_CHAT = "12345"
OTHER_CHAT = "99999"


@pytest.fixture()
def env(tmp_path, monkeypatch):
    db = tmp_path / "state.db"
    monkeypatch.setattr(dedup, "DB", str(db))
    dedup.init()
    monkeypatch.setenv("BOT_TOKEN", "test-token-123")
    monkeypatch.setenv("CHAT_ID", OWNER_CHAT)
    replies = []

    def fake_send_message(text, dry_run=False, reply_to_message_id=None):
        replies.append((text, reply_to_message_id))
        return {"ok": True}

    monkeypatch.setattr(bot_control, "send_message", fake_send_message)
    return {"db": db, "replies": replies}


def _update(update_id, text, chat_id=OWNER_CHAT, message_id=10, reply_to_text=None):
    message = {
        "message_id": message_id,
        "chat": {"id": int(chat_id)},
        "text": text,
    }
    if reply_to_text is not None:
        message["reply_to_message"] = {"message_id": message_id - 1, "text": reply_to_text}
    return {"update_id": update_id, "message": message}


def _poll(monkeypatch, updates):
    monkeypatch.setattr(bot_control, "_fetch_updates", lambda token, offset: updates)
    return bot_control.poll_commands()


def _seed_seen_job(ref_source="linkedin:123"):
    """Record a seen job; returns its 8-char ref."""
    full_id = dedup.job_id(ref_source)
    dedup.add(full_id)
    return full_id[:8]


def _notification_text(ref):
    return (
        "🆕 IT Support Engineer\n🏢 Acme Ltd\n📌 Source: linkedin\n"
        f"🔖 Ref: {ref}\n🔗 https://www.linkedin.com/jobs/view/123"
    )


def test_reply_applied_records_job_and_acks(monkeypatch, env):
    ref = _seed_seen_job()
    result = _poll(monkeypatch, [_update(1, "/applied", reply_to_text=_notification_text(ref))])
    assert result["handled"] == 1
    full_id = dedup.job_id("linkedin:123")
    assert dedup.is_tracked(full_id, "applied") is True
    assert dedup.count_tracked("applied") == 1
    assert dedup.count_tracked("saved") == 0
    assert len(env["replies"]) == 1
    text, reply_to = env["replies"][0]
    assert "applied" in text.lower()
    assert ref in text
    assert reply_to == 10  # ack is a reply to the user's /applied message


def test_reply_saved_records_job_and_acks(monkeypatch, env):
    ref = _seed_seen_job()
    result = _poll(monkeypatch, [_update(1, "/saved", reply_to_text=_notification_text(ref))])
    assert result["handled"] == 1
    assert dedup.is_tracked(dedup.job_id("linkedin:123"), "saved") is True
    assert dedup.count_tracked("saved") == 1
    text, _ = env["replies"][0]
    assert "saved" in text.lower()


def test_reply_unknown_ref_warns_and_records_nothing(monkeypatch, env):
    _seed_seen_job()
    result = _poll(monkeypatch, [_update(1, "/applied", reply_to_text=_notification_text("ffffffff"))])
    assert result["handled"] == 1  # the command was answered, not ignored
    assert dedup.count_tracked("applied") == 0
    text, _ = env["replies"][0]
    assert "couldn't find" in text.lower() or "not find" in text.lower()


def test_applied_without_reply_gets_hint(monkeypatch, env):
    result = _poll(monkeypatch, [_update(1, "/applied")])
    assert result["handled"] == 1
    assert dedup.count_tracked("applied") == 0
    text, _ = env["replies"][0]
    assert "reply" in text.lower()


def test_tracking_is_idempotent(monkeypatch, env):
    ref = _seed_seen_job()
    _poll(monkeypatch, [_update(1, "/applied", reply_to_text=_notification_text(ref))])
    _poll(monkeypatch, [_update(2, "/applied", reply_to_text=_notification_text(ref))])
    assert dedup.count_tracked("applied") == 1


def test_status_shows_applied_and_saved_counts(monkeypatch, env):
    ref = _seed_seen_job()
    _poll(monkeypatch, [_update(1, "/applied", reply_to_text=_notification_text(ref))])
    _poll(monkeypatch, [_update(2, "/saved", reply_to_text=_notification_text(ref))])
    status = bot_control._status_text()
    assert "Applied: 1" in status
    assert "Saved: 1" in status


def test_commands_from_other_chats_are_ignored(monkeypatch, env):
    ref = _seed_seen_job()
    result = _poll(
        monkeypatch,
        [_update(1, "/applied", chat_id=OTHER_CHAT, reply_to_text=_notification_text(ref))],
    )
    assert result["handled"] == 0
    assert dedup.count_tracked("applied") == 0
    assert env["replies"] == []


def test_extract_ref_finds_eight_hex_chars():
    assert bot_control._extract_ref("hello\n🔖 Ref: a1b2c3d4\nmore") == "a1b2c3d4"
    assert bot_control._extract_ref("no ref here") is None
    assert bot_control._extract_ref("Ref: xyz") is None  # not hex
    assert bot_control._extract_ref("Ref: a1b2c3") is None  # 6 chars: too short now


def test_pause_resume_still_work(monkeypatch, env):
    assert bot_control.is_paused() is False
    _poll(monkeypatch, [_update(1, "/pause")])
    assert bot_control.is_paused() is True
    _poll(monkeypatch, [_update(2, "/resume")])
    assert bot_control.is_paused() is False


def test_update_offset_advances_past_every_update(monkeypatch, env):
    # Review fix (security L8/L12, 2026-12-08): the offset must advance
    # past handled, ignored-chat, and unrecognised updates alike, or
    # a bad update wedges the poll loop forever. Previously untested.
    assert dedup.get_meta("tg_update_offset") is None
    _poll(monkeypatch, [
        _update(1, "/pause"),
        _update(2, "/nonsense-command"),
        _update(3, "/pause", chat_id=OTHER_CHAT),
    ])
    assert dedup.get_meta("tg_update_offset") == "4"
    # A second poll starts from the stored offset, not 0.
    seen_offsets = []
    monkeypatch.setattr(
        bot_control, "_fetch_updates",
        lambda token, offset: seen_offsets.append(offset) or [],
    )
    bot_control.poll_commands()
    assert seen_offsets == [4]


def test_poll_error_field_never_carries_the_token_url(monkeypatch, env):
    # Review fix L7 (2026-12-08): getUpdates GETs a token-bearing URL
    # and requests exception strings can embed it, so poll_commands
    # must return only the exception TYPE name in "error".
    def boom(token, offset):
        raise RuntimeError("boom https://api.telegram.org/botSECRET/getUpdates")

    monkeypatch.setattr(bot_control, "_fetch_updates", boom)
    result = bot_control.poll_commands()
    assert result["handled"] == 0
    assert result["error"] == "RuntimeError"
    assert "SECRET" not in result["error"]
    assert "api.telegram.org" not in result["error"]


# ------------------------------------------------- /preset ----

def test_preset_keywords_all_is_full_profile_set(env):
    from core.matcher import keywords_from_profiles

    assert bot_control.preset_keywords("all") == keywords_from_profiles()
    assert len(bot_control.preset_keywords("all")) == 25


def test_preset_keywords_subsets_cover_all_phrases(env):
    from core.matcher import keywords_from_profiles

    help_desk = set(bot_control.preset_keywords("help-desk"))
    sysadmin = set(bot_control.preset_keywords("sysadmin"))
    assert help_desk | sysadmin == set(keywords_from_profiles())
    assert help_desk & sysadmin == set()  # disjoint by design
    assert "it support" in help_desk
    assert "system administrator" in sysadmin


def test_preset_keywords_unknown_name_raises(env):
    with pytest.raises(ValueError):
        bot_control.preset_keywords("bogus-preset")


def test_preset_definition_validated_against_required(env, monkeypatch):
    from core import matcher

    bad = {
        "IT_SUPPORT": {
            "required": ["it support"],
            "presets": {"help-desk": ["not a real phrase"]},
        }
    }
    monkeypatch.setattr(matcher, "_PROFILES_CACHE", bad)
    with pytest.raises(ValueError):
        bot_control.load_presets()


def test_preset_command_lists_and_activates(monkeypatch, env):
    result = _poll(monkeypatch, [_update(1, "/preset")])
    assert result["handled"] == 1
    text, _ = env["replies"][0]
    assert "help-desk" in text and "sysadmin" in text and "all" in text
    _poll(monkeypatch, [_update(2, "/preset help-desk")])
    assert bot_control.get_active_preset() == "help-desk"
    assert "help-desk" in env["replies"][1][0].lower()
    _poll(monkeypatch, [_update(3, "/preset all")])
    assert bot_control.get_active_preset() == "all"


def test_preset_unknown_name_replies_with_valid_list(monkeypatch, env):
    _poll(monkeypatch, [_update(1, "/preset help-desk")])
    _poll(monkeypatch, [_update(2, "/preset bogus")])
    text, _ = env["replies"][1]
    assert "bogus" in text.lower()
    assert "help-desk" in text and "sysadmin" in text
    assert bot_control.get_active_preset() == "help-desk"  # unchanged


def test_status_shows_preset_and_exclusions(monkeypatch, env):
    _poll(monkeypatch, [_update(1, "/preset sysadmin")])
    _poll(monkeypatch, [_update(2, "/exclude manager")])
    status = bot_control._status_text()
    assert "Preset: sysadmin" in status
    assert "Exclusions: 1" in status


# ------------------------------------------------ /exclude ----

def test_exclude_add_list_clear(monkeypatch, env):
    _poll(monkeypatch, [_update(1, "/exclude")])
    assert "no exclusions" in env["replies"][0][0].lower()
    _poll(monkeypatch, [_update(2, "/exclude manager")])
    assert dedup.get_exclusions() == ["manager"]
    assert "manager" in env["replies"][1][0].lower()
    _poll(monkeypatch, [_update(3, "/exclude")])
    assert "manager" in env["replies"][2][0]
    _poll(monkeypatch, [_update(4, "/exclude manager")])  # duplicate
    assert dedup.get_exclusions() == ["manager"]
    assert "already" in env["replies"][3][0].lower()
    _poll(monkeypatch, [_update(5, "/exclude clear")])
    assert dedup.get_exclusions() == []
    _poll(monkeypatch, [_update(6, "/exclude senior")])
    assert dedup.get_exclusions() == ["senior"]
    _poll(monkeypatch, [_update(7, "/exclude --clear")])
    assert dedup.get_exclusions() == []


def test_exclude_too_long_pattern_gets_helpful_reply(monkeypatch, env):
    _poll(monkeypatch, [_update(1, "/exclude " + "x" * 101)])
    assert dedup.get_exclusions() == []
    assert "too long" in env["replies"][0][0].lower()


def test_is_excluded_word_boundary_title_only():
    assert bot_control.is_excluded("IT Support Manager", ["manager"]) is True
    assert bot_control.is_excluded("IT Support Engineer", ["manager"]) is False
    assert bot_control.is_excluded("IT Support Management", ["manager"]) is False
    assert bot_control.is_excluded("IT Support (Call Center)", ["call center"]) is True
    assert bot_control.is_excluded("IT Support Manager", ["MANAGER"]) is True
    assert bot_control.is_excluded("Manager IT Support", ["manager"]) is True
    assert bot_control.is_excluded("IT Support Engineer", []) is False


# ------------------------------------------------ age badge ----

def test_age_badge_branches():
    from datetime import datetime, timezone

    now = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)
    assert bot_control.age_badge("2026-12-08", now=now) == "posted today"
    assert bot_control.age_badge("2026-12-05", now=now) == "posted 2d ago"
    assert bot_control.age_badge("2026-11-30", now=now) == "posted 2026-11-30 (7d ago)"
    assert bot_control.age_badge(None, now=now) == "posted date unknown"
    assert bot_control.age_badge("not a date", now=now) == "posted date unknown"


def test_age_badge_date_only_ages_from_end_of_day():
    # Date-only "yesterday" at a 01:00 run is hours old, not a day old
    # (same end-of-day rule as the cold-start cap in main.py).
    from datetime import datetime, timezone

    now = datetime(2026, 12, 8, 1, 0, tzinfo=timezone.utc)
    assert bot_control.age_badge("2026-12-07", now=now) == "posted today"
    assert bot_control.posted_age_days("2026-12-07", now=now) == 0


# ---------------------------------------------- /saved list ----

# A save dated 2 days ago stays inside the 90-day /saved window on any
# run date. The old fixed 2026-12-07 default would have aged out of the
# list in Mar 2027 — the same time-bomb class as the cold-start fixtures
# in test_main.py (Actions #3991/#3992). Computed at import, i.e. at
# the start of the test run.
RECENT_SAVE_DATE = (datetime.now(timezone.utc) - timedelta(days=2)).date().isoformat()


def _saved_job(title="IT Support Engineer", posted_date=RECENT_SAVE_DATE,
               link="https://wuzzuf.net/jobs/p/123-it-support"):
    return {
        "title": title,
        "company": "Acme Ltd",
        "link": link,
        "posted_date": posted_date,
        "source": "Wuzzuf",
    }


def _seed_saved(job_id_value, job):
    dedup.save_job_snapshot(job_id_value, job)
    dedup.track_job(job_id_value, "saved")


def test_saved_no_reply_lists_saved_jobs(monkeypatch, env):
    jid = dedup.job_id("wuzzuf:123")
    _seed_saved(jid, _saved_job())
    result = _poll(monkeypatch, [_update(1, "/saved")])
    assert result["handled"] == 1
    text, _ = env["replies"][0]
    assert "IT Support Engineer" in text
    assert "Acme" in text
    assert "posted" in text.lower()
    assert "https://wuzzuf.net/jobs/p/123-it-support" in text


def test_saved_list_empty(monkeypatch, env):
    _poll(monkeypatch, [_update(1, "/saved")])
    assert "no saved jobs" in env["replies"][0][0].lower()


def test_saved_list_legacy_row_without_snapshot(monkeypatch, env):
    jid = dedup.job_id("wuzzuf:old")
    dedup.track_job(jid, "saved")  # no snapshot: pre-feature row
    _poll(monkeypatch, [_update(1, "/saved")])
    text, _ = env["replies"][0]
    assert "details unavailable" in text.lower()
    assert dedup.count_tracked("saved") == 1


def test_saved_list_hides_expired_with_visible_count(monkeypatch, env):
    from datetime import datetime, timedelta, timezone

    now = datetime.now(timezone.utc)
    old_date = (now - timedelta(days=100)).date().isoformat()
    new_date = (now - timedelta(days=2)).date().isoformat()
    jid_old = dedup.job_id("wuzzuf:old")
    _seed_saved(jid_old, _saved_job("IT Support Specialist", old_date,
                                     "https://wuzzuf.net/jobs/p/100-old"))
    jid_new = dedup.job_id("wuzzuf:new")
    _seed_saved(jid_new, _saved_job("IT Support Engineer", new_date,
                                     "https://wuzzuf.net/jobs/p/200-new"))
    jid_unknown = dedup.job_id("wuzzuf:unk")
    _seed_saved(jid_unknown, _saved_job("IT Support", None,
                                        "https://wuzzuf.net/jobs/p/300-unk"))
    _poll(monkeypatch, [_update(1, "/saved")])
    text, _ = env["replies"][0]
    assert "https://wuzzuf.net/jobs/p/200-new" in text
    assert "https://wuzzuf.net/jobs/p/300-unk" in text  # unknown date: never hidden
    assert "https://wuzzuf.net/jobs/p/100-old" not in text
    assert "1 older save" in text
    assert "hidden" in text.lower()
    assert "90 days" in text


def test_saved_all_lists_expired_too(monkeypatch, env):
    from datetime import datetime, timedelta, timezone

    now = datetime.now(timezone.utc)
    old_date = (now - timedelta(days=100)).date().isoformat()
    jid_old = dedup.job_id("wuzzuf:old")
    _seed_saved(jid_old, _saved_job("IT Support Specialist", old_date,
                                     "https://wuzzuf.net/jobs/p/100-old"))
    _poll(monkeypatch, [_update(1, "/saved all")])
    text, _ = env["replies"][0]
    assert "https://wuzzuf.net/jobs/p/100-old" in text
    assert "expired" in text.lower()


def test_saved_list_strips_bare_urls_from_untrusted_title(monkeypatch, env):
    # Review fixes L14/N2: a crafted job title must not render as a
    # clickable link in a message from the trusted bot. Notifications
    # strip bare URLs; the saved list must do the same (the snapshot
    # keeps the raw title — only the display is stripped).
    jid = dedup.job_id("wuzzuf:phish")
    _seed_saved(jid, _saved_job("IT Support Engineer see www.phish.example"))
    _poll(monkeypatch, [_update(1, "/saved")])
    text, _ = env["replies"][0]
    assert "www.phish.example" not in text
    assert "IT Support Engineer" in text


# --------------------------------- Regression tests ----

def test_status_warns_on_unknown_stored_preset(monkeypatch, env):
    # Review fix H1: /status must surface a stale stored preset
    # before the next run falls back to "all".
    dedup.set_meta("active_preset", "renamed-preset")
    status = bot_control._status_text()
    assert "renamed-preset" in status
    assert "unknown" in status.lower()


def test_preset_recovery_after_stale_name(monkeypatch, env):
    # Review fix M3: after a preset is renamed in profiles.json,
    # the owner can repair the stale state.db value with /preset all.
    dedup.set_meta("active_preset", "renamed-preset")
    _poll(monkeypatch, [_update(1, "/preset all")])
    assert bot_control.get_active_preset() == "all"
    assert "active" in env["replies"][0][0].lower()


def test_poll_isolation_one_bad_command_does_not_abort_batch(monkeypatch, env):
    # Review fix M2: a raising command (here a broken preset
    # definition making load_presets raise) must not abandon the
    # rest of the batch — the next command still gets a reply.
    monkeypatch.setattr(bot_control, "load_presets",
                        lambda: (_ for _ in ()).throw(ValueError("bad preset")))
    result = _poll(monkeypatch, [_update(1, "/preset"), _update(2, "/status")])
    assert len(env["replies"]) == 2
    assert "failed" in env["replies"][0][0].lower()
    assert "Job scanner status" in env["replies"][1][0]
    assert result["handled"] == 1  # only the good command counts


def test_saved_list_expiry_boundary_90_vs_91(monkeypatch, env):
    # Review fix M3: exactly 90 days old is SHOWN (hide at >90),
    # 91 days old is HIDDEN with a visible count.
    from datetime import datetime, timezone

    now = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)
    jid_90 = dedup.job_id("wuzzuf:90")
    _seed_saved(jid_90, _saved_job("IT Support Engineer", "2026-09-09 12:00:00",
                                    "https://wuzzuf.net/jobs/p/90-day"))
    jid_91 = dedup.job_id("wuzzuf:91")
    _seed_saved(jid_91, _saved_job("IT Support Specialist", "2026-09-08 12:00:00",
                                    "https://wuzzuf.net/jobs/p/91-day"))
    text = bot_control.saved_list_text(now=now)
    assert "https://wuzzuf.net/jobs/p/90-day" in text
    assert "https://wuzzuf.net/jobs/p/91-day" not in text
    assert "1 older save hidden" in text


def test_saved_list_all_hidden(monkeypatch, env):
    # Review fix M3: when every save is expired, the list is just
    # the header plus the hidden-count line — no entries, no crash.
    from datetime import datetime, timedelta, timezone

    now = datetime.now(timezone.utc)
    old_date = (now - timedelta(days=100)).date().isoformat()
    jid_old = dedup.job_id("wuzzuf:old")
    _seed_saved(jid_old, _saved_job("IT Support Specialist", old_date,
                                     "https://wuzzuf.net/jobs/p/100-old"))
    text = bot_control.saved_list_text(now=now)
    assert "https://wuzzuf.net/jobs/p/100-old" not in text
    assert "1 older save hidden" in text
    assert "•" not in text


def test_exclude_clear_reports_count(monkeypatch, env):
    # Review fix L4: wiping exclusions must say how many were
    # removed, so a "/exclude clear" that collides with a real
    # pattern is at least a visible surprise, not a silent one.
    _poll(monkeypatch, [_update(1, "/exclude manager")])
    _poll(monkeypatch, [_update(2, "/exclude senior")])
    _poll(monkeypatch, [_update(3, "/exclude clear")])
    assert "2 removed" in env["replies"][2][0]
    assert dedup.get_exclusions() == []
    _poll(monkeypatch, [_update(4, "/exclude clear")])
    assert env["replies"][3][0] == "✅ Exclusions cleared."


def test_saved_all_with_extra_words(monkeypatch, env):
    # Review fix N2: "/saved all extra" is treated as /saved all
    # (first token "all"), not silently as plain /saved.
    from datetime import datetime, timedelta, timezone

    now = datetime.now(timezone.utc)
    old_date = (now - timedelta(days=100)).date().isoformat()
    jid_old = dedup.job_id("wuzzuf:old")
    _seed_saved(jid_old, _saved_job("IT Support Specialist", old_date,
                                     "https://wuzzuf.net/jobs/p/100-old"))
    _poll(monkeypatch, [_update(1, "/saved all extra")])
    text, _ = env["replies"][0]
    assert "https://wuzzuf.net/jobs/p/100-old" in text
    assert "expired" in text.lower()


def test_exclude_arabic_only_pattern_rejected(monkeypatch, env):
    # Review fix L7: a pattern that normalises to empty (e.g. an
    # Arabic-only word) can never match a title — refuse it loudly
    # instead of storing a pattern the owner believes is active.
    _poll(monkeypatch, [_update(1, "/exclude مدير")])
    assert dedup.get_exclusions() == []
    assert "letters or digits" in env["replies"][0][0].lower()


def test_exclude_list_full_at_50(monkeypatch, env):
    # Review fix L4: the exclusion list is capped so one run never
    # checks an unbounded pattern list.
    for i in range(bot_control.MAX_EXCLUSIONS):
        assert bot_control.add_exclusion(f"pattern{i}") is None
    assert bot_control.add_exclusion("pattern50") == "full"
    assert len(dedup.get_exclusions()) == bot_control.MAX_EXCLUSIONS


def test_saved_list_strips_control_chars_from_title(monkeypatch, env):
    # Review fix L1: a crafted title with a newline + fake "Ref:"
    # must not render as a forged extra line in the /saved list.
    jid = dedup.job_id("wuzzuf:crafted")
    _seed_saved(jid, _saved_job("IT Support Engineer\n🔖 Ref: deadbeef"))
    _poll(monkeypatch, [_update(1, "/saved")])
    text, _ = env["replies"][0]
    lines = text.split("\n")
    assert not any(line == "🔖 Ref: deadbeef" for line in lines)
    assert "IT Support Engineer" in text


def test_poll_isolation_malformed_update_does_not_abort_batch(monkeypatch, env):
    # Review fix R2-L2: a malformed update (non-dict message) must
    # not abort the batch — the next update is still handled, and
    # the offset advances past both.
    result = _poll(monkeypatch, [
        {"update_id": 1, "message": "not a dict"},
        _update(2, "/status"),
    ])
    assert result["handled"] == 1
    assert len(env["replies"]) == 1
    assert "Job scanner status" in env["replies"][0][0]
    assert dedup.get_meta("tg_update_offset") == "3"


def test_status_warns_on_corrupt_exclusions(monkeypatch, env):
    # Review fix L5: corrupt exclusions meta fails open to [] — the
    # owner must see that in /status, not just in the run log.
    dedup.set_meta("exclusions", "{bad json")
    status = bot_control._status_text()
    assert "Exclusions: 0" in status
    assert "corrupt" in status.lower()
    dedup.set_meta("exclusions", '"not a list"')
    assert "corrupt" in bot_control._status_text().lower()


def test_preset_unknown_name_reply_strips_bare_urls(monkeypatch, env):
    # Review fix L8: /preset echoes the unknown name back — a bare
    # domain in it must not render as a clickable link.
    _poll(monkeypatch, [_update(1, "/preset evil.com")])
    text, _ = env["replies"][0]
    assert "evil.com" not in text
    assert "Unknown preset" in text


def test_exclude_echo_strips_bare_urls(monkeypatch, env):
    # Review fix L2 (test pin — the first security review noted no
    # test covered the echo sanitisation): a pattern containing a
    # bare domain must not echo it back as a clickable link, in the
    # confirmation reply or the list.
    _poll(monkeypatch, [_update(1, "/exclude manager evil.com")])
    assert "evil.com" not in env["replies"][0][0]
    assert dedup.get_exclusions() == ["manager evil.com"]
    _poll(monkeypatch, [_update(2, "/exclude")])
    assert "evil.com" not in env["replies"][1][0]
    assert "manager" in env["replies"][1][0]
