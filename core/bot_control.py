"""Minimal Telegram bot control, cron-compatible only.

There is NO always-on server process: the hourly GitHub Actions run
polls Telegram getUpdates, handles commands, and exits. The update
offset, the pause flag, and all counts live in state.db (core.dedup
meta table), so nothing needs memory between runs.

Commands (only from the configured CHAT_ID — anyone else messaging the
bot is ignored, so a stranger cannot pause the owner's alerts):
  /pause  — keep scanning, hold notifications as pending rows
  /resume — resume instant alerts (pending jobs flush on the next run)
  /status — reply with seen / pending / paused / applied / saved counts
  /applied — reply to a job notification to record that job as applied
  /saved   — reply to a job notification to record that job as saved;
             with no reply, lists saved jobs with their posting age
  /saved all — lists saved jobs including expired ones (>90 days)
  /preset — list keyword presets; /preset <name> activates one
  /exclude — list title exclusions; /exclude <pattern> adds one;
             /exclude clear (or --clear) removes them all

/applied and /saved are reply-based: the notification carries a short
job ref ("Ref: abc12345" = first 8 chars of the job's SHA dedup id).
The bot finds the full id in state.db by that prefix, records the job
in the tracked table, and acknowledges with a reply. A ref that
matches no seen job gets a "couldn't find that job" reply instead of
silent failure; /applied without a reply gets a hint; /saved without
a reply lists the saved jobs.

Presets: profiles.json stays the single source of
truth for keywords — presets are defined INSIDE profiles.json, under
each profile's "presets" key, as subsets of that profile's required
phrases, and validated at load (an unknown phrase fails loudly with
ValueError). "all" is not listed in profiles.json: it is implicit in
code and means "every required phrase", so it can never drift from
the profile. The active preset is persisted in state.db meta
("active_preset"); main.py get_keywords() honours it.

Exclusions: user patterns stored as a JSON list in
state.db meta ("exclusions"). They apply at match time as
word-boundary matches on the job TITLE only — the same rule as the
matcher reject list, never the company name. An excluded job is
never marked seen, so clearing the exclusion lets it notify on a
later run; a held (paused) job that becomes excluded stays pending
instead of flushing.

Saved jobs: the tracked table holds only id+kind+ts,
so main.py also writes a job snapshot (title/company/link/posted_date/
source) into the job_snapshots table when a job is actually SENT.
The saved list joins tracked rows to snapshots; legacy tracked rows
with no snapshot show "details unavailable", never crash. Saves are
HIDDEN, not deleted, once the job was posted more than 90 days ago
(the dedup TTL — same threshold, so a save cannot outlive the dedup
window it was found in); the list always says how many are hidden,
and /saved all shows them marked "(expired)". Jobs with an unknown
posted date are never hidden: an un-ageable job is shown, not dropped
(same principle as the cold-start cap).

No inline buttons (Save / Applied / Not interested). Why: buttons need
callback_query handling plus per-message state (which job, which
action, what happens on tap) — a small state machine and a second UX
surface. In a cron model that state would also live in state.db and be
polled the same way, so buttons are possible later, but they are a
Phase 3 feature, not a minimal control surface. Commands cover
pause/resume/status now, and reply-commands cover applied/saved.

If getUpdates fails, log and continue — bot control must never fail
the scan run.
"""
import json
import os
import re
from datetime import datetime, timedelta, timezone
from functools import lru_cache

import requests

from core import dedup
from core.matcher import _load_profiles, keywords_from_profiles, normalize
from core.notifier import TelegramError, _strip_bare_urls, sanitize_log, send_message

GET_UPDATES_TIMEOUT = 10
MAX_EXCLUSION_LEN = 100
MAX_EXCLUSIONS = 50  # owner-only list; a cap keeps one run from
# recompiling/checking an unbounded pattern list.
SAVED_EXPIRY_DAYS = 90  # == config.json dedup_ttl_days default: a save
# cannot outlive the dedup window it was found in. Hiding (not
# deleting) is a display rule; change the constant, not the data.
ACTIVE_PRESET = "active_preset"
PRESET_ALL = "all"

