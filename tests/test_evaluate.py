import hashlib
import json
from collections import Counter
from pathlib import Path
from threading import Barrier, Lock

import pytest

from nl2sql_bench.config import load_config
from nl2sql_bench.pipeline.evaluate import EvaluationError, evaluate
from nl2sql_bench.types import ExecResult
from tests.fakes import FakeExecutor


def test_evaluate_writes_results_and_exact_metrics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    dataset = Path("golden.jsonl")
    dataset.write_text(
        '{"id":"q1","question":"One?","gold_sql":"SELECT 1 AS one","db_host":"a","difficulty":"easy"}\n'
        '{"id":"q2","question":"One again?","gold_sql":"SELECT 1 AS one","db_host":"a","difficulty":"easy"}\n'
        '{"id":"q3","question":"Ten?","gold_sql":"SELECT 1 AS one","db_host":"b","difficulty":"hard"}\n'
        '{"id":"q4","question":"Three?","gold_sql":"SELECT 3","db_host":"b","difficulty":"medium"}\n'
        '{"id":"q5","question":"Unavailable?","gold_sql":"SELECT missing","db_host":"b","difficulty":"hard"}\n'
        '{"id":"q6","question":"Six?","gold_sql":"SELECT 6","db_host":"a","difficulty":"expert"}\n',
        encoding="utf-8",
    )
    Path("config.yaml").write_text(
        "dataset: {path: golden.jsonl}\n"
        "clickhouse: {default: {password: synthetic-password}}\n"
        "scoring: {difficulty_weights: {medium: 1, hard: 4, easy: 2, unseen: 5}, ves: {enabled: false}}\n"
        "systems:\n"
        "  - name: baseline\n"
        "    type: llm_only\n"
        "    llm: {provider: openai_compat, model: test-model, api_key: synthetic-key}\n"
        "    mcp: {url: 'https://example.invalid', token: synthetic-token}\n"
        "concurrency: 3\n",
        encoding="utf-8",
    )
    run_dir = Path("runs/fixture")
    run_dir.mkdir(parents=True)
    prompt = run_dir / "prompt.md"
    prompt.write_text("Fixture prompt\n", encoding="utf-8")
    (run_dir / "predictions.jsonl").write_text(
        '{"id":"q3","run_id":"recorded-run","system":"baseline","pred_sql":"SELECT 10","status":"ok",'
        '"latency_ms":30,"input_tokens":30,"output_tokens":3,"llm_calls":2,"tool_calls":2}\n'
        '{"id":"q1","run_id":"recorded-run","system":"baseline","pred_sql":"select 1 as n","status":"ok",'
        '"latency_ms":10,"input_tokens":10,"output_tokens":1,"llm_calls":1,"tool_calls":0,'
        '"trace_path":"traces/q1.json","meta":{"prompt_path":"prompt.md"}}\n'
        '{"id":"q2","pred_sql":"SELECT 2","latency_ms":20,'
        '"input_tokens":20,"output_tokens":2,"llm_calls":2,"tool_calls":1}\n'
        '{"id":"q5","pred_sql":"SELECT 5","status":"ok","latency_ms":40,'
        '"input_tokens":40,"output_tokens":4,"llm_calls":1,"tool_calls":0}\n'
        '{"id":"q6","pred_sql":"SELECT 6","status":"timeout","error":"generation timed out",'
        '"latency_ms":50,"input_tokens":50,"output_tokens":5,"llm_calls":0,"tool_calls":0}\n',
        encoding="utf-8",
    )

    def row(value: int) -> ExecResult:
        return ExecResult(True, ("value",), ((value,),), ms=2)

    calls: Counter[tuple[str, str]] = Counter()
    lock = Lock()
    simultaneous_hosts = Barrier(2, timeout=5)
    hosts = {
        "a": FakeExecutor({"SELECT 1 AS one": row(1), "select 1 as n": row(1),
                           "SELECT 2": row(2), "SELECT 6": row(6)}),
        "b": FakeExecutor({"SELECT 1 AS one": row(10), "SELECT 10": row(10),
                           "SELECT 3": row(3), "SELECT missing": ExecResult(
                               False, error="unknown column", error_type="pred_error",
                               error_category="unknown_column", error_code=47,
                           ),
                           "SELECT 5": ExecResult(
                               False, error="invalid query", error_type="pred_error",
                               error_category="syntax", error_code=62,
                           )}),
    }

    class RecordingExecutor:
        def effective_modes(self) -> dict[str, str]:
            return {"a": "send", "b": "none", "unused": "send"}

        def execute(self, host: str, sql: str) -> ExecResult:
            with lock:
                calls[host, sql] += 1
            if sql == "SELECT 1 AS one":
                simultaneous_hosts.wait()
            return hosts[host].execute(host, sql)

    config = load_config("config.yaml", env_file=None)
    executor = RecordingExecutor()
    # Re-evaluating the directory starts a fresh gold cache.
    for _ in range(2):
        evaluate(config, run_dir, executor)
    assert calls["a", "SELECT 1 AS one"] == calls["b", "SELECT 1 AS one"] == 2
    assert calls["a", "SELECT 6"] == 2  # Gold only, despite the supplied timed-out prediction.

    rows = [json.loads(line) for line in (run_dir / "results.jsonl").read_text().splitlines()]
    assert [result["id"] for result in rows] == ["q1", "q2", "q3", "q4", "q5", "q6"]
    assert [result["mismatch_reason"] for result in rows] == [
        None, "values", None, "no_sql", "gold_error", "timeout",
    ]
    assert rows[0]["trace_path"] == "traces/q1.json"
    assert rows[0]["gold_exec"] == {"ok": True, "rows": 1, "ms": 2, "error": None}
    assert rows[3]["status"] == "no_sql"
    assert rows[4]["gold_exec"]["error"] == "unknown column"
    assert rows[4]["gold_exec"]["error_type"] == "gold_error"
    assert rows[4]["gold_exec"]["error_code"] == 47
    assert rows[4]["pred_exec"]["error_code"] == 62

    raw_summary = (run_dir / "summary.json").read_text(encoding="utf-8")
    assert "synthetic-password" not in raw_summary
    assert "synthetic-key" not in raw_summary
    assert "synthetic-token" not in raw_summary
    summary = json.loads(raw_summary)
    assert summary["error_breakdown"] == {"gold": {"unknown_column": 1}, "pred": {"syntax": 1}}
    run_meta = json.loads((run_dir / "run_meta.json").read_text())
    assert run_meta["clickhouse_settings_modes"] == {"a": "send", "b": "none"}
    meta = summary["meta"]
    assert (meta["run_id"], meta["system"], meta["model"]) == ("recorded-run", "baseline", "test-model")
    assert meta["config"]["clickhouse"]["default"]["password"] == "***"
    assert meta["difficulty_order"] == ["medium", "hard", "easy", "unseen"]
    assert meta["dataset_hash"] == hashlib.sha256(dataset.read_bytes()).hexdigest()
    assert meta["prompt_hash"] == hashlib.sha256(prompt.read_bytes()).hexdigest()
    assert meta["started_at"] <= meta["finished_at"]
    assert {"nl2sql_bench", "clickhouse-connect", "sqlglot", "PyYAML"} <= meta["package_versions"].keys()
    assert "git_commit" in meta

    metrics = summary["metrics"]
    overall = metrics["overall"]
    assert overall["ex_ci_95"] == pytest.approx([0.11762077423264783, 0.769275718723987])
    expected = {
        "items": 6, "scored": 5, "gold_errors": 1, "gold_missing": 0, "ex": 0.4,
        "valid_sql_rate": 3 / 6, "em_norm": 1 / 6,
        "latency_ms": {"p50": 30, "p90": 46, "mean": 30},
        "input_tokens": {"sum": 150, "mean": 25}, "output_tokens": {"sum": 15, "mean": 2.5},
        "total_tokens": {"sum": 165, "mean": 27.5}, "llm_calls_mean": 1.2, "tool_calls_mean": None,
        "mismatch_reasons": {"gold_error": 1, "no_sql": 1, "timeout": 1, "values": 1},
        "benchmark_index": 62.5,
    }
    assert {key: overall[key] for key in expected} == expected
    assert {key: group["ex"] for key, group in metrics["by_difficulty"].items()} == {
        "easy": 0.5, "expert": 0, "hard": 1, "medium": 0,
    }
    assert list(metrics["by_difficulty"]) == ["medium", "hard", "easy", "expert"]
    assert metrics["by_db_host"]["a"]["ex"] == 1 / 3
    assert metrics["by_db_host"]["b"]["benchmark_index"] == 80


