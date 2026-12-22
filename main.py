"""Job scanner entry point: fetch sources, match, dedup, notify via Telegram.

Run:  python main.py [--dry-run]

--dry-run prints what would be sent/held instead of sending, never
touches Telegram (no getUpdates poll, no alerts), and never marks a
job seen — a dry run must not consume jobs. It also never creates
state.db: dedup reads use a read-only connection and init() is
skipped on dry runs, so a dry run on a fresh
checkout cannot consume the cold-start protection of the next
real run. It DOES perform live description fetches (Tanqeeb, at most
10 jobs per run) so extraction can be verified — dry-run is
Telegram-free and state-free, not network-free.

Design notes:
- Sources come from core.sources.SOURCES — a list of (name, fetch_fn)
  tuples — and keywords from core.bot_control.preset_keywords(),
  the active preset over profiles.json (single source of truth).
  Both are real imports; if either import fails the run fails
  loudly (exit 2 path) instead of silently falling back to a stale list.
- dedup.add() runs ONLY after a confirmed send — with ONE deliberate
  exception, the cold-start cap below: a job skipped by the cap was
  evaluated and intentionally suppressed, not lost by a failed send.
  Without recording it, the cap would only delay the re-notification
  burst by one run (the next run is no longer "cold", so the old job
  would notify then). The cap-skip is logged when it happens.
- Holding: jobs are held as pending rows in state.db ONLY while the
  bot is paused (/pause). There is no digest and no quiet hours:
  every match pings
  immediately, 24/7. A held job is NEVER marked seen until it is
  actually sent — held is not lost.
- Heartbeat: a source-fetch failure or a send failure triggers an
  immediate Telegram alert, and the run exits non-zero when ALL
  sources fail. The two known-blocked sources (Wuzzuf search and
  Tanqeeb, HTTP 403 from GitHub Actions egress every run) are the
  exception: their failures are logged but raise no alert — see
  SILENCED_FAILURE_ALERT_SOURCES. There is no scheduled periodic
  status message of any kind. NOTE: if Telegram itself is down, that alert cannot be
  delivered either — in that case the log lines and the run's exit
  code carry the failure (and the job stays un-seen, so it retries
  next run).
- Backfill: the LinkedIn window (f_TPR) is the smallest bucket
  covering the gap since the last successful run (see
  backfill_window()): gap <= ~70 min -> r3600; gap up to ~25h ->
  r86400; larger gap -> r604800 (past week). No prior successful run
  -> r86400, matching the 24h cold-start cap. The gap exists because
  the GitHub cron schedule is correct but GitHub's EXECUTION jitters
  (+10/+15/+30 min, occasionally skipped for 2-3 hours without
  failing). Dedup suppresses repeats, so widening is safe. The f_TPR
  mechanism is verified live (r3600 -> 6 jobs vs r86400 -> 168
  jobs on the same kind of query; r604800 returns jobs too).
  Wuzzuf and other sources have no date-filter
  parameter: backfill there is dedup + posted-date filtering where
  a date is available (the cold-start cap), not a wider query.
  The baseline is PER SOURCE (meta key
  last_successful_run:<source>): a LinkedIn outage
  while Tanqeeb succeeds must not advance LinkedIn's baseline, or
  the next run would use r3600 and never re-fetch the LinkedIn jobs
  posted during the outage. A legacy global key
  (last_successful_run, written by older versions) is read as a
  fallback when no per-source key exists. The baseline is recorded
  only at the END of a successful run: recording it
  before the send loop meant a crash/timeout mid-send still shrank
  the next window and lost the unsent jobs.
- Description enrichment: after matching,
  title-matched jobs are enriched from their job-description page
  for RANKING only — Tanqeeb detail pages only (LinkedIn job-view
  pages return 403, Wuzzuf detail pages are unreachable, Radarak
  onward links are never fetched). Bounded: 5s per job, max 10 jobs, 20s total
  budget, no retries; a slow/failed fetch degrades to title-only
  ranking. The alert still goes out in the SAME run — enrichment
  only reorders the send list, never holds it. See
  core/descriptions.py.
- A source that returns ZERO jobs across all keywords counts as a
  FAILED source: no alert, exit 0, and an advanced
  baseline used to be the result of a LinkedIn 429 storm or a site
  redesign that yields zero cards — indistinguishable from "no jobs
  today". A source is healthy only if it returned at least one job;
  a zero-job source triggers the failure alert (except the two
  known-blocked, silenced sources above) and does not advance
  its backfill baseline.
- Job ref: every notification carries a short ref ("Ref: abc12345" =
  first 8 chars of the job's SHA dedup id) so the user can reply to
  it with /applied or /saved; the bot records that in state.db
  (see core/bot_control.py). 8 chars (32 bits) instead of 6: at
  ~5,000 seen rows the 6-char prefix collision chance was already
  ~50%, and the lookup picked arbitrarily.
- Presets / exclusions: /preset switches the fetch
  keyword set (a subset of profiles.json required phrases, or "all");
  /exclude adds whole-word title exclusions. Excluded jobs are never
  sent and never marked seen. Neither slows or holds alerts: there
  is still no digest and no quiet hours — every non-excluded match
  pings immediately, 24/7.
- Saved jobs: each confirmed send also writes a job
  snapshot (title/company/link/posted_date/source) so /saved can list
  saved jobs with a posting-age badge; saves older than 90 days are
  hidden from the list (count shown), never deleted.
- Cold start: after a cold start only jobs posted in the last 24h
  are notified when posted_date is known. Cold means: state.db did
  not exist at startup, OR the seen table is empty, OR it holds
  legacy MD5-length (32-hex) ids from before the SHA-256 change —
  old rows can never match new ids, so an upgrade with an existing
  state.db is a cold start for cap purposes. When posted_date is unknown the job IS notified: the date
  cannot be aged, and for a job-alert tool a possibly-stale alert is
  better than a silently missed job. (The cap still bounds the burst
  to jobs whose age is known.) Date-only posted dates (e.g.
  "2026-12-07", which is what LinkedIn <time datetime> and the
  other fetchers produce) age from END OF DAY (23:59:59 UTC),
  not midnight — otherwise every job dated "yesterday" looked
  >24h old at a 01:00 run even when it was 2h old.
"""
import argparse
import inspect
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
# matcher.py opens profiles.json relative to the working directory, so
# run from the repo root no matter where the operator invoked us.
os.chdir(BASE_DIR)
sys.path.insert(0, str(BASE_DIR))