_REF_RE = re.compile(r"Ref:\s*([0-9a-f]{8})\b", re.IGNORECASE)


def _extract_ref(text):
    """Short job ref ("Ref: abc12345") from a notification message, or None."""
    if not text:
        return None
    m = _REF_RE.search(text)
    return m.group(1).lower() if m else None


def is_paused():
    return dedup.get_meta("paused", "0") == "1"


def _credentials():
    token = os.getenv("BOT_TOKEN")
    chat_id = os.getenv("CHAT_ID")
    if not token or not chat_id:
        return None, None
    return token, chat_id


def _fetch_updates(token, offset):
    resp = requests.get(
        f"https://api.telegram.org/bot{token}/getUpdates",
        params={"offset": offset, "timeout": 0},
        timeout=GET_UPDATES_TIMEOUT,
    )
    resp.raise_for_status()
    body = resp.json()
    if not isinstance(body, dict) or body.get("ok") is not True:
        raise TelegramError("Telegram getUpdates did not confirm (ok != true)")
    return body.get("result", [])


def _exclusions_meta_corrupt():
    """True when the stored exclusions meta is present but corrupt
    (bad JSON or not a list). get_exclusions() fails open to [] in
    that case, so /status must say so — otherwise the owner believes
    exclusions are active when they are silently ignored."""
    raw = dedup.get_meta("exclusions")
    if raw is None:
        return False
    try:
        return not isinstance(json.loads(raw), list)
    except (ValueError, TypeError):
        return True


def _status_text():
    preset = get_active_preset()
    # A stale stored preset (renamed in profiles.json) must be
    # visible here before the next run falls back to "all" — and a
    # broken preset definition must show too.
    # The stored name is echoed through _safe_echo:
    # it is owner-controlled, but a hand-edited state.db could hold
    # a bare domain that would render as a clickable link.
    preset_note = ""
    try:
        if preset != PRESET_ALL and preset not in load_presets():
            preset_note = (
                f"\n⚠️ Stored preset '{_safe_echo(preset)}' is unknown — runs fall "
                "back to all keywords until you send /preset all."
            )
    except ValueError:
        preset_note = "\n⚠️ Preset config is broken — check profiles.json."
    exclusions_note = ""
    if _exclusions_meta_corrupt():
        exclusions_note = (
            "\n⚠️ Exclusions data is corrupt — exclusions are ignored this run."
        )
    return (
        "📊 Job scanner status\n"
        f"Paused: {'yes' if is_paused() else 'no'}\n"
        f"Preset: {_safe_echo(preset)}{preset_note}\n"
        f"Exclusions: {len(dedup.get_exclusions())}{exclusions_note}\n"
        f"Jobs seen: {dedup.count_seen()}\n"
        f"Pending notifications: {dedup.count_pending()}\n"
        f"Applied: {dedup.count_tracked('applied')}\n"
        f"Saved: {dedup.count_tracked('saved')}"
    )


# ------------------------------------------------------------ posted dates ----
# Moved here from main.py so the saved list can reuse
# the exact same parsing/ageing rules; main._parse_posted_date is now
# a thin wrapper over this function and all existing callers/tests
# keep working. Date-only values age from END OF DAY (23:59:59 UTC),
# not midnight — otherwise every job dated "yesterday" looked >24h
# old at a 01:00 run even when it was 2h old.

