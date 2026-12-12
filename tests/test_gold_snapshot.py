import gzip
import json
from datetime import date, datetime, timedelta
from decimal import Decimal
from ipaddress import IPv4Address, IPv6Address
from pathlib import Path
from uuid import UUID
from zoneinfo import ZoneInfo

import pytest

from nl2sql_bench.config import Config, DatasetConfig, ScoringConfig
from nl2sql_bench.pipeline.evaluate import evaluate
from nl2sql_bench.scoring.compare import compare
from nl2sql_bench.types import ExecResult
from tests.fakes import FakeExecutor


class SequentialExecutor:
    def __init__(self, *results: ExecResult) -> None:
        self.results = iter(results)

    def execute(self, host: str, sql: str) -> ExecResult:
        return next(self.results)


@pytest.fixture
def config(tmp_path: Path) -> Config:
    path = tmp_path / "golden.jsonl"
    path.write_text(json.dumps({
        "id": "q1", "question": "Synthetic", "gold_sql": "SELECT 1",
        "db_host": "dummy", "difficulty": "easy",
    }) + "\n")
    return Config(DatasetConfig(str(path)))


def test_codec_preserves_types_and_comparison() -> None:
    from nl2sql_bench.gold.codec import decode_value, encode_value

    values = (
        Decimal("1.10"), date(2026, 12, 11), datetime(2026, 12, 11),
        datetime(2026, 11, 1, 1, 30, tzinfo=ZoneInfo("America/New_York"), fold=1),
        timedelta(seconds=1, microseconds=234), UUID(int=123),
        IPv4Address("192.0.2.1"), IPv6Address("2001:db8::1"), b"\x00\xff",
        [None, float("nan"), float("-inf")], (Decimal("NaN"), float("inf")),
        {(1, 2): [{"$t": "literal", "v": 1}], 4: (True, "a")}, -0.0,
    )
    encoded = encode_value(values)
    restored = decode_value(json.loads(json.dumps(encoded, allow_nan=False)))
    assert [type(value) for value in restored] == [type(value) for value in values]
    assert encode_value(restored) == encoded
    assert restored[3].fold == 1
    columns = tuple(str(i) for i in range(len(values)))
    gold = ExecResult(True, columns, [values, values[::-1]])
    decoded = ExecResult(True, columns, [restored, restored[::-1]])
    for pred in (gold, ExecResult(True, columns, [values[::-1], values]),
                 ExecResult(True, columns, [values, (0, *values[::-1][1:])])):
        for ordered in (True, False):
            assert compare(gold, pred, ordered, ScoringConfig()) == compare(decoded, pred, ordered, ScoringConfig())


def test_snapshot_warnings_verify_and_evaluate(config: Config, tmp_path: Path) -> None:
    from nl2sql_bench.gold.snapshot import create_snapshot, load_current, verify_snapshot

    class ChangingExecutor:
        calls = 0

        def execute(self, host: str, sql: str) -> ExecResult:
            self.calls += 1
            return ExecResult(True, ("x", "y"), [(self.calls, "x")], column_types=("Int64", "String"))

    root = tmp_path / "gold"
    executor = ChangingExecutor()
    manifest = create_snapshot(config, executor, root=root)
    assert executor.calls == 2
    assert manifest["items"][0]["warnings"] == ["nondeterministic"]
    snapshot = load_current(root)
    assert snapshot is not None
    assert next(snapshot.records())["column_types"] == ["Int64", "String"]
    assert verify_snapshot(config, executor, root=root)["changed"][0]["id"] == "q1"

    run = tmp_path / "run"
    run.mkdir()
    (run / "predictions.jsonl").write_text('{"id":"q1","pred_sql":"SELECT 2"}\n')
    pred = ExecResult(True, ("text", "num"), [("x", 1)], column_types=("String", "Int64"))
    summary = evaluate(config, run, FakeExecutor({"SELECT 2": pred}), snapshots_dir=root)
    row = json.loads((run / "results.jsonl").read_text())
    assert row["gold_from"] == "snapshot" and row["ex"]
    assert row["pred_preview"]["columns"] == ["num", "text"]
    assert row["pred_preview"]["column_types"] == ["Int64", "String"]
    assert summary["meta"]["snapshot_items"] == 1
    assert json.loads((run / "run_meta.json").read_text())["snapshot_id"] == manifest["snapshot_id"]

    path = Path(config.dataset.path)
    path.write_text(path.read_text().replace("SELECT 1", "SELECT 3"))
    both = FakeExecutor({"SELECT 3": pred, "SELECT 2": pred})
    summary = evaluate(config, run, both, snapshots_dir=root)
    assert json.loads((run / "results.jsonl").read_text())["gold_from"] == "live"
    assert summary["meta"]["live_items"] == 1
    config.scoring.gold_source = "snapshot"
    summary = evaluate(config, run, FakeExecutor({"SELECT 2": pred}), snapshots_dir=root)
    row = json.loads((run / "results.jsonl").read_text())
    assert row["mismatch_reason"] == "gold_missing"
    assert row["pred_exec"]["ok"] is True
    assert summary["metrics"]["overall"]["ex"] is None
    assert summary["meta"]["missing_items"] == 1


