from nl2sql_bench.scoring import metrics


def test_empty_metrics_have_no_rates_or_latency() -> None:
    summary = metrics.compute_metrics([], {})
    assert summary["by_difficulty"] == summary["by_db_host"] == {}
    overall = summary["overall"]
    assert overall["items"] == overall["scored"] == overall["gold_errors"] == 0
    assert overall["ex"] is None
    assert overall["ex_ci_95"] is None
    assert overall["valid_sql_rate"] is None
    assert overall["em_norm"] is None
    assert overall["benchmark_index"] is None
    assert overall["latency_ms"] == {"p50": None, "p90": None, "mean": None}
    assert overall["total_tokens"] == {"sum": 0, "mean": None}


def test_tool_efficiency_handles_buckets_unknown_stops_and_llm_only() -> None:
    rows = [
        {
            "difficulty": "easy", "db_host": "a", "ex": correct, "valid_sql": True, "em_norm": False,
            "mismatch_reason": None if correct else "values", "tool_calls": calls, "llm_calls": calls + 1,
            "stop_reason": reason, "tool_calls_by_name": {"search": calls} if calls else {},
        }
        for calls, correct, reason in [
            (0, True, "submitted"), (2, False, "max_steps"), (3, True, "submitted"),
            (5, False, None), (6, True, "submitted"),
        ]
    ]
    summary = metrics.compute_metrics(rows, {}, system_type="llm_mcp")["overall"]
    assert summary["tool_calls"] == {"mean": 3.2, "p50": 3, "p90": 5.6}
    assert summary["llm_calls"] == {"mean": 4.2, "p50": 4, "p90": 6.6}
    assert summary["tool_calls_by_name"] == {"search": {"total": 16, "item_share": 0.8}}
    assert summary["max_steps_hit_rate"] == 0.25
    assert summary["ex_by_tool_calls"] == {
        "0": {"scored": 1, "ex": 1}, "1–2": {"scored": 1, "ex": 0},
        "3–5": {"scored": 2, "ex": 0.5}, "6+": {"scored": 1, "ex": 1},
    }
    assert summary["benchmark_index_ci_95"] == [value * 100 for value in summary["ex_ci_95"]]
    assert metrics.compute_metrics([rows[3]], {}, system_type="llm_mcp")["overall"]["max_steps_hit_rate"] is None

    baseline = metrics.compute_metrics(rows, {}, system_type="llm_only")["overall"]
    for field in ("tool_calls", "tool_calls_mean", "tool_calls_by_name", "max_steps_hit_rate", "ex_by_tool_calls"):
        assert baseline[field] is None
    assert baseline["llm_calls"]["mean"] == 4.2