@pytest.mark.parametrize(
    ("mode", "gold_sql", "reason"),
    [
        ("auto", "SELECT x FROM t ORDER BY x", "order"),
        ("auto", "SELECT x FROM t", None),
        ("always", "SELECT x FROM t", "order"),
        ("never", "SELECT x FROM t ORDER BY x", None),
    ],
)
def test_evaluate_respects_strict_order(
    tmp_path: Path, mode: str, gold_sql: str, reason: str | None
) -> None:
    dataset = tmp_path / "golden.jsonl"
    dataset.write_text(json.dumps({
        "question": "Order?", "gold_sql": gold_sql, "db_host": "a", "difficulty": "easy",
    }) + "\n")
    config_file = tmp_path / "config.yaml"
    config_file.write_text(f"dataset: {{path: {dataset}}}\nscoring: {{strict_order: {mode}}}\n")
    (tmp_path / "predictions.jsonl").write_text('{"id":"q0001","pred_sql":"SELECT x FROM t2"}\n')
    evaluate(load_config(config_file, env_file=None), tmp_path, FakeExecutor({
        gold_sql: ExecResult(True, ("x",), ((1,), (2,))),
        "SELECT x FROM t2": ExecResult(True, ("x",), ((2,), (1,))),
    }))
    row = json.loads((tmp_path / "results.jsonl").read_text())
    assert row["mismatch_reason"] == reason
    assert row["ex"] is (reason is None)


def test_duplicate_prediction_fails_before_publishing(tmp_path: Path) -> None:
    dataset = tmp_path / "golden.jsonl"
    dataset.touch()
    config_file = tmp_path / "config.yaml"
    config_file.write_text(f"dataset: {{path: {dataset}}}\n")
    (tmp_path / "predictions.jsonl").write_text('{"id":"q1"}\n{"id":"q1"}\n')
    with pytest.raises(EvaluationError, match=r"predictions.jsonl line 2.*duplicate id"):
        evaluate(load_config(config_file, env_file=None), tmp_path, FakeExecutor({}))
    assert not (tmp_path / "results.jsonl").exists()
    assert not (tmp_path / "summary.json").exists()


def test_failed_summary_write_preserves_previous_results(tmp_path: Path) -> None:
    dataset = tmp_path / "golden.jsonl"
    dataset.touch()
    config_file = tmp_path / "config.yaml"
    config_file.write_text(f"dataset: {{path: {dataset}}}\n")
    (tmp_path / "predictions.jsonl").touch()
    results = tmp_path / "results.jsonl"
    results.write_text('{"id":"previous"}\n')
    (tmp_path / "summary.json").mkdir()

    with pytest.raises(OSError):
        evaluate(load_config(config_file, env_file=None), tmp_path, FakeExecutor({}))
    assert results.read_text() == '{"id":"previous"}\n'
