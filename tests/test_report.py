import csv
import json
from collections.abc import Iterator
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import pytest
from openpyxl import load_workbook

from nl2sql_bench.cli import main
from nl2sql_bench.scoring.metrics import compute_metrics


def write_run(
    directory: Path, results: list[dict[str, Any]], meta: dict[str, Any],
    run_meta: dict[str, Any] | None = None,
) -> Path:
    directory.mkdir()
    (directory / "results.jsonl").write_text(
        "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in results), encoding="utf-8",
    )
    summary = {"meta": meta, "metrics": compute_metrics(results, {"hard": 3})}
    (directory / "summary.json").write_text(json.dumps(summary), encoding="utf-8")
    if run_meta is not None:
        (directory / "run_meta.json").write_text(json.dumps(run_meta), encoding="utf-8")
    return directory


@pytest.fixture
def runs(tmp_path: Path) -> tuple[Path, Path]:
    row = {
        "id": "q01", "question": "<!--<script>질문</ScRiPt>", "difficulty": "easy", "db_host": "db1",
        "gold_sql": "SELECT\n    '가나다, abc'\n", "pred_sql": "SELECT 2\n", "valid_sql": True,
        "gold_exec": {"rows": 1, "ok": True, "error": None}, "em_norm": False, "latency_ms": 125,
        "ex": True, "mismatch_reason": None, "input_tokens": 70, "output_tokens": 30, "llm_calls": 2,
        "tool_calls": 1, "tool_calls_by_name": {"search": 1}, "trace_path": "traces/q01.json",
        "tags": ["one", "둘"], "@header": "=1+1", "plus": "+문자열", "minus": "-문자열",
        "at_sign": "@문자열", "negative_number": -3,
    }
    first = write_run(
        tmp_path / "first", [row, {**row, "id": "q02", "difficulty": "hard", "ex": False,
                                "db_host": "db2", "mismatch_reason": "gold_error"}],
        {"run_id": "run-a", "system": "agent", "started_at": "2025-01-02T03:04:05+00:00",
         "config": {"password": "fixture-private-value"}},
        {"system": "older-name", "prompt_hash": "abc123",
         "system_config": {"type": "llm_only", "llm": {"api_key": "fixture-private-key", "temperature": 0}}},
    )
    second = write_run(
        tmp_path / "second", [{**row, "ex": False, "mismatch_reason": "values",
                               "pred_exec": {"error": "execution details"}, "error": "generation details"},
                              {**row, "id": "q03", "ex": True, "mismatch_reason": None}],
        {"run_id": "run-b", "system": "agent"},
    )
    return first, second


def export(runs: tuple[Path, ...], fmt: str, path: Path) -> int:
    return main(["export", "--runs", *map(str, runs), "--format", fmt, "--out", str(path)])


def read_csv(path: Path) -> list[dict[str, str]]:
    with path.open(encoding="utf-8", newline="") as source:
        return list(csv.DictReader(source))


def records(rows: Iterator[tuple[Any, ...]]) -> list[dict[str, Any]]:
    header = next(rows)
    return [dict(zip(header, values, strict=True)) for values in rows]


def test_export_jsonl_preserves_sql_and_types(runs: tuple[Path, Path], tmp_path: Path) -> None:
    dest = tmp_path / "raw" / "benchmark.jsonl"
    assert export(runs, "jsonl", dest) == 0
    rows = [json.loads(line) for line in dest.read_text(encoding="utf-8").splitlines()]
    assert [(row["run_id"], row["id"]) for row in rows] == [
        ("run-a", "q01"), ("run-a", "q02"), ("run-b", "q01"), ("run-b", "q03"),
    ]
    assert rows[0]["gold_sql"] == "SELECT\n    '가나다, abc'\n"
    assert rows[0]["gold_exec.ok"] is True
    assert rows[0]["gold_exec.error"] is None
    assert rows[0]["tags"] == ["one", "둘"]
    assert rows[0]["@header"] == "=1+1"


def test_export_csv_round_trip_and_formula_guard(runs: tuple[Path, Path], tmp_path: Path) -> None:
    dest = tmp_path / "out" / "benchmark.csv"
    assert export(runs, "csv", dest) == 0
    rows = read_csv(dest.with_name("benchmark_results.csv"))
    assert len(rows) == 4
    row = rows[0]
    assert row["gold_sql"] == "SELECT\n    '가나다, abc'\n"
    assert row["gold_exec.rows"] == "1"
    assert json.loads(row["tags"]) == ["one", "둘"]
    assert [row[key] for key in ("'@header", "plus", "minus", "at_sign", "negative_number")] == [
        "'=1+1", "'+문자열", "'-문자열", "'@문자열", "-3",
    ]
    summary = read_csv(dest.with_name("benchmark_summary.csv"))
    assert [(row["run_id"], row["system"], row["ex"]) for row in summary] == [
        ("run-a", "agent", "1.0"), ("run-b", "agent", "0.5"),
    ]
    assert summary[0]["prompt_hash"] == "abc123"
    assert summary[0]["latency_ms.p90"] == "125.0"


