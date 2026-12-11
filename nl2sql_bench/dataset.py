import hashlib
import json
from codecs import BOM_UTF8
from collections.abc import Collection, Iterable, Mapping
from pathlib import Path
from typing import Any, NoReturn

from nl2sql_bench.config import require_resolved
from nl2sql_bench.types import GoldenItem


ITEM_FIELDS = ("id", "question", "gold_sql", "db_host", "difficulty")
type DatasetRecord = tuple[int, GoldenItem, dict[str, Any]]


def _reject_constant(value: str) -> NoReturn:
    raise ValueError(f"Invalid JSON constant {value}")


def load_dataset(
    path: str | Path, field_map: Mapping[str, str] | None = None
) -> tuple[list[GoldenItem], list[str]]:
    """Return valid items and line-numbered errors from a UTF-8 JSONL file."""
    require_resolved(path)
    with Path(path).open("rb") as dataset:
        records, errors = parse_dataset_lines(dataset, dataset_fields(field_map))
    return [item for _, item, _ in records], errors


def dataset_fields(field_map: Mapping[str, str] | None) -> dict[str, str]:
    mapping = field_map or {}
    source_fields = {name: mapping.get(name, name) for name in ITEM_FIELDS}
    require_resolved(source_fields)
    return source_fields


def parse_dataset_lines(
    lines: Iterable[bytes], source_fields: Mapping[str, str],
) -> tuple[list[DatasetRecord], list[str]]:
    mapped_keys = set(source_fields.values())
    id_key = source_fields["id"]
    records: list[DatasetRecord] = []
    errors: list[str] = []
    seen_ids: dict[str, int] = {}

    for line_number, line in enumerate(lines, start=1):
        if line_number == 1:
            line = line.removeprefix(BOM_UTF8)
            if not line:
                continue
        try:
            record = json.loads(line.decode("utf-8"), parse_constant=_reject_constant)
        except UnicodeDecodeError:
            errors.append(f"line {line_number}: invalid UTF-8")
            continue
        except (ValueError, RecursionError):
            errors.append(f"line {line_number}: invalid JSON")
            continue
        if not isinstance(record, dict):
            errors.append(f"line {line_number}: expected a JSON object")
            continue

        values = {name: record.get(key) for name, key in source_fields.items()}
        if id_key not in record:
            values["id"] = f"q{line_number:04d}"

        invalid = [
            name for name, value in values.items()
            if not isinstance(value, str) or not value.strip()
        ]
        problems = []
        for name in invalid:
            label = name if source_fields[name] == name else f"{name} ({source_fields[name]})"
            problems.append(f"{label} must be a non-empty string")
        if "id" not in invalid:
            first_line = seen_ids.setdefault(values["id"], line_number)
            if first_line != line_number:
                problems.append(f"duplicate id (first seen on line {first_line})")
        if problems:
            errors.append(f"line {line_number}: {', '.join(problems)}")
            continue

        extra = {key: value for key, value in record.items() if key not in mapped_keys}
        records.append((line_number, GoldenItem(**values, extra=extra), record))

    return records, errors


def filter_items(
    items: Iterable[GoldenItem],
    *,
    limit: int | None = None,
    difficulty: str | None = None,
    ids: Collection[str] | None = None,
) -> list[GoldenItem]:
    """Filter in file order and apply the limit after matching."""
    if limit is not None and limit < 0:
        raise ValueError("limit must be non-negative")
    matching = [
        item
        for item in items
        if (difficulty is None or item.difficulty == difficulty) and (ids is None or item.id in ids)
    ]
    return matching[:limit]


def dataset_hash(path: str | Path) -> str:
    """Return the SHA-256 digest of the original file bytes."""
    require_resolved(path)
    with Path(path).open("rb") as dataset:
        return hashlib.file_digest(dataset, "sha256").hexdigest()