from core import bot_control, dedup
from core import wuzzuf_sitemap
from core.bot_control import is_excluded as _is_excluded
from core.bot_control import parse_posted_date as _bot_parse_posted_date
from core.config import load_config
from core.descriptions import enrich_matched
from core.matcher import canonical, match
from core.notifier import (
    TelegramError,
    sanitize_log,
    send as notifier_send,
    send_message as notifier_send_message,
    validate_env,
)
from core.sources import SOURCES

SEND_RATE_LIMIT_DELAY = 1.5  # seconds between sends, Telegram rate-limit awareness

# Wuzzuf sitemap route (see core/wuzzuf_sitemap.py).
# Snapshot path decision (implementer call): a plain JSON file at the
# repo root, NEXT TO state.db — NOT inside state.db. The snapshot is
# a URL set owned by one source, and its failure mode must stay
# isolated from the dedup DB: a corrupt snapshot degrades to
# seed-not-alert, while a corrupt state.db is a cold start; mixing
# them would couple the two. The file is human-inspectable, atomic
# via the prototype helper, gitignored, and — the point that makes
# it persist — it rides the SAME GitHub Actions cache restore/save
# steps as state.db (same cache entry/key, see
# .github/workflows/job-scanner.yml), so a restore miss for the
# snapshot alone just seeds safely instead of bursting alerts.
SITEMAP_SOURCE_NAME = "wuzzuf-sitemap"
SITEMAP_SNAPSHOT_PATH = BASE_DIR / "wuzzuf_sitemap_snapshot.json"

# Sources whose fetch failures do NOT raise a Telegram failure
# alert. Wuzzuf search and Tanqeeb return HTTP 403 from GitHub
# Actions egress on every run — a known, persistent block, so the
# alert would fire every run as pure noise. Their failures are
# still logged exactly as before and they still count as failed
# sources (excluded from sources_ok, baseline not advanced); only
# the Telegram alert is silenced. The sources stay registered and
# keep fetching, so if the block ever lifts they work again with
# no change. Every other source's failure alert is unaffected.
SILENCED_FAILURE_ALERT_SOURCES = frozenset({"wuzzuf", "tanqeeb"})

