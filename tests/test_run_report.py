import csv
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from nl2sql_bench.cli import main
from nl2sql_bench.config import load_config
from nl2sql_bench.pipeline.evaluate import evaluate
from nl2sql_bench.report.ledger import LEDGER_NAME, append_ledger, read_ledger
from nl2sql_bench.types import ExecResult
from tests.fakes import FakeExecutor


@pytest.fixture
def evaluation(tmp_path: Path) -> tuple[Path, Path]:
    dataset = tmp_path / "golden.jsonl"
    dataset.write_text(json.dumps({
        "id": "q1", "question": "<script>synthetic question</script>", "gold_sql": "SELECT 1",
        "db_host": "fixture", "difficulty": "hard",
    }) + "\n", encoding="utf-8")
    config = tmp_path / "config.yaml"
    config.write_text(f"dataset: {{path: {dataset}}}\n", encoding="utf-8")
    run = tmp_path / "runs" / "example"
    run.mkdir(parents=True)
    (run / "predictions.jsonl").write_text(
        '{"id":"q1","pred_sql":"SELECT 2","latency_ms":340,"tool_calls":1,"llm_calls":2}\n',
    )
    return config, run


def test_evaluation_writes_reports_and_records_reevaluation(
    evaluation: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    config, run = evaluation
    executor = FakeExecutor({"SELECT 1": ExecResult(True, ("n",), [(1,)]),
                             "SELECT 2": ExecResult(True, ("n",), [(2,)])})
    for _ in range(2):
        evaluate(load_config(config), run, executor)
    html = (run / "report.html").read_text(encoding="utf-8")
    markdown = (run / "report.md").read_text(encoding="utf-8")
    assert "prefers-color-scheme" in html
    assert "&lt;script&gt;synthetic question&lt;/script&gt;" in html
    assert "SELECT 1" in html and "SELECT 2" in html and "values" in html
    assert "synthetic question" not in markdown and "SELECT 1" not in markdown
    assert "| R-VES | 0.0 |" in markdown
    assert "fixture" in markdown and "hard" in markdown
    ledger = run.parent / LEDGER_NAME
    original, repeated = map(json.loads, ledger.read_text().splitlines())
    assert not original.get("reeval")
    assert repeated["reeval"] is True
    assert repeated["run_id"] == "example" and repeated["r_ves"] == 0
    assert read_ledger(ledger) == [repeated]

    monkeypatch.chdir(run.parent.parent)
    assert main(["ledger"]) == 0
    assert capsys.readouterr().out.count("example") == 1
    out = run.parent / "snapshot.csv"
    assert main(["ledger", "--csv", str(out)]) == 0
    with out.open(encoding="utf-8", newline="") as file:
        assert list(csv.DictReader(file))[0]["latency_p50_ms"] == "340.0"

    summary = json.loads((run / "summary.json").read_text())
    del summary["metrics"]["overall"]["r_ves"]
    (run / "summary.json").write_text(json.dumps(summary))
    assert main(["report-run", str(run)]) == 0
    assert "| R-VES | – |" in (run / "report.md").read_text()
    assert read_ledger(ledger) == [repeated]


def test_report_failure_preserves_evaluation_and_ledger(
    evaluation: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    config, run = evaluation

    def fail(*args: object, **kwargs: object) -> None:
        raise OSError("sensitive underlying detail")

    monkeypatch.setattr("nl2sql_bench.pipeline.evaluate.build_run_reports", fail)
    summary = evaluate(load_config(config), run, FakeExecutor({
        "SELECT 1": ExecResult(True, ("n",), [(1,)]),
        "SELECT 2": ExecResult(True, ("n",), [(1,)]),
    }))
    assert summary["metrics"]["overall"]["ex"] == 1
    assert json.loads((run / "summary.json").read_text())["report_warning"]
    assert read_ledger(run.parent / LEDGER_NAME)[0]["run_id"] == "example"
    assert "sensitive underlying detail" not in caplog.text
    assert "report" in caplog.text


def test_ledger_concurrent_appends_and_latest_line(tmp_path: Path) -> None:
    path = tmp_path / LEDGER_NAME

    def write(index: int) -> None:
        append_ledger(path, {
            "run_id": f"s{index}", "finished_at": f"2025-01-01T00:00:{index:02d}+00:00",
            "system": "모델" * 4000,
        })

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(write, range(24)))
    append_ledger(path, {"run_id": "s0", "finished_at": "2025-02-02T00:00:00+00:00", "reeval": True})
    assert len(path.read_text(encoding="utf-8").splitlines()) == 25
    latest = read_ledger(path)
    assert [row["run_id"] for row in latest] == ["s0", *[f"s{i}" for i in range(23, 0, -1)]]
    assert latest[0]["reeval"] is True and len(latest[1]["system"]) == 8000


def test_regenerated_legacy_report_masks_secret_values_and_labels(tmp_path: Path) -> None:
    from tests.test_report import write_run

    secret = "fixture-secret-in-legacy-data"
    directory = write_run(
        tmp_path / "legacy",
        [{
            "id": "q01", "question": f"question {secret}", "gold_sql": f"SELECT '{secret}'", "ex": False,
            "pred_sql": f"SELECT '{secret}'", "mismatch_reason": "values", "valid_sql": True, "em_norm": False,
            "difficulty": "easy", "db_host": secret, "tool_calls": 1, "tool_calls_by_name": {secret: 1},
        }],
        {"system": "legacy", "dataset_path": f"{secret}.jsonl"},
        {"system_config": {"type": "llm_mcp", "llm": {"api_key": secret}}},
    )
    assert main(["report-run", str(directory)]) == 0
    for name in ("report.html", "report.md"):
        content = (directory / name).read_text()
        assert secret not in content
        assert ("SELECT" in content) == (name == "report.html")
