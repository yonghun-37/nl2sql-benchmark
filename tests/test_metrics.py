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
