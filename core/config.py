"""Tunable scanner configuration (config.json at the repo root).

Keywords are NOT in config: they come from profiles.json via
core.matcher.keywords_from_profiles() (single source of truth).

No digest, no quiet hours, no instant_alerts: every match pings
immediately, 24/7 — noise
is fine, missing a good job is not. The heartbeat is an immediate
Telegram alert when a source fetch or a send fails, plus a non-zero
exit when ALL sources fail. Holding exists only while the bot is
paused (/pause); there is no scheduled periodic message of any kind.
"""
import json
from pathlib import Path

DEFAULT_CONFIG_PATH = Path(__file__).resolve().parent.parent / "config.json"

DEFAULTS = {
    "max_pages": 3,
    "dedup_ttl_days": 90,
    "cold_start_max_age_hours": 24,
}

# Removed settings. If a stale config still sets one, fail loudly
# instead of silently ignoring a setting the user believes is active.
REMOVED_KEYS = ("digest", "quiet_hours", "instant_alerts")


def _merge(base, override):
    merged = dict(base)
    for key, value in override.items():
        if key.startswith("_"):
            continue  # "_comment" / "_note" keys are documentation, not settings
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def _validate(cfg):
    for key in REMOVED_KEYS:
        if key in cfg:
            raise ValueError(
                f"config: {key!r} was removed "
                "(no digest / quiet hours — instant pings only); "
                "delete it from config.json"
            )
    # bool is a subclass of int in Python, so isinstance(True, int)
    # is True — a JSON `true` must not pass as max_pages.
    # max_pages is capped at 5: the fetchers' own caps are 3,
    # and a typo must not hammer sources or blow the 15-minute
    # workflow timeout.
    for key, minimum, maximum in (
        ("max_pages", 1, 5),
        ("dedup_ttl_days", 1, None),
        ("cold_start_max_age_hours", 0, None),
    ):
        value = cfg.get(key)
        if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
            raise ValueError(f"config: {key} must be an integer >= {minimum}")
        if maximum is not None and value > maximum:
            raise ValueError(f"config: {key} must be an integer <= {maximum}")


def load_config(path=None):
    """Load config.json (defaults when the file is missing), merged over DEFAULTS."""
    path = Path(path) if path is not None else DEFAULT_CONFIG_PATH
    override = {}
    if path.exists():
        with open(path, encoding="utf-8") as f:
            override = json.load(f)
        if not isinstance(override, dict):
            raise ValueError("config: top level must be a JSON object")
    cfg = _merge(DEFAULTS, override)
    _validate(cfg)
    return cfg
