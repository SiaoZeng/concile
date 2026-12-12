"""Model-scoped context settings, validation and compaction boundaries."""

import dataclasses
from types import SimpleNamespace

import pytest

from concile.autopilot import should_auto_compact
from concile.providers.acp.adapter import _apply_prompt_usage, _apply_usage_update
from concile.providers.context_policy import ContextProfile, context_profile
from concile.providers.drivers import DRIVER_SPECS
from concile.providers.instances import default_instance_spec, is_builtin_default, validate_instance
from concile.providers.registry import build_instance


@pytest.mark.parametrize("driver", ["codex", "antigravity"])
def test_context_profiles_inherit_per_field_without_unlocking_other_settings(driver):
    default = default_instance_spec(driver)
    schema = DRIVER_SPECS[driver]
    assert schema.validate_config({"context_profiles": {"*": {}}, **schema.default_config()}) == default.config
    config = {"context_profiles": {
        "*": {"window_tokens": 240000, "compact_percent": 80, "active_tokens": 90000},
        "exact": {"active_tokens": 0, "window_tokens": 872000},
    }, "compaction_strategy": "provider_managed"}
    spec = validate_instance(instance_id=driver, driver=driver, config=config)
    assert is_builtin_default(spec)
    assert build_instance(spec).compaction_strategy == "provider_managed"
    assert context_profile(spec.config, "exact") == ContextProfile(872000, 80, 0)
    assert context_profile(spec.config, "Exact") == context_profile(spec.config, None) == ContextProfile(240000, 80, 90000)
    assert not is_builtin_default(dataclasses.replace(spec, config={**spec.config, "retry": ["max_attempts=2"]}))
    if driver == "antigravity":
        assert not is_builtin_default(dataclasses.replace(spec, config={**spec.config, "transport": "stream-json"}))


@pytest.mark.parametrize("profiles", [
    None, 3, [], {"*": None}, {"*": {"unknown": 1}}, {"*": {"active_tokens": False}},
    {"*": {"window_tokens": "100"}}, {"*": {"compact_percent": 0}}, {"*": {"compact_percent": 101}},
    {"*": {"compact_percent": 75.0}}, {"*": {"active_tokens": -1}}, {"*": {"window_tokens": 0}},
    {"*": {"active_tokens": 2**31}}, {"": {}}, {"bad id": {}}, {"__proto__": {}}, {"x" * 257: {}},
    {str(i): {"compact_percent": 50} for i in range(65)},
])
def test_context_profiles_reject_invalid_data(profiles):
    with pytest.raises(ValueError, match="context_profiles"):
        DRIVER_SPECS["codex"].validate_config({"context_profiles": profiles})


@pytest.mark.parametrize("driver,reported,requested,boundary", [
    ("antigravity", 1048576, None, 786432),
    ("antigravity", 1048576, 500000, 375000),
    ("codex", 828400, 872000, 621300),
    ("codex", 258400, 872000, 193800),
])
def test_threshold_uses_smaller_of_reported_window_and_local_limit(driver, reported, requested, boundary):
    usage = {"modelContextWindow": reported, "last": {"totalTokens": boundary - 1}, "total_tokens": 9000000}
    assert not should_auto_compact(driver, usage, window_tokens=requested)[0]
    usage["last"]["totalTokens"] += 1
    assert should_auto_compact(driver, usage, window_tokens=requested)[0]
    assert usage["modelContextWindow"] == reported


def test_optional_cap_and_per_turn_fallback_respect_cooldown_and_capabilities():
    usage = {"modelContextWindow": 828400, "last": {"totalTokens": 200000}}
    assert should_auto_compact("codex", usage, active_tokens_threshold=200000)[0]
    assert not should_auto_compact("codex", dict(usage, compact_failed_at=100), active_tokens_threshold=200000, now=101)[0]
    legacy = {"last_turn_input_tokens": 80000, "total_tokens": 1700000}
    assert should_auto_compact("antigravity", legacy, window_tokens=100000, window_pct_threshold=80)[0]
    assert not should_auto_compact("codex", legacy, window_tokens=100000)[0]
    assert not should_auto_compact("antigravity", {"total_tokens": 1700000}, window_tokens=100000)[0]


@pytest.mark.parametrize("counter", [{"total_tokens": 4000000}, {"cache_read_tokens": 46000000}])
def test_local_window_does_not_disable_legacy_delta_safeguards(counter):
    usage = {**counter, "last_turn_input_tokens": 20000}
    expected = should_auto_compact("antigravity", usage)
    assert expected[0] and should_auto_compact("antigravity", usage, window_tokens=1048576) == expected


def test_acp_zero_occupancy_replaces_previous_sample_and_ignores_cumulative_input():
    tracker = SimpleNamespace(usage={})
    _apply_usage_update(tracker, {"used": 500000, "size": 1048576})
    _apply_usage_update(tracker, {"used": 0, "size": 1048576})
    _apply_prompt_usage(tracker, {"inputTokens": 450000})
    assert tracker.usage["last"] == {"totalTokens": 0}
    assert tracker.usage["input_tokens"] == 450000
    for last in (tracker.usage["last"], {"inputTokens": 450000}, {"inputTokens": 450000, "totalTokens": 0}):
        assert not should_auto_compact("antigravity", dict(tracker.usage, last=last), window_tokens=500000)[0]