# Inter-keyword pacing: pages are paced (PAGE_DELAY)
# but keywords were not — ~25 keywords fired back-to-back first
# pages and earned 429s on LinkedIn, and Tanqeeb's keywords fired
# back-to-back with no enforced floor at all. 1.5 s between keywords
# costs ~37 s per source per run and keeps the keyword loop inside
# the rate limit the live dry runs kept hitting. Applies to LinkedIn
# and Tanqeeb only — the two keyword-search hosts; Wuzzuf and Radarak
# are not paced here.
KEYWORD_DELAY_S = 1.5

# Backfill buckets for the LinkedIn f_TPR window (see module docstring).
BACKFILL_GAP_1H_SECONDS = 70 * 60   # hourly cron, on time or slightly late
BACKFILL_GAP_1D_SECONDS = 25 * 3600  # a skipped / delayed run, up to ~a day


def get_keywords(dry_run=False):
    """Fetch keywords for the ACTIVE preset.

    A hand-written fallback list would silently drift from the
    profiles the matcher actually uses. Presets are
    subsets of profiles.json required phrases (see
    core.bot_control.preset_keywords); "all" is every required phrase.

    One exception: a STALE active preset —
    renamed/removed in profiles.json while state.db still holds the
    old name — must not kill the whole hourly run with no Telegram
    alert. Only that unknown-name case falls back to "all", loudly
    (log line + Telegram failure alert naming the stale preset, so
    the owner can send /preset all to clear it). A missing/corrupt
    profiles.json or a broken preset DEFINITION still fails loudly,
    never silently — those are config errors, not a stale preference.
    """
    try:
        return list(bot_control.preset_keywords())
    except ValueError as exc:
        # Unknown stored name, or broken preset definition? The
        # definition case is a config error: load_presets() raises
        # there too, so /preset cannot repair it either — fail loudly.
        try:
            known = bot_control.list_presets()
        except Exception as exc2:  # noqa: BLE001 — config broken, fail loudly
            raise RuntimeError(
                f"could not derive fetch keywords from profiles.json: {exc}"
            ) from exc2
        active = bot_control.get_active_preset()
        if active in known:
            # preset_keywords raised for a reason other than the
            # stored name — do not mask it.
            raise RuntimeError(
                f"could not derive fetch keywords from profiles.json: {exc}"
            ) from exc
        print(f"[preset] {exc}; falling back to all keywords for this run")
        _send_alert(
            f"⚠️ Job scanner: active preset '{bot_control._safe_echo(active)}' "
            "is unknown; using all keywords this run. Send /preset all to clear it.",
            dry_run,
        )
        return list(bot_control.preset_keywords("all"))
    except Exception as exc:  # noqa: BLE001 — clear error, no silent fallback
        raise RuntimeError(
            f"could not derive fetch keywords from profiles.json: {exc}"
        ) from exc


def backfill_window(last_success_ts, now=None):
    """Smallest LinkedIn f_TPR bucket covering the gap since the last
    successful run (epoch seconds in state.db meta, or None).

    Gap <= ~70 min -> "r3600" (cron on time); gap up to ~25h ->
    "r86400" (a skipped/delayed run); larger gap -> "r604800"
    (past week, so a long skip still backfills). No prior successful
    run -> "r86400", matching the 24h cold-start cap. Dedup
    suppresses repeats, so widening is safe.
    """
    if last_success_ts is None:
        return "r86400"
    now = now or datetime.now(timezone.utc)
    if isinstance(last_success_ts, datetime):
        last = last_success_ts
        if last.tzinfo is None:
            last = last.replace(tzinfo=timezone.utc)
    else:
        try:
            last = datetime.fromtimestamp(int(last_success_ts), tz=timezone.utc)
        except (TypeError, ValueError):
            return "r86400"
    gap = (now - last).total_seconds()
    if gap <= BACKFILL_GAP_1H_SECONDS:
        return "r3600"
    if gap <= BACKFILL_GAP_1D_SECONDS:
        return "r86400"
    return "r604800"


def _last_success_for(src_name):
    """Last-successful-run timestamp for one source (epoch seconds).

    Per-source meta key; falls back to the legacy
    global key written by pre-fix runs. Never creates state.db: the
    read helpers use a read-only connection, and a missing file
    returns None (see core/dedup.py).
    """
    value = dedup.get_meta(f"last_successful_run:{src_name}")
    if value is None:
        value = dedup.get_meta("last_successful_run")
    return value


