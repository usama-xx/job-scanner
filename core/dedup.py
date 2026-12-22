"""Dedup + scanner state in SQLite.

- Identifiers are SHA-256. Older versions used MD5 ids (32 hex
  chars), so legacy rows never match new ids. That is NOT silently
  safe on its own: an upgrade with an existing state.db would
  re-notify every previously seen job with no bound, so main.py
  treats "seen table holds legacy 32-hex ids, or is empty" as a
  cold start for cap purposes — see has_legacy_ids().
- Reads use a read-only connection (mode=ro URI): a dry run or a
  fresh checkout must never CREATE state.db as a side effect of a
  SELECT (sqlite3.connect() creates the file). Writes keep the
  normal read-write connection.
- One connection per operation, via a context manager, timeout=30.
- Cross-source dedup: exists()/add() also check/store a cross key
  (normalised title+company) from core.matcher.cross_key, prefixed
  with "cross:" so it cannot collide with a platform id.
- Tables: seen (platform ids AND cross keys), meta (key/value scanner
  state: pause flag, Telegram update offset, last successful run,
  active preset, exclusions), pending (jobs held while paused — never marked seen until actually
  sent), tracked (jobs the user marked applied/saved by replying to
  a notification with /applied or /saved), job_snapshots (display
  fields of each job actually sent, keyed by dedup id, so a saved
  job can be listed with its posting age).
"""
import hashlib
import json
import sqlite3
import time
from pathlib import Path
from urllib.parse import quote

DB = str(Path(__file__).resolve().parent.parent / "state.db")
SQLITE_TIMEOUT = 30

_SCHEMA = """
CREATE TABLE IF NOT EXISTS seen (
    id TEXT PRIMARY KEY,
    ts INTEGER
);
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT
);
CREATE TABLE IF NOT EXISTS pending (
    id TEXT PRIMARY KEY,
    job_json TEXT NOT NULL,
    ts INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS tracked (
    id TEXT NOT NULL,
    kind TEXT NOT NULL,
    ts INTEGER NOT NULL,
    PRIMARY KEY (id, kind)
);
-- a snapshot of each job actually SENT (title /
-- company / link / posted_date / source, keyed by dedup id). The
-- tracked table holds only id+kind+ts, so without this a saved job
-- could never be displayed with its posting age. Snapshots are
-- written at confirmed-send time (main.py), never at match time:
-- a matched-but-unsent job has no snapshot. Rows are never pruned
-- or deleted by this module — hiding old saves is a display rule
-- in core.bot_control, not a delete.
CREATE TABLE IF NOT EXISTS job_snapshots (
    id TEXT PRIMARY KEY,
    job_json TEXT NOT NULL,
    ts INTEGER NOT NULL
);
"""


def _connect():
    return sqlite3.connect(DB, timeout=SQLITE_TIMEOUT)


def _connect_ro():
    """Read-only connection: never creates state.db as a side effect.

    sqlite3.connect() creates a missing file on connect, so plain
    reads (exists/get_meta/list_pending/...) would create state.db
    during a dry run or on a fresh checkout. mode=ro refuses to
    create the file and raises OperationalError instead, which the
    read helpers already treat as "no data".
    """
    uri = "file:" + quote(DB, safe="/") + "?mode=ro"
    return sqlite3.connect(uri, uri=True, timeout=SQLITE_TIMEOUT)


def init():
    with _connect() as con:
        con.executescript(_SCHEMA)


def job_id(canonical_str):
    """Stable dedup id for a canonical job string (SHA-256 hex)."""
    return hashlib.sha256(canonical_str.encode("utf-8")).hexdigest()


def cross_key(job):
    """Cross-source key: "cross:" + normalised title + company.

    Uses the shared rule in core.matcher.cross_key. The "cross:"
    prefix keeps cross keys in a separate namespace from platform
    ids in the seen table.
    """
    from core.matcher import cross_key as matcher_cross_key

    return "cross:" + matcher_cross_key(job)


def find_seen_by_prefix(prefix):
    """Full seen id whose hex starts with `prefix`, or None.

    Used to resolve the 8-char job ref from a notification back to
    the full SHA dedup id when the user replies /applied or /saved.
    The prefix must be hex; anything else returns None (never a
    wildcard match on untrusted input). If several ids share the
    prefix, the most recently seen one wins (ORDER BY ts DESC) —
    with 8 hex chars (32 bits) a collision is already unlikely, and
    picking the newest is the least surprising resolution.
    """
    if not prefix or not all(c in "0123456789abcdef" for c in prefix.lower()):
        return None
    try:
        with _connect_ro() as con:
            row = con.execute(
                "SELECT id FROM seen WHERE id LIKE ? AND id NOT LIKE 'cross:%' "
                "ORDER BY ts DESC LIMIT 1",
                (prefix.lower() + "%",),
            ).fetchone()
    except sqlite3.OperationalError:
        return None
    return row[0] if row else None


