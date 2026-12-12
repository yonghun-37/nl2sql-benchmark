import csv
import json
import re
from collections.abc import Iterator, Sequence
from itertools import chain
from pathlib import Path
from shutil import copy2
from tempfile import TemporaryDirectory
from typing import Any, Literal
from zipfile import ZIP_DEFLATED, ZipFile

from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell
from openpyxl.worksheet._write_only import WriteOnlyWorksheet
from openpyxl.writer.excel import ExcelWriter

from nl2sql_bench.config import mask_secrets
from nl2sql_bench.report.load import QuestionKey, Record, Run, is_scored, question_key, run_labels

type ExportFormat = Literal["csv", "xlsx", "jsonl"]
_RESULT_COLUMNS = ("run_id", "system", "id")
_EXCEL_CELL_LIMIT = 32_767
_INVALID_XML = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")


def _flatten(row: Record, prefix: str = "") -> Iterator[tuple[str, Any]]:
    for key, value in row.items():
        column = prefix + key.replace("\\", "\\\\").replace(".", "\\.")
        if isinstance(value, dict) and value:
            yield from _flatten(value, column + ".")
        else:
            yield column, value


def _flat_row(row: Record) -> Record:
    return dict(_flatten(row))


def _results(runs: Sequence[Run], include_previews: bool) -> Iterator[Record]:
    for run in runs:
        for row in run.results.values():
            fields = row if include_previews else {
                key: value for key, value in row.items() if key not in {"gold_preview", "pred_preview", "judge_pred_preview"}
            }
            masked = mask_secrets({**fields, "run_id": run.run_id, "system": run.system},
                                  label_maps={"tool_calls_by_name"})
            tool_counts = row.get("tool_calls_by_name")
            if isinstance(tool_counts, dict):
                # Tool names occupy the keys of this map, including names like "token".
                masked["tool_calls_by_name"].update(
                    (name, count) for name, count in tool_counts.items() if type(count) is int
                )
            yield _flat_row(masked)


def _summary_rows(runs: Sequence[Run]) -> list[Record]:
    return [_flat_row({**run.overall, **run.meta}) for run in runs]


def _column_names(rows: Sequence[Record], first: Sequence[str]) -> list[str]:
    return list(dict.fromkeys(chain(first, (column for row in rows for column in row))))


def _text_value(value: Any) -> Any:
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    return value


def _spreadsheet_safe(value: Any) -> Any:
    if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")):
        return "'" + value
    return value


def _write_csv(path: Path, rows: Sequence[Record], first: Sequence[str]) -> None:
    columns = _column_names(rows, first)
    with path.open("w", encoding="utf-8", newline="") as output:
        writer = csv.writer(output)
        writer.writerow([_spreadsheet_safe(column) for column in columns])
        for row in rows:
            writer.writerow([_spreadsheet_safe(_text_value(row.get(column))) for column in columns])


def _excel_parts(text: str) -> list[str]:
    text = _INVALID_XML.sub(lambda match: f"\\u{ord(match[0]):04x}", text)
    if len(_spreadsheet_safe(text).encode("utf-16-le")) <= 2 * _EXCEL_CELL_LIMIT:
        return [text]

    parts: list[str] = []
    start = units = 0
    # Leave space for an apostrophe if a continuation starts with a formula marker.
    for index, char in enumerate(text):
        width = 2 if ord(char) > 0xFFFF else 1
        if units + width > _EXCEL_CELL_LIMIT - 1:
            parts.append(text[start:index])
            start, units = index, 0
        units += width
    parts.append(text[start:])
    return parts


def _append_excel_row(sheet: WriteOnlyWorksheet, values: Sequence[Any]) -> None:
    cells = []
    for value in values:
        if isinstance(value, str):
            cell = WriteOnlyCell(sheet, _spreadsheet_safe(value))
            cell.data_type = "s"
            cells.append(cell)
        else:
            cells.append(value)
    # Retain the final column even in readers that stream sparse worksheet rows.
    if cells[-1] is None:
        cells[-1] = ""
    sheet.append(cells)