def test_export_xlsx_round_trip_and_wide_matrix(runs: tuple[Path, Path], tmp_path: Path) -> None:
    dest = tmp_path / "benchmark.xlsx"
    assert export(runs, "xlsx", dest) == 0
    workbook = load_workbook(dest, read_only=True)
    try:
        assert workbook.sheetnames == ["summary", "by_difficulty", "results", "wide"]
        summary = records(workbook["summary"].values)
        assert summary[0]["benchmark_index"] == 100
        assert json.loads(summary[0]["ex_ci_95"])[1] == 1
        assert summary[0]["total_tokens.mean"] == 100
        assert [(row["run_id"], row["difficulty"], row["ex"]) for row in
                records(workbook["by_difficulty"].values)] == [
            ("run-a", "easy", 1), ("run-a", "hard", None), ("run-b", "easy", 0.5),
        ]
        result = records(workbook["results"].values)[0]
        assert result["gold_sql"] == "SELECT\n    '가나다, abc'\n"
        assert result["gold_exec.ok"] is True
        assert [result[key] for key in ("'@header", "plus", "minus", "at_sign", "negative_number")] == [
            "'=1+1", "'+문자열", "'-문자열", "'@문자열", -3,
        ]
        assert all(cell.data_type != "f" for row in workbook["results"].rows for cell in row)
        assert list(workbook["wide"].values) == [
            ("id", "question", "db_host", "agent [run-a]", "agent [run-b]"),
            ("q01", result["question"], "db1", True, False),
            ("q02", result["question"], "db2", None, None),
            ("q03", result["question"], "db1", None, True),
        ]
    finally:
        workbook.close()


def test_export_xlsx_preserves_sql_past_excel_cell_limit(runs: tuple[Path, Path], tmp_path: Path) -> None:
    row = json.loads((runs[0] / "results.jsonl").read_text().splitlines()[0])
    sql = "SELECT 'a\rb\r\n" + "가" * 32750 + "😀" * 3000 + "'"
    row.update({"gold_sql": sql, "pred_sql": "=1+1" * 10000, "status": "#N/A"})
    (runs[0] / "results.jsonl").write_text(json.dumps(row) + "\n", encoding="utf-8")
    dest = tmp_path / "large.xlsx"
    assert export(runs, "xlsx", dest) == 0
    workbook = load_workbook(dest, read_only=True)
    try:
        result = records(workbook["results"].values)[0]
        assert result["gold_sql"] + result["gold_sql [2]"] == sql
        assert result["pred_sql"] + result["pred_sql [2]"].removeprefix("'") == "'" + row["pred_sql"]
        assert result["status"] == "#N/A"
    finally:
        workbook.close()


class ScriptParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.scripts: list[dict[str, str | None]] = []
        self.assets: list[str] = []
        self.data = ""
        self.in_data = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = dict(attrs)
        if tag == "script":
            self.scripts.append(values)
            self.in_data = values.get("type") == "application/json"
        for key in ("src", "href"):
            if values.get(key):
                self.assets.append(values[key] or "")

    def handle_endtag(self, tag: str) -> None:
        if tag == "script":
            self.in_data = False

    def handle_data(self, data: str) -> None:
        if self.in_data:
            self.data += data


def test_report_uses_inline_data_with_no_external_assets(runs: tuple[Path, Path], tmp_path: Path) -> None:
    dest = tmp_path / "reports" / "dashboard.html"
    assert main(["report", "--runs", *map(str, runs), "--out", str(dest)]) == 0
    html = dest.read_text(encoding="utf-8")
    assert "리더보드" in html
    assert "문항 매트릭스" in html
    assert "http://" not in html and "https://" not in html
    assert "fixture-private-value" not in html
    assert "fixture-private-key" not in html
    parser = ScriptParser()
    parser.feed(html)
    assert len(parser.scripts) == 2
    assert not parser.assets
    assert "</script" not in parser.data.lower()
    data = json.loads(parser.data)
    assert [run["label"] for run in data["runs"]] == ["agent [run-a]", "agent [run-b]"]
    assert data["runs"][0]["prompt_hash"] == "abc123"
    assert data["runs"][0]["system_config"]["llm"] == {"api_key": "***", "temperature": 0}
    assert data["runs"][0]["results"][0]["question"] == "<!--<script>질문</ScRiPt>"
    assert data["runs"][0]["results"][0]["tool_calls_by_name"] == {"search": 1}