def _parse_posted_date(value):
    """Parse a fetcher posted_date into an aware UTC datetime, or None if unknown.

    Thin wrapper over core.bot_control.parse_posted_date — the helper
    moved there so the saved-jobs list reuses the
    exact same parsing/ageing rules instead of a second copy. The
    rules are unchanged: ISO dates/datetimes and "N hours/days ago";
    date-only values age from END OF DAY (23:59:59 UTC), not midnight
   ; absurd digit counts return None.
    The function is imported directly (not via the bot_control module
    attribute): main's bot_control attribute is a patch point for the
    poll/is_paused Telegram surface, and pure helpers must not be
    shadowed by a test double that only implements that surface.
    """
    return _bot_parse_posted_date(value)


def _call_fetch(src, keyword, config, window=None):
    """Call a source fetcher, passing max_pages / window when it accepts them.

    LinkedIn accepts `window` (the backfill bucket); Wuzzuf has no
    date-filter parameter, so it is called without one (backfill there
    is dedup + posted-date filtering, see module docstring).
    """
    try:
        params = inspect.signature(src).parameters
    except (TypeError, ValueError):
        params = {}
    kwargs = {}
    if "max_pages" in params:
        kwargs["max_pages"] = config["max_pages"]
    if window is not None and "window" in params:
        kwargs["window"] = window
    return src(keyword, **kwargs)


def _sitemap_gate(jobs, snapshot_path, dry_run):
    """Diff-gate one sitemap inventory fetch. Returns (allowed, current, seeded).

    allowed: links eligible for matching/sending this run — ONLY URLs
    new vs the snapshot. current: the full fetched URL set (what the
    snapshot advances to at the end of a successful run). seeded:
    True when there was no usable previous snapshot.

    Seed-first (prototype review H2): a missing or corrupt snapshot
    (load_url_snapshot returns set() for both) SEEDS and sends
    NOTHING — new_urls() would otherwise report the whole daily
    inventory as "new" and alert up to ~59 jobs of unknown age.
    posted_date is None on every sitemap job, so main.py's
    cold-start cap (which only applies when a date is known) would
    let them all through — the diff gate here, not the cap, is the
    freshness decision for this source. Never writes on a dry run.
    """
    current = {job.get("link") for job in jobs if job.get("link")}
    previous = wuzzuf_sitemap.load_url_snapshot(snapshot_path)
    if not previous:
        if dry_run:
            print(f"[sitemap] first run: would seed snapshot with "
                  f"{len(current)} URLs; sending nothing from the sitemap "
                  "(dry run writes no snapshot)")
        else:
            wuzzuf_sitemap.seed_url_snapshot(snapshot_path, current)
            print(f"[sitemap] first run: seeded snapshot with "
                  f"{len(current)} URLs; sending nothing from the sitemap")
        return set(), current, True
    new = set(wuzzuf_sitemap.new_urls(current, previous))
    print(f"[sitemap] {len(new)} new URLs vs snapshot of {len(previous)}")
    return new, current, False


def _send_alert(text, dry_run):
    """Immediate Telegram alert for a failure. Never raises.

    If Telegram itself is down the alert cannot be delivered — the log
    line below and the run's exit code carry the failure instead.
    """
    if dry_run:
        print(f"[DRY RUN] alert (not sent): {text}")
        return
    try:
        notifier_send_message(text)
    except Exception as exc:  # noqa: BLE001 — alerts must never fail the run
        print(f"[alert] could not deliver failure alert ({type(exc).__name__}); log + exit code carry it")


def _flush_pending(dry_run):
    """Send held (paused) jobs. Returns (flushed, errors).

    A flushed job is marked seen only after its confirmed send. A job
    dropped by the host allowlist stays pending (fail-closed). A held
    job that has since become EXCLUDED (/exclude)
    also stays pending: the exclusion was added before it was ever
    sent, so sending it would violate the user's exclusion. Each
    pending job is guarded by its own try/except: a
    corrupt/legacy pending row used to abort the whole run before
    any fetch.
    """
    flushed, errors = 0, 0
    exclusions = dedup.get_exclusions()
    for pid, job, _ts in dedup.list_pending():
        try:
            title = sanitize_log(job.get("title"))
            if _is_excluded(job.get("title"), exclusions):
                print(f"[EXCLUDED] held job now excluded, keeping it pending: {title}")
                continue
            job["ref"] = pid[:8]  # short ref, for /applied and /saved replies
            if dry_run:
                print(f"[DRY RUN] would flush held job: {title}")
                continue
            try:
                sent = notifier_send(job)
            except TelegramError as exc:
                print(f"[SEND ERROR] held job {title}: {exc}")
                errors += 1
                continue
            if sent:
                hid = dedup.job_id(canonical(job))
                dedup.add(hid, dedup.cross_key(job))
                dedup.save_job_snapshot(hid, job)
                dedup.remove_pending(pid)
                flushed += 1
                time.sleep(SEND_RATE_LIMIT_DELAY)
            else:
                print(f"[DROPPED] held job {title} failed the host allowlist; keeping it pending")
        except Exception as exc:  # noqa: BLE001 — one bad pending row must not kill the run
            print(f"[PENDING ERROR] {sanitize_log(job.get('title') if isinstance(job, dict) else pid)}: {type(exc).__name__}")
            errors += 1
            continue
    return flushed, errors


