from collections.abc import Hashable, Sequence
from re import Pattern
from typing import Any

from nl2sql_bench.scoring.compare import values_close
from nl2sql_bench.scoring.normalize import normalize_value
from nl2sql_bench.types import ExecResult

type Preview = dict[str, Any]
type _Row = tuple[Hashable, ...]

PREVIEW_ROW_LIMIT = 20
_CELL_LIMIT = 200


def preview_cell(value: object, redact: Pattern[str] | None) -> str | None:
    if value is None:
        return None
    text = value.hex() if isinstance(value, bytes) else str(value)
    if redact is not None:
        text = redact.sub("***", text)
    # Replace lone surrogates so the preview can be written as UTF-8.
    text = text.encode("utf-8", errors="replace").decode("utf-8")
    return text if len(text) <= _CELL_LIMIT else text[:_CELL_LIMIT - 1] + "…"


def _preview(result: ExecResult, indices: Sequence[int], redact: Pattern[str] | None) -> tuple[Preview | None, list[_Row]]:
    if not result.ok:
        return None, []
    rows = [tuple(row[index] for index in indices) for row in result.rows[:PREVIEW_ROW_LIMIT]]
    columns = [result.columns[index] for index in indices]
    return {
        "columns": [redact.sub("***", name) for name in columns] if redact is not None else columns,
        "column_types": [result.column_types[index] if index < len(result.column_types) else None for index in indices],
        "rows": [[preview_cell(cell, redact) for cell in row] for row in rows],
    }, [tuple(normalize_value(cell, 0) for cell in row) for row in rows]


def result_preview(result: ExecResult, redact: Pattern[str] | None = None) -> Preview | None:
    return _preview(result, range(len(result.columns)), redact)[0]


def _row_order(gold: list[_Row], pred: list[_Row], tolerance: float) -> list[int]:
    """Line up matching rows within the two previews without drawing from later rows."""
    available = dict(enumerate(pred))
    matches: dict[int, int] = {}
    for slot, row in enumerate(gold[:len(pred)]):
        index = next((index for index, candidate in available.items() if values_close(row, candidate, tolerance)), None)
        if index is not None:
            matches[slot] = index
            del available[index]
    remaining = iter(available)
    return [matches[slot] if slot in matches else next(remaining) for slot in range(len(pred))]


def _differences(left: list[_Row], right: list[_Row], tolerance: float) -> list[list[bool]]:
    return [
        [
            row_index >= len(right) or not values_close(cell, right[row_index][col_index], tolerance)
            for col_index, cell in enumerate(row)
        ]
        for row_index, row in enumerate(left)
    ]


def result_previews(
    gold: ExecResult, pred: ExecResult, alignment: Sequence[int] | None, tolerance: float, *,
    ordered: bool, matched: bool, redact: Pattern[str] | None,
) -> tuple[Preview | None, Preview | None]:
    gold_preview, gold_rows = _preview(gold, range(len(gold.columns)), redact)
    pred_preview, pred_rows = _preview(pred, alignment if alignment is not None else range(len(pred.columns)), redact)
    if gold_preview is not None and pred_preview is not None and alignment is not None:
        if not ordered:
            order = _row_order(gold_rows, pred_rows, tolerance)
            pred_rows = [pred_rows[index] for index in order]
            pred_preview["rows"] = [pred_preview["rows"][index] for index in order]
        if not matched:
            gold_preview["differences"] = _differences(gold_rows, pred_rows, tolerance)
            pred_preview["differences"] = _differences(pred_rows, gold_rows, tolerance)
    return gold_preview, pred_preview
