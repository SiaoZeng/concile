"""Context samples are distinct from cumulative prompt billing counters."""

from concile.turns.seat_turn import normalize_counters


def sample(inp, cached, out):
    return {"token_scope": "thread", "total_tokens": inp + out,
            "total": {"inputTokens": inp, "cachedInputTokens": cached, "outputTokens": out},
            "last": {"totalTokens": 550000}}


def test_thread_deltas_keep_cache_a_subset_of_input():
    old = sample(60000000, 59000000, 90000)
    new = sample(69000000, 67984000, 96000)
    usage, cost = normalize_counters(new, old, True, None)
    assert cost is None and usage["turn_tokens"] == 9006000
    assert usage["turn_usage"] == dict(input_tokens=9000000, output_tokens=6000, cache_read_tokens=8984000)
    assert usage["last"] == new["last"] and "turn_usage" not in new


def test_invalid_or_missing_thread_baselines_are_unknown():
    new = sample(9000000, 8800000, 500)
    for old in ({}, {"total_tokens": 10}, sample(400, 300, 800), sample(1000000, 0, 30)):
        assert "turn_usage" not in normalize_counters(new, old, True, None)[0]
    fresh = normalize_counters(new, {}, False, None)[0]
    assert fresh["turn_usage"]["cache_read_tokens"] == 8800000


def test_partial_breakdown_omits_unreported_cache_and_never_adds_reasoning():
    old = sample(1000, 950, 100)
    del old["total"]["cachedInputTokens"]
    new = sample(2000, 1800, 200)
    new["total"]["reasoningOutputTokens"] = 55
    delta = normalize_counters(new, old, True, None)[0]
    assert delta["turn_usage"] == {"input_tokens": 1000, "output_tokens": 100}
    assert delta["turn_tokens"] == 1100


def test_thread_breakdown_requires_consistent_integer_totals():
    new = sample(2000, 1800, 200)
    new["turn_usage"] = {"input_tokens": 42}  # stale or supplied by the provider
    for field, value in [("inputTokens", True), ("inputTokens", 1999), ("outputTokens", None),
                         ("cachedInputTokens", 2001), ("cachedInputTokens", -1)]:
        raw = {**new, "total": {**new["total"], field: value}}
        usage = normalize_counters(raw, {}, False, None)[0]
        assert usage["turn_tokens"] == 2200 and "turn_usage" not in usage
