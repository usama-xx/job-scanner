"""Tests for core/config.py + config.json — defaults and overrides.

Config is tunable without editing code; keywords are NOT in config
(they come from profiles.json via the matcher).
"""
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core.config import load_config


def test_defaults():
    # No digest, no quiet hours, no instant_alerts: instant pings
    # only; the heartbeat is an
    # immediate alert on failure + non-zero exit when all sources fail.
    cfg = load_config(path=ROOT / "does-not-exist.json")
    assert cfg == {
        "max_pages": 3,
        "dedup_ttl_days": 90,
        "cold_start_max_age_hours": 24,
    }
    assert "digest" not in cfg
    assert "quiet_hours" not in cfg
    assert "instant_alerts" not in cfg


def test_removed_settings_are_rejected_not_silently_ignored(tmp_path):
    # A config that still sets digest / quiet_hours / instant_alerts
    # must fail loudly: silently ignoring a setting the owner turned
    # off would hide a stale config.
    for key in ("digest", "quiet_hours", "instant_alerts"):
        p = tmp_path / "config.json"
        p.write_text(json.dumps({key: {"enabled": True} if key != "instant_alerts" else False}))
        with pytest.raises(ValueError, match=key):
            load_config(path=p)


def test_overrides_merge_onto_defaults(tmp_path):
    p = tmp_path / "config.json"
    p.write_text(json.dumps({"max_pages": 5, "dedup_ttl_days": 30}))
    cfg = load_config(path=p)
    assert cfg["max_pages"] == 5
    assert cfg["dedup_ttl_days"] == 30
    assert cfg["cold_start_max_age_hours"] == 24


def test_comment_keys_are_stripped(tmp_path):
    p = tmp_path / "config.json"
    p.write_text(json.dumps({"_comment": "reasoning goes here", "max_pages": 2}))
    cfg = load_config(path=p)
    assert "_comment" not in cfg
    assert cfg["max_pages"] == 2


def test_keywords_are_not_in_config():
    cfg = load_config(path=ROOT / "does-not-exist.json")
    assert "keywords" not in cfg
    assert "profiles" not in cfg


def test_invalid_max_pages_raises(tmp_path):
    p = tmp_path / "config.json"
    p.write_text(json.dumps({"max_pages": 0}))
    with pytest.raises(ValueError):
        load_config(path=p)


def test_max_pages_above_five_raises(tmp_path):
    # Review fix L11 (2026-12-08): max_pages is capped at 5 — the
    # fetchers' own caps are 3, and a typo must not hammer sources
    # or blow the 15-minute workflow timeout.
    p = tmp_path / "config.json"
    p.write_text(json.dumps({"max_pages": 6}))
    with pytest.raises(ValueError):
        load_config(path=p)
    p.write_text(json.dumps({"max_pages": 5}))
    assert load_config(path=p)["max_pages"] == 5


def test_boolean_values_are_rejected_not_accepted_as_ints(tmp_path):
    # Review fix N4 (2026-12-08): bool is an int subclass in Python,
    # so a JSON `true` used to pass as max_pages.
    for key, value in (
        ("max_pages", True),
        ("dedup_ttl_days", True),
        ("cold_start_max_age_hours", False),
    ):
        p = tmp_path / "config.json"
        p.write_text(json.dumps({key: value}))
        with pytest.raises(ValueError, match=key):
            load_config(path=p)


def test_repo_config_json_loads_and_matches_defaults():
    cfg = load_config(path=ROOT / "config.json")
    assert cfg["max_pages"] == 3
    assert cfg["dedup_ttl_days"] == 90
    assert cfg["cold_start_max_age_hours"] == 24
    assert "digest" not in cfg
    assert "quiet_hours" not in cfg
