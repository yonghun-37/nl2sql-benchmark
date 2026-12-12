import json
from dataclasses import asdict
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from nl2sql_bench.cli import main
from nl2sql_bench.report.load import Record
from nl2sql_bench.scoring.paired import paired_compare
from nl2sql_bench.web.app import create_app


def row(qid: str, ex: bool, **overrides: object) -> Record:
    return {"id": qid, "question": f"Question {qid}", "db_host": "demo.test", "difficulty": "easy",
            "ex": ex, **overrides}


def test_paired_research_example() -> None:
    a = {str(i): row(str(i), i < 210) for i in range(300)}
    b = {str(i): row(str(i), i < 189 or 210 <= i < 219) for i in range(300)}
    result = paired_compare(a, b)
    assert (result.n, result.both, result.a_only, result.b_only, result.neither) == (300, 189, 21, 9, 81)
    assert result.ex_a == 0.70 and result.ex_b == 0.66
    assert result.delta == 0.04
    assert result.mcnemar_p == pytest.approx(0.043, abs=0.001)
    assert result.ci_low < result.delta < result.ci_high
    assert paired_compare(a, b, seed=42) == paired_compare(a, b, seed=42)
    assert paired_compare(b, a).delta == -result.delta
    assert result.by_difficulty["easy"]["n"] == 300
    assert "a_only_ids" not in result.by_difficulty["easy"]


def test_paired_alignment_exclusions_and_empty_cases() -> None:
    a = {"agree": row("agree", False), "reused": row("reused", True), "host": row("host", False),
         "bad": row("bad", False, mismatch_reason="gold_error"), "extra": row("extra", False)}
    b = {"agree": row("agree", False), "reused": row("reused", False, question="changed"),
         "host": row("host", True, db_host="other.test"), "bad": row("bad", True)}
    result = paired_compare(a, b)
    assert (result.n, result.neither, result.excluded) == (1, 1, 1)
    assert result.mcnemar_p is None and result.ci_low == result.ci_high == 0
    empty = paired_compare(a, {"bad": b["bad"]})
    assert empty.n == 0 and empty.excluded == 1
    assert empty.ex_a is empty.ex_b is empty.delta is empty.mcnemar_p is empty.ci_low is empty.ci_high is None


def write_run(root: Path, run_id: str, rows: list[Record]) -> Path:
    directory = root / run_id
    directory.mkdir(parents=True)
    (directory / "summary.json").write_text(json.dumps({
        "meta": {"run_id": run_id, "system": run_id}, "metrics": {"overall": {"ex": 0.5}},
    }))
    (directory / "results.jsonl").write_text("".join(json.dumps(record) + "\n" for record in rows))
    return directory


def test_paired_web_and_cli_use_requested_order(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = tmp_path / "runs"
    first = write_run(root, "baseline", [row("flip", True), row("reused", True)])
    second = write_run(root, "candidate", [row("flip", False), row("reused", True, question="Different")])
    write_run(root, "third", [row("flip", True), row("reused", False)])
    with TestClient(create_app(None, root, settings_path=tmp_path / "settings.json")) as client:
        response = client.get("/api/compare?runs=baseline,candidate")
        assert response.status_code == 200
        comparison = response.json()
        assert comparison["question_set_mismatch"]["changed_id_count"] == 1
        assert comparison["question_set_mismatch"]["common_count"] == 1
        assert comparison["paired"]["a_only_ids"] == ["flip"]
        assert comparison["paired"]["delta"] == 1
        multi = client.get("/api/compare?runs=candidate,baseline,third").json()["paired_vs_first"]
        assert [pair["run_id"] for pair in multi] == ["baseline", "third"]
        assert [pair["delta"] for pair in multi] == [-1, -1]
    assert main(["compare", str(first), str(second), "--json", "--seed", "31"]) == 0
    assert json.loads(capsys.readouterr().out) == asdict(
        paired_compare({"flip": row("flip", True)}, {"flip": row("flip", False)}, seed=31)
    )
