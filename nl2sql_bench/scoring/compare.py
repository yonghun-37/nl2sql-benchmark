from collections import Counter, defaultdict, deque
from collections.abc import Hashable, Sequence

from nl2sql_bench.config import ScoringConfig, require_resolved
from nl2sql_bench.scoring.normalize import normalize_value
from nl2sql_bench.types import ExecResult


type _Row = tuple[Hashable, ...]
type _ColumnSignature = frozenset[tuple[Hashable, int]]


def _signatures(columns: Sequence[_Row]) -> list[_ColumnSignature]:
    return [frozenset(Counter(column).items()) for column in columns]


def _match_unordered(
    gold_rows: Sequence[_Row],
    pred_rows: Sequence[_Row],
    gold_columns: Sequence[_Row],
    pred_columns: Sequence[_Row],
) -> bool:
    gold_signatures = _signatures(gold_columns)
    pred_signatures = _signatures(pred_columns)
    if Counter(gold_signatures) != Counter(pred_signatures):
        return False

    available: dict[_ColumnSignature, deque[int]] = defaultdict(deque)
    for index, signature in enumerate(pred_signatures):
        available[signature].append(index)
    candidates = [tuple(available[signature]) for signature in gold_signatures]
    permutation = [available[signature].popleft() for signature in gold_signatures]
    if Counter(gold_rows) == Counter(tuple(row[index] for index in permutation) for row in pred_rows):
        return True

    if len(gold_columns) > 8 or all(len(options) == 1 for options in candidates):
        return False

    # Reject partial permutations as soon as their projected rows do not match.
    search_order = sorted(range(len(gold_columns)), key=lambda index: len(candidates[index]))
    gold_projections: dict[int, Counter[_Row]] = {}

    def search(pred_indices: tuple[int, ...]) -> bool:
        depth = len(pred_indices)
        if depth == len(search_order):
            return True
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
            if Counter(zip(*pred_projection)) == gold_projections[depth] and search(extended):
                return True
        return False

    return search(())


def compare(
    gold: ExecResult, pred: ExecResult, ordered: bool, cfg: ScoringConfig
) -> tuple[bool, str | None]:
    """Compare results by values, ignoring column aliases and allowing permutations."""
    if not gold.ok:
        return False, "gold_error"
    if not pred.ok:
        return False, "timeout" if pred.error_type == "timeout" else "pred_error"
    if len(gold.columns) != len(pred.columns):
        return False, "column_count"
    if len(gold.rows) != len(pred.rows):
        return False, "row_count"
    if not gold.rows or not gold.columns:
        return True, None

    require_resolved(cfg.float_tol)
    tolerance = float(cfg.float_tol)
    gold_rows = [tuple(normalize_value(value, tolerance) for value in row) for row in gold.rows]
    pred_rows = [tuple(normalize_value(value, tolerance) for value in row) for row in pred.rows]
    gold_columns = list(zip(*gold_rows))
    pred_columns = list(zip(*pred_rows))

    # A column's full sequence disambiguates identical multisets for ordered results.
    if ordered and Counter(gold_columns) == Counter(pred_columns):
        return True, None
    if _match_unordered(gold_rows, pred_rows, gold_columns, pred_columns):
        return (False, "order") if ordered else (True, None)
    return False, "values"