def _write_sheet(workbook: Workbook, name: str, rows: Sequence[Record], first: Sequence[str]) -> None:
    columns = _column_names(rows, first)
    # Prepare values before writing the header so oversized text can span extra columns.
    widths: dict[str, int] = dict.fromkeys(columns, 1)
    prepared = []
    for row in rows:
        values: dict[str, list[Any]] = {}
        for column, value in row.items():
            text = _text_value(value)
            parts = _excel_parts(text) if isinstance(text, str) else [text]
            values[column] = parts
            widths[column] = max(widths[column], len(parts))
        prepared.append(values)

    used = set(columns)
    header = []
    for column in columns:
        header.append(_excel_parts(column)[0])
        for index in range(2, widths[column] + 1):
            name_part = f"{column} [{index}]"
            while name_part in used:
                name_part += "_"
            used.add(name_part)
            header.append(_excel_parts(name_part)[0])

    sheet = workbook.create_sheet(name)
    sheet.freeze_panes = "B2"
    _append_excel_row(sheet, header)
    for row in prepared:
        values = []
        for column in columns:
            parts = row.get(column, [])
            values.extend(parts)
            values.extend([None] * (widths[column] - len(parts)))
        _append_excel_row(sheet, values)


class _ExcelArchive(ZipFile):
    def write(
        self, filename: str | Path, arcname: str | None = None,
        compress_type: int | None = None, compresslevel: int | None = None,
    ) -> None:
        if arcname and arcname.startswith("xl/worksheets/") and arcname.endswith(".xml"):
            # The standard XML writer emits literal CR, which XML readers normalize to LF.
            with Path(filename).open("rb") as source, self.open(arcname, "w") as output:
                while chunk := source.read(1024 * 1024):
                    output.write(chunk.replace(b"\r", b"&#13;"))
        else:
            super().write(filename, arcname, compress_type, compresslevel)


def _write_xlsx(path: Path, runs: Sequence[Run], rows: Sequence[Record]) -> None:
    workbook = Workbook(write_only=True)
    _write_sheet(workbook, "summary", _summary_rows(runs), ("run_id", "system"))
    difficulties = [
        _flat_row({"run_id": run.run_id, "system": run.system, "difficulty": name, **metrics})
        for run in runs for name, metrics in run.by_difficulty.items()
    ]
    _write_sheet(workbook, "by_difficulty", difficulties, ("run_id", "system", "difficulty"))
    _write_sheet(workbook, "results", rows, _RESULT_COLUMNS)

    lead = ("id", "question", "db_host")
    labels = run_labels(runs, reserved=lead)
    wide: dict[QuestionKey, Record] = {}
    for run, label in zip(runs, labels, strict=True):
        for row in run.results.values():
            key = question_key(row)
            wide.setdefault(key, dict(zip(lead, key, strict=True)))[label] = row["ex"] if is_scored(row) else None
    _write_sheet(workbook, "wide", list(wide.values()), (*lead, *labels))
    with _ExcelArchive(path, "w", ZIP_DEFLATED) as archive:
        ExcelWriter(workbook, archive).save()


def _publish_csv(staged_results: Path, staged_summary: Path, results: Path, summary: Path) -> None:
    previous = staged_results.with_name("previous-results")
    had_results = results.exists() or results.is_symlink()
    if had_results:
        copy2(results, previous, follow_symlinks=False)
    staged_results.replace(results)
    try:
        staged_summary.replace(summary)
    except OSError:
        if had_results:
            previous.replace(results)
        else:
            results.unlink()
        raise


def export_runs(
    runs: Sequence[Run], fmt: ExportFormat, out: str | Path, *, include_previews: bool = False,
) -> list[Path]:
    """Write scored results to the requested format and return the output paths."""
    output = Path(out)
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output.parent) as temp_dir:
        stage = Path(temp_dir)
        if fmt == "csv":
            prefix = output.stem if output.suffix.lower() == ".csv" else output.name
            results = output.with_name(f"{prefix}_results.csv")
            summary = output.with_name(f"{prefix}_summary.csv")
            staged_results, staged_summary = stage / results.name, stage / summary.name
            _write_csv(staged_results, list(_results(runs, include_previews)), _RESULT_COLUMNS)
            _write_csv(staged_summary, _summary_rows(runs), ("run_id", "system"))
            _publish_csv(staged_results, staged_summary, results, summary)
            return [results, summary]
        elif fmt == "xlsx":
            _write_xlsx(stage / output.name, runs, list(_results(runs, include_previews)))
        elif fmt == "jsonl":
            with (stage / output.name).open("w", encoding="utf-8") as stream:
                for row in _results(runs, include_previews):
                    stream.write(json.dumps(row, ensure_ascii=False, allow_nan=False) + "\n")
        else:
            raise ValueError(f"Unsupported export format: {fmt}")
        (stage / output.name).replace(output)
    return [output]