def has_legacy_ids():
    """True if the seen table holds pre-Phase-2 MD5-length ids.

    MD5 hex is 32 chars; SHA-256 hex is 64; cross keys carry the
    "cross:" prefix. A 32-char row can therefore never match a new
    SHA id — the run must treat the state as cold for cap purposes.
    Missing file/table counts as False here (the
    caller treats "no file" as cold already).
    """
    try:
        with _connect_ro() as con:
            row = con.execute(
                "SELECT 1 FROM seen WHERE length(id) = 32 "
                "AND id NOT LIKE 'cross:%' LIMIT 1"
            ).fetchone()
    except sqlite3.OperationalError:
        return False
    return row is not None


def track_job(job_id_value, kind):
    """Record a job as applied or saved. Idempotent.

    kind must be "applied" or "saved"; anything else is a caller bug
    and raises ValueError.
    """
    if kind not in ("applied", "saved"):
        raise ValueError(f"track_job kind must be 'applied' or 'saved', got {kind!r}")
    with _connect() as con:
        con.execute(
            "INSERT OR IGNORE INTO tracked VALUES (?,?,?)",
            (job_id_value, kind, int(time.time())),
        )


def is_tracked(job_id_value, kind):
    try:
        with _connect_ro() as con:
            row = con.execute(
                "SELECT 1 FROM tracked WHERE id=? AND kind=?",
                (job_id_value, kind),
            ).fetchone()
    except sqlite3.OperationalError:
        return False
    return row is not None


def list_tracked(kind):
    """Tracked rows of one kind, newest first: [(id, kind, ts), ...]."""
    try:
        with _connect_ro() as con:
            return con.execute(
                "SELECT id, kind, ts FROM tracked WHERE kind=? "
                "ORDER BY ts DESC, id",
                (kind,),
            ).fetchall()
    except sqlite3.OperationalError:
        return []


def count_tracked(kind):
    try:
        with _connect_ro() as con:
            return con.execute(
                "SELECT COUNT(*) FROM tracked WHERE kind=?", (kind,)
            ).fetchone()[0]
    except sqlite3.OperationalError:
        return 0


def exists(key, cross_key=None):
    """True if the platform id OR the cross key was already seen.

    A missing table (e.g. a dry run before any init) counts as "not
    seen" rather than raising.
    """
    try:
        with _connect_ro() as con:
            if cross_key is not None:
                row = con.execute(
                    "SELECT 1 FROM seen WHERE id=? OR id=?", (key, cross_key)
                ).fetchone()
            else:
                row = con.execute("SELECT 1 FROM seen WHERE id=?", (key,)).fetchone()
    except sqlite3.OperationalError:
        return False
    return row is not None


def add(key, cross_key=None):
    """Record a platform id (and its cross key) as seen. Idempotent."""
    now = int(time.time())
    with _connect() as con:
        con.execute("INSERT OR IGNORE INTO seen VALUES (?,?)", (key, now))
        if cross_key is not None:
            con.execute("INSERT OR IGNORE INTO seen VALUES (?,?)", (cross_key, now))


def prune(days=90):
    """Delete seen rows older than `days`. Returns the number removed.

    Pending rows are NOT pruned: a held job must never be silently lost.
    """
    cutoff = int(time.time()) - days * 86400
    with _connect() as con:
        cur = con.execute("DELETE FROM seen WHERE ts < ?", (cutoff,))
        return cur.rowcount


def count_seen():
    try:
        with _connect_ro() as con:
            return con.execute("SELECT COUNT(*) FROM seen").fetchone()[0]
    except sqlite3.OperationalError:
        return 0


def log_status():
    """Log state.db status at startup so a cache-restore miss is visible.

    A restore miss (file gone / row count 0 after months of runs) is the
    first sign the Actions cache evicted state — and it explains a
    re-notification burst. Never crashes: a missing file just reports.
    """
    path = Path(DB)
    if not path.exists():
        print(f"[state] state.db exists=False (cold start: no prior state)")
        return
    try:
        seen_rows = count_seen()
        pending_rows = count_pending()
    except sqlite3.Error:
        seen_rows, pending_rows = "?", "?"
    print(f"[state] state.db exists=True seen_rows={seen_rows} pending_rows={pending_rows}")