@pytest.mark.parametrize(("sql", "warns"), [
    ("SELECT NOW(), today(), yesterday(), rand64(), generateUUIDv4()", True),
    ("SELECT now64(), randConstant(), generateUUIDv7()", True),
    ("SELECT 'now()', 1 AS now /* rand() */", False),
    ("SELECT test_now(), brand()", False),
    ("SELECT today() FROM (", True),
    ("SELECT 'rand()' FROM ( -- now()\n", False),
])
def test_volatile_sql(sql: str, warns: bool) -> None:
    from nl2sql_bench.gold.snapshot import uses_volatile_functions

    assert uses_volatile_functions(sql) is warns


def test_preview_limits_and_export_opt_in(config: Config, tmp_path: Path) -> None:
    from nl2sql_bench.report.export import export_runs
    from nl2sql_bench.report.load import load_runs

    config.scoring.gold_source = "live"
    run = tmp_path / "run"
    run.mkdir()
    (run / "predictions.jsonl").write_text('{"id":"q1","pred_sql":"SELECT 2"}\n')
    left = ExecResult(True, ("value",), [("a" * 201,)] * 22)
    right = ExecResult(True, ("answer",), [("a" * 200 + "b",)] * 22)
    evaluate(config, run, FakeExecutor({"SELECT 1": left, "SELECT 2": right}))
    row = json.loads((run / "results.jsonl").read_text())
    assert len(row["gold_preview"]["rows"]) == 20
    assert len(row["gold_preview"]["rows"][0][0]) == 200
    assert row["pred_preview"]["differences"][0] == [True]
    runs = load_runs([run])
    for fmt in ("csv", "jsonl", "xlsx"):
        output = tmp_path / f"export.{fmt}"
        for include in (False, True):
            results = export_runs(runs, fmt, output, include_previews=include)[0]
            if fmt == "xlsx":
                from openpyxl import load_workbook

                workbook = load_workbook(results, read_only=True)
                header = next(workbook["results"].values)
                workbook.close()
                assert ("gold_preview.rows" in header) is include
            else:
                assert ("gold_preview.rows" in results.read_text()) is include


def test_judge_preview_uses_execution_order_and_ignores_external_preview(config: Config, tmp_path: Path) -> None:
    from nl2sql_bench.report.export import export_runs
    from nl2sql_bench.report.load import load_runs

    run = tmp_path / "run"
    run.mkdir()
    (run / "predictions.jsonl").write_text(json.dumps({
        "id": "q1", "pred_sql": "SELECT 2", "judge_pred_preview": {"rows": [["injected"]]},
    }) + "\n", encoding="utf-8")
    gold = ExecResult(True, ("key",), [(1,), (2,)])
    predictions = [
        ExecResult(True, ("key",), [(2,), (1,), (3,)]),
        ExecResult(True, ("left", "right"), [(1, 2)]),
    ]
    for pred in predictions:
        evaluate(config, run, FakeExecutor({"SELECT 1": gold, "SELECT 2": pred}))
        row = json.loads((run / "results.jsonl").read_text())
        assert "injected" not in json.dumps(row)
        if row["mismatch_reason"] == "row_count":
            assert row["pred_preview"]["rows"][0] == ["1"]
            assert row["judge_pred_preview"]["rows"][0] == ["2"]
            output, = export_runs(load_runs([run]), "jsonl", tmp_path / "export.jsonl")
            assert "judge_pred_preview" not in output.read_text()
        else:
            assert row["mismatch_reason"] == "column_count"
            assert "judge_pred_preview" not in row


