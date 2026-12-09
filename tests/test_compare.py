from collections.abc import Sequence
from datetime import date, datetime, timezone
from decimal import Decimal
from ipaddress import IPv4Address
from uuid import UUID

import pytest

from nl2sql_bench.config import ScoringConfig
from nl2sql_bench.scoring.compare import compare
from nl2sql_bench.scoring.sql_norm import has_top_level_order_by
from nl2sql_bench.types import ExecResult
from tests.fakes import FakeExecutor


def result(columns: Sequence[str], *rows: tuple[object, ...]) -> ExecResult:
    return ExecResult(ok=True, columns=columns, rows=rows)


def test_compare_ignores_column_order_and_aliases() -> None:
    gold = result(("category", "quantity"), ("tea", 2), ("coffee", 3))
    pred = result(("n", "item"), (2, "tea"), (3, "coffee"))
    assert compare(gold, pred, True, ScoringConfig()) == (True, None)


def test_compare_searches_permutations_when_column_signatures_tie() -> None:
    gold = result(("a", "b"), (1, 2), (2, 3), (3, 1))
    pred = result(("b", "a"), (3, 2), (2, 1), (1, 3))
    assert compare(gold, pred, False, ScoringConfig()) == (True, None)
    assert compare(gold, pred, True, ScoringConfig()) == (False, "order")


def test_compare_does_not_confuse_column_multisets_with_rows() -> None:
    gold = result(("a", "b"), (1, 1), (2, 2))
    pred = result(("a", "b"), (1, 2), (2, 1))
    assert compare(gold, pred, False, ScoringConfig()) == (False, "values")
    assert compare(gold, pred, True, ScoringConfig()) == (False, "values")


def test_compare_matches_wide_results_by_signature() -> None:
    columns = tuple(f"column{i}" for i in range(10))
    row = tuple(range(10))
    assert compare(
        result(columns, row), result(columns, row[::-1]), False, ScoringConfig()
    ) == (True, None)


@pytest.mark.parametrize(
    ("gold_sql", "expected"),
    [
        ("SELECT x FROM t ORDER BY x", (False, "order")),
        ("SELECT x FROM (SELECT x FROM t ORDER BY x)", (True, None)),
    ],
)
def test_compare_respects_only_outer_order(
    gold_sql: str, expected: tuple[bool, str | None]
) -> None:
    pred_sql = "SELECT x FROM t"
    executor = FakeExecutor(
        {gold_sql: result(("x",), (1,), (2,)), pred_sql: result(("x",), (2,), (1,))}
    )
    assert compare(
        executor.execute("192.0.2.1", gold_sql),
        executor.execute("192.0.2.1", pred_sql),
        has_top_level_order_by(gold_sql),
        ScoringConfig(),
    ) == expected


@pytest.mark.parametrize(
    ("gold", "pred", "tol", "expected"),
    [
        (100.0, Decimal("100.00001"), 1e-6, True),
        (100.0, Decimal("100.01"), 1e-6, False),
        (1.000001, 1.000004, 1e-6, False),
        (1234567, 1234567.0, 1e-6, True),
        (12345678901, 12345678901.0, 1e-6, True),
        (12345678901, Decimal("12345678901.0"), 1e-6, True),
        (123456789012345678901, Decimal("123456789012345678901.0"), 1e-6, True),
        (0.30000000000000004, 0.3, 1e-6, True),
        (0.30000000000000004, 0.3, 0.0, False),
        (1.0000004, 1.0000006, 1e-6, True),
        (1e-9, 0, 1e-6, True),
        (100.0, Decimal("100.01"), 1e-3, True),
        (100.0, Decimal("100.00001"), 0.0, False),
        (0.0001, Decimal("0.00010000001"), 1e-6, True),
        (float("nan"), Decimal("NaN"), 1e-6, True),
        (float("nan"), "NaN", 1e-6, False),
        (float("inf"), float("-inf"), 1e-6, False),
    ],
)
def test_compare_normalizes_floats(
    gold: object, pred: object, tol: float, expected: bool
) -> None:
    assert compare(
        result(("a",), (gold,)), result(("b",), (pred,)), False, ScoringConfig(float_tol=tol)
    ) == (expected, None if expected else "values")


