from collections import Counter, defaultdict, deque
from collections.abc import Hashable, Sequence
from decimal import Decimal
from math import isclose
from typing import Any

from nl2sql_bench.config import ScoringConfig, require_resolved
from nl2sql_bench.scoring.normalize import normalize_value
from nl2sql_bench.scoring.sql_norm import has_top_level_order_by
from nl2sql_bench.types import ExecResult


type _Row = tuple[Hashable, ...]
type _ColumnSignature = frozenset[tuple[Hashable, int]]
type _Permutation = tuple[int, ...]


def _signatures(columns: Sequence[_Row]) -> list[_ColumnSignature]:
    return [frozenset(Counter(column).items()) for column in columns]


def _column_alignment(
    gold: Sequence[Hashable], pred: Sequence[Hashable],
) -> _Permutation:
    available: dict[Hashable, deque[int]] = defaultdict(deque)
    for index, value in enumerate(pred):
        available[value].append(index)
    matched = [available[value].popleft() if available[value] else None for value in gold]
    used = set(matched)
    remaining = iter(index for index in range(len(pred)) if index not in used)
    return tuple(next(remaining) if index is None else index for index in matched)


def _match_unordered(
    gold_rows: Sequence[_Row],
    pred_rows: Sequence[_Row],
    gold_columns: Sequence[_Row],
    pred_columns: Sequence[_Row],
) -> _Permutation | None:
    gold_signatures = _signatures(gold_columns)
    pred_signatures = _signatures(pred_columns)
    if Counter(gold_signatures) != Counter(pred_signatures):
        return None

    available: dict[_ColumnSignature, deque[int]] = defaultdict(deque)
    for index, signature in enumerate(pred_signatures):
        available[signature].append(index)
    candidates = [tuple(available[signature]) for signature in gold_signatures]
    permutation = _column_alignment(gold_signatures, pred_signatures)
    if Counter(gold_rows) == Counter(tuple(row[index] for index in permutation) for row in pred_rows):
        return permutation

    if len(gold_columns) > 8 or all(len(options) == 1 for options in candidates):
        return None

    # Reject partial permutations as soon as their projected rows do not match.
    search_order = sorted(range(len(gold_columns)), key=lambda index: len(candidates[index]))
    gold_projections: dict[int, Counter[_Row]] = {}

    def search(pred_indices: _Permutation) -> _Permutation | None:
        depth = len(pred_indices)
        if depth == len(search_order):
            aligned = [0] * depth
            for gold_index, pred_index in zip(search_order, pred_indices, strict=True):
                aligned[gold_index] = pred_index
            return tuple(aligned)
        if depth not in gold_projections:
            gold_projection = (gold_columns[index] for index in search_order[: depth + 1])
            gold_projections[depth] = Counter(zip(*gold_projection))
        seen_columns: set[_Row] = set()
        for index in candidates[search_order[depth]]:
            column = pred_columns[index]
            if index in pred_indices or column in seen_columns:
                continue
            seen_columns.add(column)
            extended = (*pred_indices, index)
            pred_projection = (pred_columns[chosen] for chosen in extended)
            if Counter(zip(*pred_projection)) == gold_projections[depth]:
                if (match := search(extended)) is not None:
                    return match
        return None

    return search(())


def _sort_key(value: Hashable) -> tuple[str, Any]:
    if isinstance(value, (int, float, Decimal)):
        return "number", value
    if isinstance(value, str):
        return "string", value
    if isinstance(value, tuple):
        return "tuple", tuple(map(_sort_key, value))
    if isinstance(value, frozenset):
        return "map", sorted(map(_sort_key, value))
    return type(value).__qualname__, repr(value)


def _has_fraction(value: Hashable) -> bool:
    if isinstance(value, (tuple, frozenset)):
        return any(map(_has_fraction, value))
    return isinstance(value, Decimal) and value.is_finite()


def values_close(left: Hashable, right: Hashable, tolerance: float) -> bool:
    if left == right:
        return True
    if isinstance(left, tuple) and isinstance(right, tuple):
        return _sequences_close(left, right, tolerance)
    if isinstance(left, frozenset) and isinstance(right, frozenset):
        return _sequences_close(
            sorted(left, key=_sort_key), sorted(right, key=_sort_key), tolerance
        )
    return (
        isinstance(left, (int, float, Decimal))
        and isinstance(right, (int, float, Decimal))
        and (_has_fraction(left) or _has_fraction(right))
        and isclose(left, right, rel_tol=tolerance, abs_tol=tolerance)
    )


def _sequences_close(left: Sequence[Hashable], right: Sequence[Hashable], tolerance: float) -> bool:
    return len(left) == len(right) and all(
        values_close(a, b, tolerance) for a, b in zip(left, right)
    )