def test_snapshot_row_warnings_limits_and_cancel(config: Config, tmp_path: Path) -> None:
    from nl2sql_bench.gold.snapshot import SnapshotCancelled, create_snapshot, load_current

    dataset = Path(config.dataset.path)
    row = json.loads(dataset.read_text())
    with dataset.open("a") as out:
        for number, sql in enumerate(("SELECT today()", "SELECT 3", "SELECT 4"), start=2):
            out.write(json.dumps({**row, "id": f"q{number}", "gold_sql": sql}) + "\n")
    config.clickhouse.max_result_rows = 10_001
    executor = FakeExecutor({
        "SELECT 1": ExecResult(True, ("n",), [(1,)]),
        "SELECT today()": ExecResult(True, ("n",), []),
        "SELECT 3": ExecResult(True, ("n",), [(1,)] * 10_001),
        "SELECT 4": ExecResult(True, ("n",), [(1,)] * 10_002),
    })
    manifest = create_snapshot(config, executor, root=tmp_path, ids=["q2", "q3", "q4"])
    assert [(row["id"], row["ok"], row["warnings"]) for row in manifest["items"]] == [
        ("q2", True, ["volatile_sql", "zero_rows"]), ("q3", True, ["many_rows"]), ("q4", False, []),
    ]
    with pytest.raises(SnapshotCancelled):
        create_snapshot(config, executor, root=tmp_path, should_cancel=lambda: True)
    current = load_current(tmp_path)
    assert current is not None and current.manifest["snapshot_id"] == manifest["snapshot_id"]
    assert not list(tmp_path.glob(".snapshot-*"))


@pytest.mark.parametrize(("sql", "strict_order", "order_sensitive"), [
    ("SELECT 1", "auto", False),
    ("SELECT * FROM (SELECT 1 ORDER BY 1)", "auto", False),
    ("SELECT 1 ORDER BY 1", "auto", True),
    ("SELECT 1", "always", True),
    ("SELECT 1 ORDER BY 1", "never", False),
])
def test_snapshot_equality_respects_row_order(
    config: Config, tmp_path: Path, sql: str, strict_order: str, order_sensitive: bool,
) -> None:
    from nl2sql_bench.gold.snapshot import create_snapshot, load_current, verify_snapshot

    dataset = Path(config.dataset.path)
    dataset.write_text(dataset.read_text().replace("SELECT 1", sql))
    config.scoring.strict_order = strict_order
    first = ExecResult(True, ("n",), [(1,), (2,), (2,)])
    reordered = ExecResult(True, ("n",), first.rows[::-1])
    manifest = create_snapshot(config, SequentialExecutor(first, reordered), root=tmp_path)
    assert manifest["items"][0]["warnings"] == (["nondeterministic"] if order_sensitive else [])
    report = verify_snapshot(config, FakeExecutor({sql: reordered}), root=tmp_path)
    assert report["changed"] == ([{"id": "q1", "reason": "result_changed"}] if order_sensitive else [])
    snapshot = load_current(tmp_path)
    assert snapshot is not None
    assert next(snapshot.records())["order_sensitive"] is order_sensitive


@pytest.mark.parametrize(("relative_delta", "float_tol", "changed"), [
    (1e-12, 1e-6, False),
    (1e-3, 1e-6, True),
    (1e-12, 0, True),
])
def test_snapshot_equality_uses_float_tolerance(
    config: Config, tmp_path: Path, relative_delta: float, float_tol: float, changed: bool,
) -> None:
    from nl2sql_bench.gold.snapshot import create_snapshot, verify_snapshot

    config.scoring.float_tol = float_tol
    total = 100.25
    first = ExecResult(True, ("total",), [(total,)])
    repeated = ExecResult(True, ("total",), [(total * (1 + relative_delta),)])
    manifest = create_snapshot(config, SequentialExecutor(first, repeated), root=tmp_path)
    assert manifest["items"][0]["warnings"] == (["nondeterministic"] if changed else [])
    report = verify_snapshot(config, FakeExecutor({"SELECT 1": repeated}), root=tmp_path)
    assert report["changed"] == ([{"id": "q1", "reason": "result_changed"}] if changed else [])


