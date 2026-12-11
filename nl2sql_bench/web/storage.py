import json
import re
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from nl2sql_bench.config import mask_secrets
from nl2sql_bench.report.load import Record

_RUN_ID = re.compile(r"[A-Za-z0-9._+-]+")
RUN_TRASH = ".trash"
_LABEL_MAPS = {
    "by_db_host", "by_difficulty", "difficulty_weights", "hosts", "mismatch_reasons", "tool_calls_by_name",
    "cells", "per_run_counts", "counts_by_difficulty", "mcp_catalog_hashes", "mcp_servers",
    "clickhouse_warnings", "clickhouse_settings_modes",
}


class InvalidRunPath(ValueError):
    """A requested path is outside the run's file layout."""


def artifact(directory: Path, name: str) -> Path:
    path = directory / name
    try:
        contained = path.is_relative_to(directory) and path.resolve() == path
    except (OSError, RuntimeError):
        contained = False
    if not contained:
        raise InvalidRunPath("Invalid run file path")
    return path


def run_path(root: Path, run_id: str) -> Path:
    if not _RUN_ID.fullmatch(run_id) or run_id in {".", "..", RUN_TRASH}:
        raise InvalidRunPath("Invalid run ID")
    return artifact(root, run_id)


def run_directories(root: Path) -> Iterator[Path]:
    for directory in root.iterdir():
        try:
            if run_path(root, directory.name).is_dir():
                yield directory
        except InvalidRunPath:
            continue


def trash_run(directory: Path) -> None:
    trash = artifact(directory.parent, RUN_TRASH)
    trash.mkdir(mode=0o700, exist_ok=True)
    stamp = datetime.now(UTC)
    while (destination := artifact(trash, f"{directory.name}-{stamp:%Y%m%d-%H%M%S}")).exists():
        stamp += timedelta(seconds=1)
    directory.rename(destination)


def read_object(path: Path) -> Record | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    if not isinstance(value, dict):
        raise ValueError(f"{path.name} must contain a JSON object")
    return value


def mask_run_data(value: Any, redact: re.Pattern[str] | None) -> Any:
    return mask_secrets(value, redact=redact, redact_keys=True, label_maps=_LABEL_MAPS)


def write_job(directory: Path, record: Record) -> None:
    write_run_object(directory, "job.json", record)


def write_run_object(directory: Path, name: str, record: Record) -> None:
    path = artifact(directory, name)
    with TemporaryDirectory(dir=directory) as temp:
        staged = Path(temp) / path.name
        staged.write_text(json.dumps(record, ensure_ascii=True, allow_nan=False, indent=2) + "\n", encoding="utf-8")
        staged.replace(path)