# --- meta (key/value scanner state) ---

def get_meta(key, default=None):
    try:
        with _connect_ro() as con:
            row = con.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    except sqlite3.OperationalError:
        return default
    return row[0] if row else default


def set_meta(key, value):
    with _connect() as con:
        con.execute(
            "INSERT INTO meta VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, str(value)),
        )


# --- exclusions ---
# User-managed title-exclusion patterns, stored as a JSON list in
# meta under key "exclusions". Matching itself lives in
# core.bot_control.is_excluded (word-boundary, title only — the same
# rule as the matcher reject list, never the company name).

def get_exclusions():
    """Stored exclusion patterns, in the order added. [] when unset.

    A corrupt row returns [] and logs, never raises: one bad meta
    value must not abort a run (same policy as list_pending).
    """
    raw = get_meta("exclusions")
    if raw is None:
        return []
    try:
        value = json.loads(raw)
    except (json.JSONDecodeError, TypeError, ValueError):
        print("[state] skipping corrupt exclusions meta (bad JSON)")
        return []
    if not isinstance(value, list):
        print("[state] skipping corrupt exclusions meta (not a list)")
        return []
    return [str(p) for p in value]


def set_exclusions(patterns):
    """Replace the stored exclusion list (a list of strings)."""
    set_meta("exclusions", json.dumps([str(p) for p in patterns]))


# --- job snapshots ---

_SNAPSHOT_FIELDS = ("title", "company", "link", "posted_date", "source")


def save_job_snapshot(job_id_value, job):
    """Store the display fields of a SENT job, keyed by its dedup id.

    Overwrites on re-send (INSERT OR REPLACE): the newest send wins.
    Only the whitelisted display fields are kept — never score /
    matched_phrase internals, never the short ref.
    """
    snapshot = {k: job.get(k) for k in _SNAPSHOT_FIELDS}
    with _connect() as con:
        con.execute(
            "INSERT OR REPLACE INTO job_snapshots VALUES (?,?,?)",
            (job_id_value, json.dumps(snapshot, default=str), int(time.time())),
        )


def get_job_snapshot(job_id_value):
    """Snapshot dict for a job id, or None (never sent / legacy row).

    A corrupt row returns None and logs, never raises — the caller
    shows "details unavailable" for that job instead of crashing.
    """
    try:
        with _connect_ro() as con:
            row = con.execute(
                "SELECT job_json FROM job_snapshots WHERE id=?", (job_id_value,)
            ).fetchone()
    except sqlite3.OperationalError:
        return None
    if row is None:
        return None
    try:
        value = json.loads(row[0])
    except (json.JSONDecodeError, TypeError, ValueError):
        print(f"[state] skipping corrupt job snapshot {job_id_value!r} (bad JSON)")
        return None
    return value if isinstance(value, dict) else None


# --- pending (jobs held while the bot is paused) ---

def add_pending(job_id_value, job):
    """Hold a job for later delivery. Idempotent on the job id."""
    with _connect() as con:
        con.execute(
            "INSERT OR IGNORE INTO pending VALUES (?,?,?)",
            (job_id_value, json.dumps(job, default=str), int(time.time())),
        )


def list_pending():
    """Pending jobs in hold order: [(id, job_dict, ts), ...].

    A corrupt row (bad JSON) is skipped and logged, never fatal: one
    bad row must not abort the whole run before any fetch.
    """
    try:
        with _connect_ro() as con:
            rows = con.execute("SELECT id, job_json, ts FROM pending ORDER BY ts").fetchall()
    except sqlite3.OperationalError:
        return []
    pending = []
    for pid, job_json, ts in rows:
        try:
            pending.append((pid, json.loads(job_json), ts))
        except (json.JSONDecodeError, TypeError, ValueError):
            print(f"[state] skipping corrupt pending row {pid!r} (bad JSON)")
            continue
    return pending


def remove_pending(job_id_value):
    with _connect() as con:
        con.execute("DELETE FROM pending WHERE id=?", (job_id_value,))


def count_pending():
    try:
        with _connect_ro() as con:
            return con.execute("SELECT COUNT(*) FROM pending").fetchone()[0]
    except sqlite3.OperationalError:
        return 0
