import json
from pathlib import Path

import pytest

from nl2sql_bench.config import ConfigError, load_config
from nl2sql_bench.pipeline.evaluate import evaluate
from nl2sql_bench.scoring.ves import ves_reward
from nl2sql_bench.types import ExecResult


@pytest.mark.parametrize(("ratio", "reward"), [
    (2, 1.25), (1.999, 1), (1, 1), (0.999, 0.75), (0.5, 0.75),
    (0.499, 0.5), (0.25, 0.5), (0.249, 0.25),
])
def test_ves_reward_boundaries(ratio: float, reward: float) -> None:
    assert ves_reward(ratio) == reward


@pytest.mark.parametrize(("mode", "clock", "reward"), [
    ("server", "server", 1.25), ("mixed", "client", 0.75), ("zero", "server", 1.25),
    ("timeout", None, 0), ("disabled", None, None),
])
def test_evaluation_ves_timing(
    tmp_path: Path, mode: str, clock: str | None, reward: float | None,
) -> None:
    dataset = tmp_path / "golden.jsonl"
    dataset.write_text(
        '{"id":"q1","question":"One?","gold_sql":"SELECT 1","db_host":"a","difficulty":"easy"}\n'
        '{"id":"q2","question":"One again?","gold_sql":"SELECT 1","db_host":"a","difficulty":"easy"}\n',
        encoding="utf-8",
    )
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        f"dataset: {{path: {dataset}}}\nscoring: {{ves: {{enabled: {str(mode != 'disabled').lower()}}}}}\n"
        "concurrency: 1\n", encoding="utf-8",
    )
    run = tmp_path / "fixture"
    run.mkdir()
    (run / "predictions.jsonl").write_text(
        '{"id":"q1","pred_sql":"SELECT 1 AS n"}\n{"id":"q2","pred_sql":"SELECT 2"}\n',
        encoding="utf-8",
    )
    calls: list[tuple[str, str]] = []

    class Executor:
        def execute(self, host: str, sql: str) -> ExecResult:
            calls.append(("score", sql))
            return ExecResult(True, ("n",), [(2 if sql == "SELECT 2" else 1,)])

        def execute_timed(self, host: str, sql: str) -> ExecResult:
            index = sum(phase == "timing" for phase, _ in calls)
            calls.append(("timing", sql))
            if mode == "timeout" and index == 1:
                return ExecResult(False, error_type="timeout")
            server_ms = [18, 8, 8, 9, 20, 5][index]
            if mode == "mixed" and index == 4:
                server_ms = None
            elif mode == "zero" and index % 2:
                server_ms = 0
            return ExecResult(True, ms=[5, 10, 9, 11, 8, 12][index], server_ms=server_ms)

    summary = evaluate(load_config(config_path), run, Executor())
    correct, wrong = map(json.loads, (run / "results.jsonl").read_text().splitlines())
    assert correct["ex"] and not wrong["ex"]
    timings = [sql for phase, sql in calls if phase == "timing"]
    if reward is None:
        assert not timings
        assert "ves" not in correct and "r_ves" not in summary["metrics"]["overall"]
        assert "| R-VES | – |" in (run / "report.md").read_text()
        return
    assert timings == ["SELECT 1", "SELECT 1 AS n"] * (1 if mode == "timeout" else 3)
    assert wrong["ves"]["reward"] == 0
    assert correct["ves"]["reward"] == reward
    assert correct["ves"]["clock"] == correct["ves_clock"] == clock
    if mode == "timeout":
        assert correct["ves"]["reason"] == "pred: timeout"
    else:
        assert correct["ves"]["gold_ms"] == (18 if clock == "server" else 8)
        assert correct["ves"]["pred_ms"] == (0 if mode == "zero" else 8 if clock == "server" else 11)
    for metrics in [summary["metrics"]["overall"], summary["metrics"]["by_difficulty"]["easy"],
                    summary["metrics"]["by_db_host"]["a"]]:
        assert metrics["r_ves"] == 50 * reward


@pytest.mark.parametrize("ves", ["{repeats: 0}", "{repeats: 11}", "{repeats: true}", "{enabled: 1}", "[]"])
def test_ves_rejects_invalid_config(tmp_path: Path, ves: str) -> None:
    config = tmp_path / "config.yaml"
    config.write_text(f"dataset: {{path: golden.jsonl}}\nscoring: {{ves: {ves}}}\n")
    with pytest.raises(ConfigError):
        load_config(config)