def _match_with_tolerance(
    gold_rows: Sequence[_Row], pred_rows: Sequence[_Row], ordered: bool, tolerance: float
) -> _Permutation | None:
    gold_columns = list(zip(*gold_rows))
    pred_columns = list(zip(*pred_rows))
    gold_signatures = gold_columns if ordered else [tuple(sorted(column, key=_sort_key)) for column in gold_columns]
    pred_signatures = pred_columns if ordered else [tuple(sorted(column, key=_sort_key)) for column in pred_columns]
    candidates = [
        [index for index, pred in enumerate(pred_signatures) if _sequences_close(gold, pred, tolerance)]
        for gold in gold_signatures
    ]
    if any(not options for options in candidates):
        return None

    gold_fractions = [any(map(_has_fraction, column)) for column in gold_columns]
    pred_fractions = [any(map(_has_fraction, column)) for column in pred_columns]

    def rows_match(permutation: Sequence[int]) -> bool:
        # Ordered candidates already compare each cell at its original row position.
        if ordered:
            return True
        # Exact columns should group rows before approximate values can change their order.
        indices = sorted(
            range(len(permutation)), key=lambda index: gold_fractions[index] or pred_fractions[permutation[index]]
        )

        def row_key(row: _Row) -> tuple[tuple[str, Any], ...]:
            return tuple(_sort_key(row[index]) for index in indices)

        pred = (tuple(row[index] for index in permutation) for row in pred_rows)
        return _sequences_close(sorted(gold_rows, key=row_key), sorted(pred, key=row_key), tolerance)

    if len(candidates) > 8:
        available = set(range(len(pred_columns)))
        permutation = [-1] * len(candidates)
        for slot in sorted(range(len(candidates)), key=lambda index: len(candidates[index])):
            index = next((index for index in candidates[slot] if index in available), None)
            if index is None:
                return None
            permutation[slot] = index
            available.remove(index)
        return tuple(permutation) if rows_match(permutation) else None

    def search(indices: _Permutation) -> _Permutation | None:
        if len(indices) == len(candidates):
            return indices if rows_match(indices) else None
        seen_columns: set[_Row] = set()
        for index in candidates[len(indices)]:
            column = pred_columns[index]
            if index not in indices and column not in seen_columns:
                seen_columns.add(column)
                if (match := search((*indices, index))) is not None:
                    return match
        return None

    return search(())


def row_order_matters(gold_sql: str, cfg: ScoringConfig) -> bool:
    """Apply the configured row-order policy to a gold query."""
    require_resolved(cfg.strict_order)
    return cfg.strict_order == "always" or (
        cfg.strict_order == "auto" and has_top_level_order_by(gold_sql)
    )


def compare(
    gold: ExecResult, pred: ExecResult, ordered: bool, cfg: ScoringConfig
) -> tuple[bool, str | None]:
    """Compare results by values, ignoring column aliases and allowing permutations."""
    ex, reason, _ = compare_with_alignment(gold, pred, ordered, cfg)
    return ex, reason


def compare_with_alignment(
    gold: ExecResult, pred: ExecResult, ordered: bool, cfg: ScoringConfig
) -> tuple[bool, str | None, _Permutation | None]:
    """Include the prediction column indices in gold column order when comparable."""
    if not gold.ok:
        return False, "gold_missing" if gold.error_type == "gold_missing" else "gold_error", None
    if not pred.ok:
        return False, "timeout" if pred.error_type == "timeout" else "pred_error", None
    if len(gold.columns) != len(pred.columns):
        return False, "column_count", None
    if len(gold.rows) != len(pred.rows):
        alignment = (_column_alignment(gold.columns, pred.columns)
                     if Counter(gold.columns) == Counter(pred.columns) else None)
        return False, "row_count", alignment
    if not gold.rows or not gold.columns:
        return True, None, None

    require_resolved(cfg.float_tol)
    tolerance = float(cfg.float_tol)
    gold_rows = [tuple(normalize_value(value, tolerance) for value in row) for row in gold.rows]
    pred_rows = [tuple(normalize_value(value, tolerance) for value in row) for row in pred.rows]
    gold_columns = list(zip(*gold_rows))
    pred_columns = list(zip(*pred_rows))

    # A column's full sequence disambiguates identical multisets for ordered results.
    if ordered and Counter(gold_columns) == Counter(pred_columns):
        return True, None, _column_alignment(gold_columns, pred_columns)
    unordered_match = _match_unordered(gold_rows, pred_rows, gold_columns, pred_columns)
    if unordered_match is not None and not ordered:
        return True, None, unordered_match

    if tolerance:
        gold_exact = [tuple(normalize_value(value, 0) for value in row) for row in gold.rows]
        pred_exact = [tuple(normalize_value(value, 0) for value in row) for row in pred.rows]
        if any(map(_has_fraction, gold_exact)) or any(map(_has_fraction, pred_exact)):
            if ordered and (match := _match_with_tolerance(gold_exact, pred_exact, True, tolerance)) is not None:
                return True, None, match
            if unordered_match is None:
                unordered_match = _match_with_tolerance(gold_exact, pred_exact, False, tolerance)

    if unordered_match is not None:
        return (False, "order", unordered_match) if ordered else (True, None, unordered_match)
    return False, "values", _column_alignment(_signatures(gold_columns), _signatures(pred_columns))