def test_difficulty_order_in_xlsx_and_dashboard(tmp_path: Path) -> None:
    def rows(*names: str) -> list[dict[str, Any]]:
        return [
            {"id": name, "difficulty": name, "db_host": "db1", "ex": True,
             "valid_sql": True, "em_norm": True, "mismatch_reason": None}
            for name in names
        ]

    runs = (
        write_run(tmp_path / "first", rows("zeta", "2", "easy", "alpha", "hard", "10"),
                  {"difficulty_order": ["hard", "10", "2", "easy", "unused"]}),
        write_run(tmp_path / "second", rows("hard", "medium", "easy"),
                  {"config": {"scoring": {"difficulty_weights": {"easy": 1, "medium": 2, "hard": 3}}}}),
        write_run(tmp_path / "third", rows("zeta", "beta"), {}),
    )

    report = tmp_path / "dashboard.html"
    assert main(["report", "--runs", *map(str, runs), "--out", str(report)]) == 0
    parser = ScriptParser()
    parser.feed(report.read_text(encoding="utf-8"))
    assert json.loads(parser.data)["difficulties"] == [
        "hard", "10", "2", "easy", "medium", "alpha", "beta", "zeta",
    ]

    dest = tmp_path / "ordered.xlsx"
    assert export(runs, "xlsx", dest) == 0
    workbook = load_workbook(dest, read_only=True)
    try:
        assert [(row["run_id"], row["difficulty"]) for row in records(workbook["by_difficulty"].values)] == [
            ("first", "hard"), ("first", "10"), ("first", "2"), ("first", "easy"),
            ("first", "alpha"), ("first", "zeta"), ("second", "easy"), ("second", "medium"),
            ("second", "hard"), ("third", "beta"), ("third", "zeta"),
        ]
    finally:
        workbook.close()


def test_invalid_run_reports_location_without_writing_output(
    runs: tuple[Path, Path], tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    (runs[1] / "results.jsonl").write_text("\n{broken row}\n", encoding="utf-8")
    dest = tmp_path / "benchmark.jsonl"
    assert export(runs, "jsonl", dest) == 1
    assert "second/results.jsonl line 2" in capsys.readouterr().err
    assert not dest.exists()


def test_distinct_questions_can_share_an_id_in_the_wide_matrix(tmp_path: Path) -> None:
    first = {"id": "q01", "question": "첫 질문", "difficulty": "easy", "db_host": "db1",
             "ex": False, "mismatch_reason": "values", "valid_sql": True, "em_norm": False}
    runs = (
        write_run(tmp_path / "first", [first], {}),
        write_run(tmp_path / "second", [{**first, "question": "다른 질문", "ex": True, "mismatch_reason": None}], {}),
    )
    dest = tmp_path / "wide.xlsx"
    assert export(runs, "xlsx", dest) == 0
    workbook = load_workbook(dest, read_only=True)
    try:
        assert list(workbook["wide"].values)[1:] == [
            ("q01", "첫 질문", "db1", False, None),
            ("q01", "다른 질문", "db1", None, True),
        ]
    finally:
        workbook.close()

    report = tmp_path / "different-questions.html"
    assert main(["report", "--runs", *map(str, runs), "--out", str(report)]) == 0
    parser = ScriptParser()
    parser.feed(report.read_text(encoding="utf-8"))
    data = json.loads(parser.data)["runs"]
    assert data[0]["results"][0]["question_index"] != data[1]["results"][0]["question_index"]


def test_flatten_keeps_literal_dots_and_named_tool_counts(tmp_path: Path) -> None:
    row = {"id": "q01", "question": "합성 질문", "difficulty": "token", "db_host": "db1",
           "ex": True, "mismatch_reason": None, "valid_sql": True, "em_norm": False,
           "runtime": {"query": 123}, "runtime.query": 456, "tool_calls_by_name": {"token": 2}}
    run = write_run(tmp_path / "run", [row], {})
    dest = tmp_path / "output.jsonl"
    assert main(["export", "--runs", str(run), "--format", "jsonl", "--out", str(dest)]) == 0
    result = json.loads(dest.read_text(encoding="utf-8"))
    assert result["runtime.query"] == 123
    assert result[r"runtime\.query"] == 456
    assert result["tool_calls_by_name.token"] == 2

    report = tmp_path / "dashboard.html"
    assert main(["report", "--runs", str(run), "--out", str(report)]) == 0
    parser = ScriptParser()
    parser.feed(report.read_text(encoding="utf-8"))
    data = json.loads(parser.data)["runs"][0]
    assert data["by_difficulty"] == {"token": 1.0}
    assert data["results"][0]["tool_calls_by_name"] == {"token": 2}


def test_csv_publish_failure_restores_previous_pair(
    runs: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    dest = tmp_path / "export"
    results = tmp_path / "export_results.csv"
    summary = tmp_path / "export_summary.csv"
    results.write_text("old results", encoding="utf-8")
    summary.write_text("old summary", encoding="utf-8")
    replace = Path.replace

    def replace_unless_summary(path: Path, target: Path) -> Path:
        if target == summary:
            raise PermissionError("Summary file is open")
        return replace(path, target)

    monkeypatch.setattr(Path, "replace", replace_unless_summary)
    assert export(runs, "csv", dest) == 1
    assert results.read_text(encoding="utf-8") == "old results"
    assert summary.read_text(encoding="utf-8") == "old summary"
