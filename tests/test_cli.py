from pathlib import Path

import pytest

from nl2sql_bench.cli import main


def test_validate_reports_counts_and_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    Path("config.yaml").write_text("dataset: {path: golden.jsonl}\n", encoding="utf-8")
    row = (
        '{"question":"How many?","gold_sql":"SELECT 1","db_host":"192.0.2.1","difficulty":"easy"}\n'
    )
    dataset = Path("golden.jsonl")
    dataset.write_text(row, encoding="utf-8")
    args = ["validate", "--config", "config.yaml"]

    assert main(args) == 0
    stdout, stderr = capsys.readouterr()
    assert stdout.splitlines() == [
        "Valid items: 1", "By difficulty", "  easy: 1", "By db_host", "  192.0.2.1: 1", "Errors: 0"
    ]
    assert stderr == ""

    dataset.write_text(row + "not-json\n", encoding="utf-8")
    assert main(args) == 1
    stdout, stderr = capsys.readouterr()
    assert "Errors: 1" in stdout
    assert "line 2: invalid JSON" in stderr


@pytest.mark.parametrize(
    "args",
    [
        ["generate", "--config", "c.yaml", "--system", "sample", "--limit", "2", "--ids", "q1,q2"],
        ["evaluate", "--config", "c.yaml", "--run", "runs/sample"],
        ["run", "--config", "c.yaml", "--system", "sample"],
        ["report", "--runs", "runs/one", "runs/two", "--out", "reports/dashboard.html"],
        ["export", "--runs", "runs/sample", "--format", "jsonl", "--out", "reports/raw.jsonl"],
    ],
)
def test_unimplemented_commands(args: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    assert main(args) == 2
    assert capsys.readouterr().out == "not implemented yet\n"