def parse_posted_date(value):
    """Parse a fetcher posted_date into an aware UTC datetime, or None if unknown.

    Accepts ISO dates/datetimes and a few relative forms ("3 hours ago").
    Unparseable values return None — the caller treats that as "unknown".
    Relative digit counts are bounded and guarded: an absurd or
    un-parseable count returns None instead of raising.
    """
    if not value or not isinstance(value, str):
        return None
    s = value.strip()
    now = datetime.now(timezone.utc)
    m = re.match(r"(\d+)\s*hour", s, re.IGNORECASE)
    if m:
        try:
            n = int(m.group(1))
        except ValueError:
            return None
        if n > 24 * 365:
            return None
        return now - timedelta(hours=n)
    m = re.match(r"(\d+)\s*day", s, re.IGNORECASE)
    if m:
        try:
            n = int(m.group(1))
        except ValueError:
            return None
        if n > 3650:
            return None
        return now - timedelta(days=n)
    date_only = bool(re.fullmatch(r"\d{4}-\d{2}-\d{2}", s))
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        dt = None
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%d %b %Y"):
            try:
                dt = datetime.strptime(s, fmt)
                if fmt == "%d %b %Y":
                    date_only = True
                break
            except ValueError:
                continue
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    if date_only:
        dt = dt.replace(hour=23, minute=59, second=59)
    return dt.astimezone(timezone.utc)