@pytest.mark.parametrize("legacy", [False, True])
def test_verify_uses_current_scoring_for_existing_snapshots(config: Config, tmp_path: Path, legacy: bool) -> None:
    from nl2sql_bench.gold.snapshot import create_snapshot, verify_snapshot

    first = ExecResult(True, ("n",), [(1,), (2,)])
    reordered = ExecResult(True, ("n",), first.rows[::-1])
    config.scoring.strict_order = "always"
    manifest = create_snapshot(config, FakeExecutor({"SELECT 1": first}), root=tmp_path)
    if legacy:
        path = tmp_path / manifest["snapshot_id"] / "results.jsonl.gz"
        with gzip.open(path, "rt", encoding="utf-8") as source:
            record = json.loads(source.readline())
        record.pop("order_sensitive", None)
        with gzip.open(path, "wt", encoding="utf-8") as output:
            output.write(json.dumps(record) + "\n")
    config.scoring.strict_order = "auto"
    assert verify_snapshot(config, FakeExecutor({"SELECT 1": reordered}), root=tmp_path)["changed"] == []


def test_hashes_distinguish_order_and_canonicalize_maps(config: Config, tmp_path: Path) -> None:
    from nl2sql_bench.gold.snapshot import create_snapshot, load_current, verify_snapshot

    values = [({"a": Decimal("1.10"), "b": None},), ({"a": Decimal("2.20"), "b": [1]},)]
    first = FakeExecutor({"SELECT 1": ExecResult(True, ("n",), values)})
    create_snapshot(config, first, root=tmp_path)
    snapshot = load_current(tmp_path)
    assert snapshot is not None
    first_hash = next(snapshot.records())["result_hash"]
    reordered = [(dict(reversed(list(value.items()))),) for value, in reversed(values)]
    second = FakeExecutor({"SELECT 1": ExecResult(True, ("n",), reordered)})
    report = verify_snapshot(config, second, root=tmp_path)
    assert report["changed"] == []
    create_snapshot(config, second, root=tmp_path)
    snapshot = load_current(tmp_path)
    assert snapshot is not None
    second_hash = next(snapshot.records())["result_hash"]
    assert first_hash["unordered"] == second_hash["unordered"]
    assert first_hash["ordered"] != second_hash["ordered"]


def test_unordered_preview_aligns_rows_and_columns(config: Config, tmp_path: Path) -> None:
    run = tmp_path / "run"
    run.mkdir()
    (run / "predictions.jsonl").write_text('{"id":"q1","pred_sql":"SELECT 2"}\n')
    gold = ExecResult(True, ("id", "value"), [(1, "a"), (2, "b")])
    pred = ExecResult(True, ("alias", "key"), [("b", 2), ("a", 1)])
    evaluate(config, run, FakeExecutor({"SELECT 1": gold, "SELECT 2": pred}), snapshots_dir=tmp_path / "gold")
    result = json.loads((run / "results.jsonl").read_text())
    assert result["ex"] is True
    assert result["pred_preview"]["columns"] == ["key", "alias"]
    assert result["pred_preview"]["rows"] == result["gold_preview"]["rows"]
    assert not any(map(any, result["pred_preview"].get("differences", [])))


def test_preview_redacts_cells_without_changing_source_or_id(config: Config, tmp_path: Path) -> None:
    config.clickhouse.default.password = "live"
    run = tmp_path / "run"
    run.mkdir()
    (run / "predictions.jsonl").write_text('{"id":"q1","pred_sql":"SELECT 2"}\n')
    result = ExecResult(True, ("n",), [("live" * 100,)])
    evaluate(config, run, FakeExecutor({"SELECT 1": result, "SELECT 2": result}), snapshots_dir=tmp_path / "gold")
    row = json.loads((run / "results.jsonl").read_text())
    assert row["gold_from"] == "live"
    assert "live" not in row["gold_preview"]["rows"][0][0]
    assert len(row["gold_preview"]["rows"][0][0]) == 200


def test_evaluation_respects_run_prediction_lock(config: Config, tmp_path: Path) -> None:
    from nl2sql_bench.pipeline.evaluate import EvaluationError
    from nl2sql_bench.pipeline.locking import acquire_prediction_lock

    run = tmp_path / "run"
    run.mkdir()
    path = run / "predictions.jsonl"
    path.write_text('{"id":"q1","pred_sql":"SELECT 1"}\n')
    result = ExecResult(True, ("n",), [(1,)])
    executor = FakeExecutor({"SELECT 1": result})
    with path.open("r+b") as active:
        acquire_prediction_lock(active)
        with pytest.raises(EvaluationError, match="already has an active writer"):
            evaluate(config, run, executor)
    evaluate(config, run, executor, snapshots_dir=tmp_path / "gold")
    assert json.loads((run / "results.jsonl").read_text())["ex"] is True