def main(argv=None):
    parser = argparse.ArgumentParser(description="Job scanner: fetch, match, notify via Telegram.")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print what would be sent/held instead of sending; never touches Telegram.",
    )
    args = parser.parse_args(argv)
    dry_run = args.dry_run

    try:
        config = load_config()
    except (ValueError, OSError) as exc:
        print(f"[config] invalid configuration: {exc}", file=sys.stderr)
        return 2

    cold_start = not Path(dedup.DB).exists()
    cold_reason = "no state.db found at startup" if cold_start else None
    if not cold_start:
        # An existing state.db can still be cold: an empty seen table
        # (e.g. after a 90-day prune, or an empty file left by an old
        # dry run) or legacy MD5-length ids that can never match a new
        # SHA id. The read helpers use a read-only
        # connection, so this never creates state.db.
        try:
            if dedup.count_seen() == 0:
                cold_start, cold_reason = True, "seen table is empty"
            elif dedup.has_legacy_ids():
                cold_start, cold_reason = True, "seen table holds legacy MD5 ids"
        except Exception:  # noqa: BLE001 — state unreadable: treat as cold
            cold_start, cold_reason = True, "state.db unreadable"
    if cold_start:
        print(f"[state] cold start: {cold_reason}")
    # A dry run must not create state.db: init() is
    # skipped, and every dedup read below uses a read-only connection.
    if not dry_run:
        dedup.init()
    dedup.log_status()
    if not dry_run:
        removed = dedup.prune(days=config["dedup_ttl_days"])
        if removed:
            print(f"[state] pruned {removed} seen rows older than {config['dedup_ttl_days']}d")

    if not dry_run:
        try:
            validate_env()
        except ValueError as exc:
            # Generic message, never a secret (see core/notifier.py).
            print(f"[env] {exc}", file=sys.stderr)
            return 2

    # Backfill window per source, from each source's own last
    # successful run. A dry run must not move any
    # baseline: it consumes no jobs, so the next real run must still
    # backfill from the last REAL run.
    windows = {}
    for src_name, _src in SOURCES:
        try:
            last_success = _last_success_for(src_name)
        except Exception:  # noqa: BLE001 — no usable baseline, fall back to r86400
            last_success = None
        windows[src_name] = backfill_window(last_success)
        print(f"[backfill] {src_name} window={windows[src_name]} (last successful run: {last_success or 'none'})")

    paused = False
    if not dry_run:
        # Bot control must never fail the run; poll_commands already
        # swallows its own errors, this is belt-and-braces.
        try:
            bot_control.poll_commands()
            paused = bot_control.is_paused()
        except Exception as exc:  # noqa: BLE001
            print(f"[bot] poll failed, continuing: {type(exc).__name__}")

    holding = paused  # holding applies ONLY while paused (no quiet hours)
    if holding:
        print("[run] holding notifications (paused); matches will be stored as pending")

    errors = 0
    jobs_seen = 0
    jobs_sent = 0

    if not holding:
        flushed, flush_errors = _flush_pending(dry_run)
        jobs_sent += flushed
        errors += flush_errors

    sources_ok = 0
    ok_sources = []
    matched = []
    keywords = get_keywords(dry_run=dry_run)
    # Sitemap run state (only the wuzzuf-sitemap source uses these):
    # the fetched URL set, whether this run seeded, and whether the
    # fetch succeeded with a non-empty LINK set (the snapshot
    # advances at the end of the run only on the last condition —
    # code L1: a linkless fetch must not overwrite a good snapshot
    # with an empty set). sitemap_admitted is the gate's new-URL set;
    # sitemap_consumed is the subset that reached a terminal
    # evaluated state this run (sent, held, matcher-rejected,
    # cold-start-cap-consumed, or already seen on an earlier run).
    # The end-of-run advance covers consumed links ONLY: the
    # snapshot is the sitemap route's only
    # freshness signal, and advancing past an unsent job — send
    # failed, dropped by the allowlist, or excluded — would lose it
    # silently, because dedup never saw it. An unconsumed link
    # re-diffs next run, and dedup suppresses anything already sent.
    sitemap_current = None
    sitemap_seeded = False
    sitemap_ok = False
    sitemap_admitted = set()
    sitemap_consumed = set()
    # User exclusions: read once per run. An excluded
    # job is skipped BEFORE seen_this_run / dedup.add, so it is never
    # marked seen — clearing the exclusion lets it notify later.
    exclusions = dedup.get_exclusions()
    # Keys seen in THIS run: dedup.add() only happens after a confirmed
    # send (below), so without this a job appearing on two sources in
    # the same run would notify twice — the cross-source key only
    # suppresses the second source once the first send is recorded.
    seen_this_run = set()
    for src_name, src in SOURCES:
        src_jobs = 0
        src_errors = 0
        src_429s = 0
        # Sitemap: a whole-file inventory, not a keyword search — the
        # adapter returns the same ~4,800 jobs for every keyword, so
        # it is fetched + processed ONCE per run (first keyword). Later
        # keywords would re-match the same inventory 25x and inflate
        # jobs_seen; the adapter's per-process cache already makes the
        # download happen once, this makes the matching happen once.
        sitemap_done = False
        for keyword in keywords:
            if src_name == SITEMAP_SOURCE_NAME and sitemap_done:
                continue
            try:
                jobs = _call_fetch(src, keyword, config, window=windows[src_name])
            except Exception as exc:  # noqa: BLE001 — per-keyword capture
                if src_name == SITEMAP_SOURCE_NAME:
                    # One failure line, not 25: the cached failure
                    # would re-raise on every keyword anyway.
                    sitemap_done = True
                # Review fix R4: log the HTTP status when the fetcher
                # carried one (FetchError.status) — "FetchError" alone
                # cannot tell a 429 from a 403 in run logs, and the
                # 1.5 s keyword pacing cannot be tuned without it.
                status = getattr(exc, "status", None)
                status_txt = f" status={status}" if status is not None else ""
                print(f"[FETCH ERROR] {src_name} keyword {sanitize_log(keyword)!r}: {type(exc).__name__}{status_txt}")
                errors += 1
                src_errors += 1
                if status == 429:
                    src_429s += 1
            else:
                if src_name == SITEMAP_SOURCE_NAME:
                    sitemap_done = True
                    # src_jobs counts the fetched INVENTORY (pre-filter):
                    # a healthy sitemap day with zero NEW jobs is not a
                    # failed source — it fetched fine, the diff is just
                    # empty — so the zero-job failure rule (H3) must see
                    # the inventory size, not the post-gate count.
                    src_jobs += len(jobs)
                    try:
                        allowed, sitemap_current, sitemap_seeded = _sitemap_gate(
                            jobs, SITEMAP_SNAPSHOT_PATH, dry_run
                        )
                    except OSError as exc:
                        # Code L2, gate side: a snapshot write failure
                        # (the seed path — the diff branch never
                        # writes) degrades to a sitemap fetch failure
                        # for this run: log, drop the sitemap jobs,
                        # fail closed. The other sources still send.
                        print(f"[sitemap] snapshot write failed ({exc}); "
                              "dropping sitemap jobs this run")
                        sitemap_ok = False
                        sitemap_current = None
                        src_jobs = 0
                        src_errors += 1
                        jobs = []
                    else:
                        sitemap_admitted = allowed
                        # Code L1: sitemap_ok measures the link set
                        # the snapshot stores, not the raw job count.
                        sitemap_ok = bool(sitemap_current)
                        jobs = [job for job in jobs if job.get("link") in allowed]
                else:
                    src_jobs += len(jobs)
                for job in jobs:
                    try:
                        hid = dedup.job_id(canonical(job))
                        ck = dedup.cross_key(job)
                        if hid in seen_this_run or ck in seen_this_run:
                            continue
                        if dedup.exists(hid, ck):
                            # Already sent (or cap-consumed) on an
                            # earlier run: for a sitemap job this still
                            # counts as evaluated — the snapshot may
                            # advance past it. A same-run duplicate is
                            # NOT consumed above: its first copy is
                            # still unsent, and consuming the link now
                            # would lose the job if that send fails (M1).
                            if job.get("link") in sitemap_admitted:
                                sitemap_consumed.add(job.get("link"))
                            continue
                        jobs_seen += 1
                        if not match(job):
                            # Evaluated and rejected — it would only be
                            # rejected again, so the snapshot advances
                            # past it (M1: rejected is consumed).
                            if job.get("link") in sitemap_admitted:
                                sitemap_consumed.add(job.get("link"))
                            continue
                        if _is_excluded(job.get("title"), exclusions):
                            continue
                        seen_this_run.add(hid)
                        seen_this_run.add(ck)
                        matched_job = (job, hid, ck)
                    except Exception as exc:  # noqa: BLE001 — one bad job must not kill the run
                        print(f"[JOB ERROR] {sanitize_log(job.get('title'))}: {type(exc).__name__}")
                        errors += 1
                        continue
                    matched.append((job, hid, ck))
            finally:
                # Inter-keyword pacing: without it the ~25
                # keywords fire back-to-back and earn 429s on LinkedIn,
                # and Tanqeeb has no enforced floor at all. The sleep
                # sits in `finally`: the old position
                # after the job loop was skipped by the `continue` in
                # the except block, so pacing was absent exactly on the
                # failure path — when 429s are happening.
                if src_name in ("linkedin", "tanqeeb"):
                    time.sleep(KEYWORD_DELAY_S)
        # The sitemap is a whole-file inventory, not a keyword search:
        # it is fetched once (first keyword), so the log line must not
        # claim it was fetched "across N keywords".
        if src_name == SITEMAP_SOURCE_NAME:
            print(f"[{src_name}] fetched {src_jobs} jobs "
                  "(whole-file inventory, fetched once), "
                  f"{src_errors} keyword errors ({src_429s} HTTP 429)")
        else:
            print(f"[{src_name}] fetched {src_jobs} jobs across {len(keywords)} keywords, "
                  f"{src_errors} keyword errors ({src_429s} HTTP 429)")
        # Zero jobs across all keywords counts as a FAILED source
        #: a 429 storm or a redesign that yields zero
        # cards is not "no jobs today" — it gets the failure alert
        # (unless it is a known-blocked, silenced source),
        # is excluded from sources_ok, and does not advance its
        # backfill baseline.
        if src_jobs > 0:
            sources_ok += 1
            ok_sources.append(src_name)
        else:
            # Review fix R6: include the keyword-error count so a
            # genuinely quiet source (0 errors, 0 jobs) reads
            # differently from a blocked one in the alert itself.
            if src_errors:
                reason = f"failed on every keyword ({src_errors} keyword errors)"
            else:
                reason = ("returned no jobs for any keyword (0 keyword errors — "
                          "the source answered but listed nothing; check whether "
                          "it changed or is blocking)")
            # Known-blocked sources (SILENCED_FAILURE_ALERT_SOURCES)
            # fail every run by design of the block; their failure
            # is logged above but raises no Telegram alert.
            if src_name not in SILENCED_FAILURE_ALERT_SOURCES:
                _send_alert(
                    f"⚠️ Job scanner: source {src_name} {reason} this run. "
                    "Jobs from this source may be missed.",
                    dry_run,
                )

    # Description enrichment — ranking only, same
    # run, bounded: Tanqeeb detail pages only, 5s per job, max 10
    # jobs, 20s total budget. A slow/failed fetch degrades to
    # title-only ranking; enrichment can never fail the run or hold
    # an alert — the send loop below runs regardless, and this call
    # is guarded so even an unexpected error changes nothing.
    try:
        stats = enrich_matched([job for job, _hid, _ck in matched])
        if stats["enriched"] or stats["failed"]:
            print(f"[enrich] descriptions: {stats['enriched']} enriched, "
                  f"{stats['failed']} failed, "
                  f"{stats['skipped_cap']} skipped (cap), "
                  f"{stats['skipped_budget']} skipped (budget)")
    except Exception as exc:  # noqa: BLE001 — enrichment must never block alerts
        print(f"[enrich] enrichment failed, continuing title-only: {type(exc).__name__}")

    # Best matches first (score is set by the matcher, plus any
    # description bonus from enrichment above).
    matched.sort(key=lambda item: item[0].get("score") or 0, reverse=True)

    for job, hid, ck in matched:
        title = sanitize_log(job.get("title"))
        job["ref"] = hid[:8]  # short ref, for /applied and /saved replies
        if cold_start:
            posted = _parse_posted_date(job.get("posted_date"))
            if posted is not None:
                age_hours = (datetime.now(timezone.utc) - posted).total_seconds() / 3600
                if age_hours > config["cold_start_max_age_hours"]:
                    print(
                        f"[cold-start] skipping job older than "
                        f"{config['cold_start_max_age_hours']}h: {title}"
                    )
                    # Deliberate exception to "add only after a confirmed
                    # send" (see module docstring): the job was evaluated
                    # and intentionally suppressed by the cold-start cap.
                    if not dry_run:
                        dedup.add(hid, ck)
                    # Cap-consumed: evaluated and intentionally
                    # suppressed, so the snapshot advances past it (M1).
                    if job.get("link") in sitemap_admitted:
                        sitemap_consumed.add(job.get("link"))
                    continue
        if holding:
            if dry_run:
                print(f"[DRY RUN] would hold (paused): {title}")
            else:
                dedup.add_pending(hid, job)
            # Held: the pending row is the delivery record, so the
            # snapshot advances past it (M1) — _flush_pending sends
            # it on the next unpaused run.
            if job.get("link") in sitemap_admitted:
                sitemap_consumed.add(job.get("link"))
            continue
        if dry_run:
            print(f"[DRY RUN] would send: {title} — {sanitize_log(job.get('company'))} (ref {job['ref']})")
            continue
        try:
            sent = notifier_send(job)
        except TelegramError as exc:
            print(f"[SEND ERROR] {title}: {exc}")
            errors += 1
            _send_alert(
                "⚠️ Job scanner: failed to send a job alert. "
                "The job was NOT marked seen and will retry next run.",
                dry_run,
            )
            continue
        if sent:
            dedup.add(hid, ck)
            # snapshot the SENT job so /saved can list
            # it later with its posting age (tracked holds id only).
            dedup.save_job_snapshot(hid, job)
            # Confirmed sent: the snapshot advances past it (M1).
            # A failed send (TelegramError above) or a drop (below)
            # deliberately does NOT mark the link consumed — it
            # re-diffs next run and retries.
            if job.get("link") in sitemap_admitted:
                sitemap_consumed.add(job.get("link"))
            jobs_sent += 1
            time.sleep(SEND_RATE_LIMIT_DELAY)
        else:
            # Dropped by the host allowlist: not marked seen, so it stays
            # eligible if the allowlist later grows.
            print(f"[DROPPED] {title} not marked seen; will be re-evaluated next run")

    # Record each healthy source's last successful run HERE, at the
    # end: recording it before the send loop meant a
    # crash/timeout mid-send still shrank the next window and lost
    # the unsent jobs. Never on a dry run. Only sources that returned
    # at least one job (H3) advance their baseline.
    if not dry_run and ok_sources:
        now_ts = str(int(datetime.now(timezone.utc).timestamp()))
        for src_name in ok_sources:
            dedup.set_meta(f"last_successful_run:{src_name}", now_ts)

    # Sitemap snapshot advance: at the END of the run, after the send
    # loop, and only on a successful non-dry-run fetch with a
    # non-empty LINK set — the same crash-safety reason as the
    # baselines above (M5): a crash mid-send must not advance the
    # snapshot past unsent new jobs, or they would never alert (the
    # next run's diff would exclude them while dedup never saw
    # them). A seeded run already saved at gate time. On fetch
    # failure sitemap_ok is False, the snapshot is untouched, and the
    # existing zero-job failure alert above carries it.
    # Fix-round M1/L4: the advance covers CONSUMED new links only —
    # current minus (admitted minus consumed). A link whose send
    # failed, was dropped by the allowlist, or was excluded stays
    # OUT of the saved set, so the next run's diff still includes it
    # and it retries; dedup suppresses anything already sent.
    # Code L2: a snapshot write failure here must not fail a run
    # whose sends already succeeded (they are deduped) — log and
    # continue; the next run re-diffs and dedup suppresses re-sends.
    if (not dry_run and sitemap_ok and sitemap_current is not None
            and not sitemap_seeded):
        to_save = sitemap_current - (sitemap_admitted - sitemap_consumed)
        try:
            wuzzuf_sitemap.save_url_snapshot(SITEMAP_SNAPSHOT_PATH, to_save)
        except OSError as exc:
            print(f"[sitemap] snapshot save failed ({exc}); sends already "
                  "done and deduped, continuing")
        else:
            print(f"[sitemap] snapshot saved: {len(to_save)} URLs")

    if sources_ok == 0:
        print("[run] all sources failed")
        return 1
    print(f"[run] done: sources_ok={sources_ok}/{len(SOURCES)} jobs_seen={jobs_seen} jobs_sent={jobs_sent} errors={errors}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