def posted_age_days(value, now=None):
    """Whole elapsed days since a posted_date, or None if un-ageable.

    Elapsed time from the parsed datetime (date-only values already
    aged from end of day by parse_posted_date) — the same elapsed
    rule the cold-start cap uses, not a calendar-day difference.
    Future dates clamp to 0, never negative.
    """
    dt = parse_posted_date(value)
    if dt is None:
        return None
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    seconds = (now - dt).total_seconds()
    if seconds < 0:
        return 0
    return int(seconds // 86400)


def age_badge(value, now=None):
    """Age badge for a saved job, e.g. "posted today" / "posted 2d ago"
    / "posted 2026-11-30 (7d ago)" / "posted date unknown"."""
    days = posted_age_days(value, now=now)
    if days is None:
        return "posted date unknown"
    if days == 0:
        return "posted today"
    if days < 7:
        return f"posted {days}d ago"
    dt = parse_posted_date(value)
    return f"posted {dt.date().isoformat()} ({days}d ago)"


# ---------------------------------------------------------------- presets ----

def load_presets():
    """Preset name -> keyword list, from profiles.json.

    Presets live inside each profile's "presets" key as subsets of
    that profile's required phrases. Every phrase is validated
    against the required list (normalised compare): an unknown phrase
    raises ValueError — fail loudly, never silently serve a preset
    that drops a keyword the owner thinks is in it. "all" is
    reserved (it is the implicit full set, not a listed preset).
    """
    presets = {}
    for profile in _load_profiles().values():
        required = {normalize(p) for p in profile.get("required", [])}
        for name, phrases in (profile.get("presets") or {}).items():
            if name == PRESET_ALL:
                raise ValueError(
                    'preset name "all" is reserved for the full required set; '
                    "do not list it in profiles.json"
                )
            if not isinstance(phrases, list) or not all(
                isinstance(p, str) for p in phrases
            ):
                raise ValueError(f"preset {name!r} must be a list of phrases")
            for phrase in phrases:
                if normalize(phrase) not in required:
                    raise ValueError(
                        f"preset {name!r} lists {phrase!r}, which is not a "
                        "required phrase in profiles.json"
                    )
            if name in presets:
                raise ValueError(
                    f"duplicate preset name {name!r} across profiles"
                )
            presets[name] = list(phrases)
    return presets


def list_presets():
    """Available preset names, "all" first, then the defined ones."""
    return [PRESET_ALL] + sorted(load_presets())


def get_active_preset():
    return dedup.get_meta(ACTIVE_PRESET, PRESET_ALL) or PRESET_ALL


def set_active_preset(name):
    """Persist the active preset. Returns False for an unknown name."""
    name = (name or "").strip().lower()
    if name not in list_presets():
        return False
    dedup.set_meta(ACTIVE_PRESET, name)
    return True


def preset_keywords(name=None):
    """Sorted fetch keywords for a preset ("all" = every required phrase).

    name=None means the currently active preset. Unknown names raise
    ValueError — main.py turns that into a loud startup failure, never
    a silent fallback to a stale list.
    """
    if name is None:
        name = get_active_preset()
    name = name.strip().lower()
    if name == PRESET_ALL:
        return list(keywords_from_profiles())
    presets = load_presets()
    if name not in presets:
        raise ValueError(
            f"unknown preset {name!r}; available presets: "
            + ", ".join(list_presets())
        )
    return sorted(presets[name])


def _handle_preset(args):
    names = list_presets()
    if not args:
        active = get_active_preset()
        lines = ["Presets — keyword sets from profiles.json (presets only pick a subset):"]
        for name in names:
            marker = " (active)" if name == active else ""
            lines.append(f"• {name}{marker} — {len(preset_keywords(name))} keywords")
        lines.append("Use /preset <name> to switch; /preset all restores the full set.")
        return "\n".join(lines)
    name = args.strip().lower().split()[0]
    if name not in names:
        return (
            f"⚠️ Unknown preset '{_safe_echo(name)}'. "
            f"Available presets: {', '.join(names)}."
        )
    set_active_preset(name)
    return (
        f"✅ Preset '{name}' active ({len(preset_keywords(name))} keywords). "
        "New matches will use this set."
    )


# ------------------------------------------------------------- exclusions ----

@lru_cache(maxsize=256)
def _exclusion_pattern(phrase):
    """Compiled word-boundary pattern for one normalised phrase.

    Cached: is_excluded runs per matched job, and recompiling the
    same few patterns every time is pure waste.
    Patterns are re.escape'd literals, so there is no ReDoS.
    """
    return re.compile(r"\b" + re.escape(phrase) + r"\b")


def is_excluded(title, exclusions=None):
    """True if any exclusion pattern matches the job TITLE (word-boundary).

    Same rule as the matcher reject list: whole words/phrases on the
    normalised title, never the company name. Case-insensitive;
    "manager" does not fire inside "management".
    """
    if not exclusions:
        return False
    title_norm = normalize(title or "")
    for pattern in exclusions:
        phrase = normalize(pattern or "")
        if not phrase:
            continue
        if _exclusion_pattern(phrase).search(title_norm):
            return True
    return False


def add_exclusion(pattern):
    """Add one exclusion pattern. Returns None, or an error key:
    "empty" / "too long" / "already" / "full" / "unmatchable". The
    pattern is stored as typed (stripped); matching normalises it,
    so case does not matter."""
    pattern = (pattern or "").strip()
    if not pattern:
        return "empty"
    if len(pattern) > MAX_EXCLUSION_LEN:
        return "too long"
    if not normalize(pattern):
        # e.g. an Arabic-only word: normalize() keeps only [a-z0-9 ]
        # and the matcher works on Latin words, so such a pattern
        # could never match a title. Refuse it loudly instead of
        # storing a pattern the owner believes is active.
        return "unmatchable"
    current = dedup.get_exclusions()
    if len(current) >= MAX_EXCLUSIONS:
        return "full"
    if normalize(pattern) in [normalize(p) for p in current]:
        return "already"
    dedup.set_exclusions(current + [pattern])
    return None


def _safe_echo(text):
    """User-supplied text echoed back in a bot reply: strip bare
    URLs and control characters so a pattern cannot render as a
    clickable link or forged extra lines from the trusted bot."""
    return sanitize_log(_strip_bare_urls(text or ""))


def _handle_exclude(args):
    if not args:
        current = dedup.get_exclusions()
        if not current:
            return (
                "No exclusions set. Use /exclude <pattern> to add one — "
                "e.g. /exclude manager. Exclusions match whole words in "
                "the job title only; excluded jobs are never sent."
            )
        lines = ["Exclusions (whole-word matches on the job title only):"]
        lines.extend(f"• {_safe_echo(p)}" for p in current)
        lines.append("Use /exclude clear to remove them all.")
        return "\n".join(lines)
    if args.strip().lower() in ("clear", "--clear"):
        removed = len(dedup.get_exclusions())
        dedup.set_exclusions([])
        if removed:
            return f"✅ Exclusions cleared ({removed} removed)."
        return "✅ Exclusions cleared."
    error = add_exclusion(args)
    if error == "too long":
        return (
            "⚠️ Exclusion too long "
            f"(max {MAX_EXCLUSION_LEN} characters). Try a shorter pattern."
        )
    if error == "already":
        return f"ℹ️ '{_safe_echo(args.strip())}' is already excluded."
    if error == "empty":
        return "Usage: /exclude <pattern> — e.g. /exclude manager."
    if error == "full":
        return (
            f"⚠️ Exclusion list is full ({MAX_EXCLUSIONS} max). "
            "Use /exclude clear to start over."
        )
    if error == "unmatchable":
        return (
            "⚠️ That pattern has no letters or digits to match on "
            "(titles match on Latin words only) — e.g. an Arabic-only "
            "word can never match. Try a Latin-word pattern."
        )
    return f"✅ Excluded titles matching '{_safe_echo(args.strip())}'."


# ------------------------------------------------------------ saved list ----

def saved_list_text(include_expired=False, now=None):
    """The /saved list: each saved job with its age badge.

    Expired saves (posted > SAVED_EXPIRY_DAYS ago) are HIDDEN, not
    deleted, unless include_expired — and the hidden count is always
    shown, so hiding is visible, never silent. Jobs with an unknown
    posted date are never hidden (they cannot be aged). Legacy
    tracked rows with no snapshot show "details unavailable".
    """
    rows = dedup.list_tracked("saved")
    if not rows:
        return (
            "No saved jobs yet. Reply to a job notification with "
            "/saved to save one."
        )
    lines = ["💾 Saved jobs"]
    hidden = 0
    for job_id, _kind, _ts in rows:
        snap = dedup.get_job_snapshot(job_id)
        if snap is None:
            lines.append(
                f"• Saved job (ref {job_id[:8]}) — details unavailable"
            )
            continue
        days = posted_age_days(snap.get("posted_date"), now=now)
        expired = days is not None and days > SAVED_EXPIRY_DAYS
        if expired and not include_expired:
            hidden += 1
            continue
        badge = age_badge(snap.get("posted_date"), now=now)
        if expired:
            badge += " (expired)"
        # Titles/companies are untrusted job data: strip bare URLs
        # like the notification path does, AND
        # control characters/newlines — a
        # crafted title must not render as a clickable link or forged
        # extra lines from the trusted bot. The stored snapshot keeps
        # the raw values; only the display is stripped. The link line
        # below is the real, allowlist-checked job link, never stripped.
        title = sanitize_log(_strip_bare_urls(snap.get("title") or "Untitled"))
        company = sanitize_log(_strip_bare_urls(snap.get("company") or "Unknown"))
        lines.append(f"• {title} — {company} — {badge}")
        if snap.get("link"):
            lines.append(f"  🔗 {snap['link']}")
    if hidden:
        noun = "save" if hidden == 1 else "saves"
        lines.append(
            f"{hidden} older {noun} hidden (posted >{SAVED_EXPIRY_DAYS} days ago). "
            "Use /saved all to see "
            + ("it." if hidden == 1 else "them.")
        )
    return "\n".join(lines)


def _handle_track_command(kind, message):
    """Handle /applied or /saved (kind) as a reply to a notification.

    Returns the acknowledgement text. The job is found by the short
    ref in the replied-to notification; unknown refs and missing
    replies get a helpful reply instead of silent failure.
    """
    reply_to = message.get("reply_to_message") or {}
    ref = _extract_ref(reply_to.get("text", ""))
    if ref is None:
        return (
            "Reply to a job notification with /applied or /saved "
            "to record that job."
        )
    job_id = dedup.find_seen_by_prefix(ref)
    if job_id is None:
        return (
            f"⚠️ Couldn't find that job (ref {ref}) — it may be from "
            "before the tracker started. Reply to a recent job "
            "notification with /applied or /saved."
        )
    dedup.track_job(job_id, kind)
    return f"✅ Marked as {kind} (ref {ref})."


def _handle_command(text, message=None):
    """Returns the reply text for a recognised command, else None.

    /saved is two commands in one: as a reply it MARKS the job saved
    (like /applied); with no reply it LISTS the saved jobs, and
    "/saved all" lists them including expired ones.
    """
    stripped = (text or "").strip()
    if not stripped:
        return None
    parts = stripped.split(None, 1)
    command = parts[0].split("@")[0]
    args = parts[1].strip() if len(parts) > 1 else ""
    if command == "/pause":
        dedup.set_meta("paused", "1")
        return "⏸ Paused. Scanning continues; new matches will be held and sent when you resume."
    if command == "/resume":
        dedup.set_meta("paused", "0")
        return "▶️ Resumed. Held notifications will be sent on the next run."
    if command == "/status":
        return _status_text()
    if command == "/preset":
        return _handle_preset(args)
    if command == "/exclude":
        return _handle_exclude(args)
    if command == "/applied":
        return _handle_track_command("applied", message or {})
    if command == "/saved":
        if (message or {}).get("reply_to_message"):
            return _handle_track_command("saved", message or {})
        # "/saved all ..." (extra words tolerated) lists expired
        # saves too; anything else lists the current ones (extra
        # words never silently change the meaning).
        include_expired = bool(args.split()) and args.split()[0].lower() == "all"
        return saved_list_text(include_expired=include_expired)
    return None


def poll_commands(dry_run=False):
    """Poll getUpdates once and handle commands. Never raises.

    Returns {"handled": n} (plus "error" when the poll itself failed).
    In dry_run mode nothing is fetched or replied (never touches Telegram).
    """
    if dry_run:
        return {"handled": 0}
    token, chat_id = _credentials()
    if token is None:
        return {"handled": 0, "error": "Telegram credentials are not configured"}
    try:
        offset = int(dedup.get_meta("tg_update_offset", "0") or 0)
    except ValueError:
        offset = 0
    try:
        updates = _fetch_updates(token, offset)
    except Exception as exc:  # noqa: BLE001 — getUpdates must never fail the run
        print(f"[bot] getUpdates failed, continuing without bot control: {type(exc).__name__}")
        # Only the exception TYPE is returned: the str() of a requests
        # exception can embed the getUpdates URL, which carries the
        # bot token in its path.
        return {"handled": 0, "error": type(exc).__name__}
    handled = 0
    for update in updates:
        try:
            update_id = update.get("update_id")
        except AttributeError:
            # A malformed update (not a dict at all) must not abort
            # the batch either; nothing to advance.
            print("[bot] malformed update (not a dict), skipping")
            continue
        try:
            message = update.get("message") or {}
            chat = message.get("chat") or {}
            # Only the owner's chat may control the bot.
            if str(chat.get("id")) != str(chat_id):
                continue
            try:
                reply = _handle_command(message.get("text", ""), message)
            except Exception as exc:  # noqa: BLE001 — one bad command
                # must not abort the whole poll batch:
                # log it, tell the owner it failed, and move on to
                # the next update.
                print(f"[bot] command failed, continuing: {type(exc).__name__}")
                try:
                    send_message(
                        "⚠️ That command failed (see the run log). "
                        "Try again, or send /status.",
                        reply_to_message_id=message.get("message_id"),
                    )
                except TelegramError:
                    pass
                continue
            if reply is not None:
                try:
                    send_message(reply, reply_to_message_id=message.get("message_id"))
                except TelegramError as exc:
                    print(f"[bot] failed to reply to command: {exc}")
                handled += 1
        except Exception as exc:  # noqa: BLE001 — one malformed update
            # (non-dict message/chat) must not abort the batch
            # the offset still advances below.
            print(f"[bot] update failed, continuing: {type(exc).__name__}")
        finally:
            if update_id is not None:
                # Advance past every update, handled or not, so a bad
                # update cannot wedge the poll loop forever.
                dedup.set_meta("tg_update_offset", str(update_id + 1))
    return {"handled": handled}
