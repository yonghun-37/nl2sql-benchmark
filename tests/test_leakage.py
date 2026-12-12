import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from nl2sql_bench.cli import main
from nl2sql_bench.config import Config, DatasetConfig, ScoringConfig, VESConfig
from nl2sql_bench.leakage import normalize_sql, read_hits, scan_run, scan_traces
from nl2sql_bench.pipeline.evaluate import evaluate
from nl2sql_bench.types import ExecResult, GoldenItem
from nl2sql_bench.web.app import create_app
from tests.fakes import FakeExecutor

_GOLD = 'SELECT "purchase_total" /* note */ FROM `demo_orders_archive`;'
_NON_TOOL = "SELECT very_long_unrelated_column FROM another_synthetic_table"
_TOOL_TEXT = "Saved query: SELECT  Purchase_Total\n\t FROM demo_orders_archive;"


def item(qid: str, sql: str) -> GoldenItem:
    return GoldenItem(qid, f"Question {qid}", sql, "demo.test", "easy", {})


def trace(run_dir: Path, tool_name: str = "search_metadata") -> None:
    traces = run_dir / "traces"
    traces.mkdir(parents=True)
    (traces / "solver.json").write_text(json.dumps({"id": "solver", "truncated": True, "messages": [
        {"role": "assistant", "content": _NON_TOOL, "tool_calls": [{"id": "t1", "name": tool_name}]},
        {"role": "tool", "tool_call_id": "t1", "content": json.dumps({"description": _TOOL_TEXT})},
        {"role": "tool", "tool_call_id": "t1", "content": "Saved query: SELECT 1"},
        {"role": "user", "content": _NON_TOOL},
    ]}))


def test_scan_finds_only_long_gold_sql_in_tool_results(tmp_path: Path) -> None:
    trace(tmp_path)
    items = [item("gold", _GOLD), item("short", "SELECT 1"), item("user-content", _NON_TOOL)]
    hit, = scan_run(tmp_path, items)
    assert hit.trace_item_id == "solver" and hit.gold_item_id == "gold"
    assert hit.tool_name == "search_metadata"
    assert len(hit.snippet) <= 160 and "purchase_total" in hit.snippet
    assert normalize_sql("SELECT 'a--b', `C` -- line comment\n FROM D;") == "select 'a--b', c from d"
    scan = scan_traces(tmp_path, items)
    assert scan.summary() == {"checked_traces": 1, "hits": 1, "truncated_traces": 1}


def test_scan_finds_gold_sql_in_llm_only_run_sql_result(tmp_path: Path) -> None:
    trace(tmp_path, "run_sql")
    scan = scan_traces(tmp_path, [item("gold", _GOLD)], system_type="llm_only")
    assert scan.summary() == {"checked_traces": 1, "hits": 1, "truncated_traces": 1}
    assert scan.hits[0].tool_name == "run_sql"


def test_leakage_is_published_for_all_gold_items(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    dataset = tmp_path / "golden.jsonl"
    dataset.write_text("".join(json.dumps({"id": qid, "question": qid, "gold_sql": sql,
                                           "db_host": "demo.test", "difficulty": "easy"}) + "\n"
                               for qid, sql in [("solver", "SELECT 1"), ("gold", _GOLD)]))
    run_dir = tmp_path / "runs/leak"
    trace(run_dir)
    (run_dir / "run_meta.json").write_text(json.dumps({"system_config": {"type": "llm_mcp"},
                                                         "filters": {"ids": ["solver"]}}))
    (run_dir / "predictions.jsonl").write_text('{"id":"solver","pred_sql":"SELECT 1","status":"ok"}\n')
    config = Config(dataset=DatasetConfig(str(dataset)), scoring=ScoringConfig(ves=VESConfig(enabled=False)))
    summary = evaluate(config, run_dir, FakeExecutor({"SELECT 1": ExecResult(True, ("n",), ((1,),))}))
    assert summary["metrics"]["overall"]["ex"] == 1
    assert summary["leakage"] == {"checked_traces": 1, "hits": 1, "truncated_traces": 1}
    hit, = read_hits(run_dir)
    assert hit.gold_item_id == "gold"
    for name in ("report.html", "report.md"):
        report = (run_dir / name).read_text()
        assert "정답 SQL이 발견됐습니다 (문항 1개)" in report
        assert "잘린 트레이스 1개" in report
    yaml = tmp_path / "config.yaml"
    yaml.write_text(f"dataset: {{path: {dataset}}}\n")
    with TestClient(create_app(None, run_dir.parent, settings_path=tmp_path / "empty.json")) as client:
        response = client.get("/api/runs/leak?sheet=true")
        assert response.status_code == 200
        assert response.json()["leakage_hits"][0]["gold_item_id"] == "gold"
    assert main(["leak-scan", str(run_dir), "--config", str(yaml), "--settings", str(tmp_path / "empty.json")]) == 0
    out = capsys.readouterr().out
    assert "정답 SQL 일치 1건" in out and "잘린 트레이스 1개" in out
    assert json.loads(out.splitlines()[1])["gold_item_id"] == "gold"