def test_compare_normalizes_nested_clickhouse_values() -> None:
    uuid = "00000000-0000-0000-0000-000000000001"
    gold = {
        "array": [(None, Decimal("1.0000001")), (date(2024, 1, 2), b"\x01\xff")],
        "identifiers": [UUID(uuid), IPv4Address("192.0.2.1")],
    }
    pred = {
        "identifiers": (uuid, "192.0.2.1"),
        "array": [[None, 1.0], ["2024-01-02", "01ff"]],
    }
    assert compare(result(("a",), (gold,)), result(("b",), (pred,)), True, ScoringConfig()) == (
        True, None
    )


def test_tolerance_respects_column_permutation_and_row_order() -> None:
    gold = result(("label", "value"), ("tea", 1.0000004), ("coffee", None), ("tea", -1e-9))
    pred = result(("number", "item"), (0, "tea"), (None, "coffee"), (1.0000006, "tea"))
    cfg = ScoringConfig()
    assert compare(gold, pred, False, cfg) == (True, None)
    assert compare(gold, pred, True, cfg) == (False, "order")
    assert compare(gold, result(pred.columns, *reversed(pred.rows)), True, cfg) == (True, None)


def test_tolerance_preserves_exact_integers_and_recurses_into_arrays() -> None:
    gold = result(("a",), ([12345678901, 1e-9],))
    cfg = ScoringConfig()
    assert compare(gold, result(("a",), ([12345678902, 0],)), True, cfg) == (False, "values")
    assert compare(gold, result(("a",), ([12345678901, 0],)), True, cfg) == (True, None)


def test_unordered_tolerance_sorts_exact_columns_before_fractional_columns() -> None:
    gold = result(("value", "label"), (0.9e-6, "row1"), (0.0, "row2"))
    pred = result(("label", "value"), ("row1", 0.1e-6), ("row2", 0.8e-6))
    assert compare(gold, pred, False, ScoringConfig()) == (True, None)


def test_wide_tolerance_matches_the_most_constrained_columns_first() -> None:
    columns = tuple(f"column{i}" for i in range(9))
    gold = result(columns, (0.9e-6, 0, *range(2, 9)))
    pred = result(columns, (0, 1.8e-6, *range(2, 9)))
    assert compare(gold, pred, False, ScoringConfig()) == (True, None)


@pytest.mark.parametrize(
    ("gold", "pred", "expected"),
    [
        (None, None, True),
        (None, "NULL", False),
        (date(2024, 1, 2), "2024-01-02", True),
        (datetime(2024, 1, 2, tzinfo=timezone.utc), "2024-01-02T00:00:00+00:00", True),
        (date(2024, 1, 2), "2024-01-02T00:00:00", False),
        ({}, [], False),
    ],
)
def test_compare_normalizes_values(gold: object, pred: object, expected: bool) -> None:
    assert compare(
        result(("a",), (gold,)), result(("b",), (pred,)), False, ScoringConfig()
    ) == (expected, None if expected else "values")


@pytest.mark.parametrize(
    ("gold", "pred", "expected"),
    [
        (result(("a",), (1,), (1,), (2,)), result(("b",), (1,), (2,), (1,)), (True, None)),
        (result(("a",), (1,), (1,), (2,)), result(("b",), (1,), (2,), (2,)), (False, "values")),
        (result(("a",), (1,), (1,)), result(("b",), (1,)), (False, "row_count")),
        (result(("a",)), result(("a", "b")), (False, "column_count")),
        (result(("a", "b")), result(("c", "d")), (True, None)),
        (result(("a",)), result(("b",), (0,)), (False, "row_count")),
        (ExecResult(False, error_type="timeout"), ExecResult(False), (False, "gold_error")),
        (result(("a",)), ExecResult(False), (False, "pred_error")),
        (result(("a",)), ExecResult(False, error_type="timeout"), (False, "timeout")),
    ],
)
def test_compare_distinguishes_counts_duplicates_empty_results_and_errors(
    gold: ExecResult, pred: ExecResult, expected: tuple[bool, str | None]
) -> None:
    assert compare(gold, pred, False, ScoringConfig()) == expected
