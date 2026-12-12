import hashlib
import json
import os
from codecs import BOM_UTF8
from collections.abc import Collection, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO, NoReturn

from nl2sql_bench.config import ConfigError, require_resolved
from nl2sql_bench.types import GoldenItem


ITEM_FIELDS = ("id", "question", "gold_sql", "db_host", "difficulty")
type DatasetRecord = tuple[int, GoldenItem, dict[str, Any]]


class DatasetUnavailable(ConfigError):
    """The configured dataset path is missing or unreadable."""


@dataclass
class DatasetRead:
    items: list[GoldenItem]
    errors: list[str]
    digest: str
    mtime_ns: int
    missing_id_count: int


def dataset_revision(path: Path, fields: Mapping[str, str], mtime_ns: int, digest: str) -> str:
    scope = json.dumps([str(path), fields], sort_keys=True).encode("utf-8", errors="surrogatepass")
    return f"{hashlib.sha256(scope).hexdigest()}:{mtime_ns}:{digest}"


@contextmanager
def open_dataset(path: str | Path) -> Iterator[BinaryIO]:
    require_resolved(path)
    if not str(path).strip():
        raise DatasetUnavailable("골든셋 경로가 설정되지 않았습니다. 설정 → 골든셋 또는 YAML dataset.path에 입력하세요.")
    try:
        if not Path(path).is_file():
            raise OSError
        with Path(path).open("rb") as source:
            yield source
    except OSError:
        raise DatasetUnavailable(f"골든셋 파일을 찾을 수 없습니다: {path}") from None


def _reject_constant(value: str) -> NoReturn:
    raise ValueError(f"Invalid JSON constant {value}")


def load_dataset(
    path: str | Path, field_map: Mapping[str, str] | None = None
) -> tuple[list[GoldenItem], list[str]]:
    """Return valid items and line-numbered errors from a UTF-8 JSONL file."""
    with open_dataset(path) as dataset:
        records, errors = parse_dataset_lines(dataset, dataset_fields(field_map))
    return [item for _, item, _ in records], errors


def read_dataset(path: str | Path, field_map: Mapping[str, str] | None = None) -> DatasetRead:
    """Parse and hash the same file contents."""
    digest = hashlib.sha256()
    fields = dataset_fields(field_map)
    with open_dataset(path) as source:
        mtime_ns = os.fstat(source.fileno()).st_mtime_ns

        def hashed_lines() -> Iterator[bytes]:
            for line in source:
                digest.update(line)
                yield line

        records, errors = parse_dataset_lines(hashed_lines(), fields)
    return DatasetRead([item for _, item, _ in records], errors, digest.hexdigest(), mtime_ns,
                       sum(fields["id"] not in raw for _, _, raw in records))


def dataset_fields(field_map: Mapping[str, str] | None) -> dict[str, str]:
    mapping = field_map or {}
    source_fields = {name: mapping.get(name, name) for name in ITEM_FIELDS}
    require_resolved(source_fields)
    return source_fields


def same_dataset_fields(recorded: object, current: Mapping[str, str]) -> bool:
    return isinstance(recorded, dict) and dataset_fields(recorded) == dataset_fields(current)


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

    if len(mapped_keys) != len(source_fields):
        errors.append("field_map: 여러 필드가 같은 JSON 키를 가리킵니다.")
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
