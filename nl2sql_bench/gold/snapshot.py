import gzip
import json
import re
from collections.abc import Callable, Iterator, Sequence
from contextlib import closing
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from decimal import Decimal
from enum import Enum
from errno import EEXIST, ENOTEMPTY
from hashlib import sha256
from importlib.metadata import PackageNotFoundError, version
from math import isfinite
from pathlib import Path
from tempfile import TemporaryDirectory
from time import sleep
from typing import Any

from sqlglot import exp, parse
from sqlglot.errors import SqlglotError

from nl2sql_bench.config import Config, ConfigError, ScoringConfig, mask_secrets, require_resolved, secret_pattern
from nl2sql_bench.dataset import DatasetRead, dataset_hash, read_dataset
from nl2sql_bench.executor.clickhouse import Executor
from nl2sql_bench.gold.codec import decode_value, encode_value
from nl2sql_bench.scoring.compare import compare, row_order_matters
from nl2sql_bench.scoring.normalize import normalize_value
from nl2sql_bench.types import ExecResult, GoldenItem

type Record = dict[str, Any]

DEFAULT_SNAPSHOTS_DIR = Path("gold_snapshots")
_ID = re.compile(r"[0-9]{8}-[0-9]{6}")
_WARNING_ROWS = 10_000
_VOLATILE = r"(?:now(?:64|InBlock(?:64)?)?|today|yesterday|rand\w*|generateUUID\w*|current_timestamp|current_date)"
_VOLATILE_NAME = re.compile(_VOLATILE, re.IGNORECASE)
_VOLATILE_CALL = re.compile(rf"\b{_VOLATILE}\s*\(", re.IGNORECASE)
_SQL_LITERAL_OR_COMMENT = re.compile(
    r"""'(?:''|\\.|[^'\\])*'|"(?:""|\\.|[^"\\])*"|\x60(?:\x60\x60|\\.|[^\x60\\])*\x60|/\*.*?\*/|(?:--|#)[^\n]*""",
    re.DOTALL,
)


class SnapshotError(ValueError):
    """The active snapshot could not be used."""


class SnapshotCancelled(Exception):
    """Snapshot creation was interrupted before publication."""


def uses_volatile_functions(sql: str) -> bool:
    try:
        trees = parse(sql, read="clickhouse")
    except SqlglotError:
        return bool(_VOLATILE_CALL.search(_SQL_LITERAL_OR_COMMENT.sub(" ", sql)))
    return any(
        _VOLATILE_NAME.fullmatch(node.name if isinstance(node, exp.Anonymous) else node.sql_name())
        for tree in trees if tree is not None for node in tree.find_all(exp.Func)
    )


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=True, allow_nan=False, separators=(",", ":"))


def _sql_hash(sql: str) -> str:
    return sha256(sql.encode("utf-8")).hexdigest()


def item_hash(item: GoldenItem) -> str:
    return sha256(_json(asdict(item)).encode("ascii")).hexdigest()


def _hash_key(value: Any) -> object:
    if isinstance(value, Enum):
        return ["special", value.name]
    if isinstance(value, tuple):
        return ["tuple", list(map(_hash_key, value))]
    if isinstance(value, frozenset):
        return ["map", sorted(_json(_hash_key(item)) for item in value)]
    if isinstance(value, (int, float, Decimal)):
        finite = value.is_finite() if isinstance(value, Decimal) else isinstance(value, int) or isfinite(value)
        if finite:
            return ["number", *value.as_integer_ratio()]
        return ["number", "-inf" if value < 0 else "inf"]
    return encode_value(value)


def _result_hash(result: ExecResult) -> dict[str, str] | None:
    if not result.ok:
        return None
    row_hashes = [
        sha256(_json([_hash_key(normalize_value(cell, 0)) for cell in row]).encode("ascii")).digest()
        for row in result.rows
    ]
    prefix = str(len(result.columns)).encode("ascii") + b":"

    def digest(hashes: list[bytes]) -> str:
        checksum = sha256(prefix)
        for row_hash in hashes:
            checksum.update(row_hash)
        return checksum.hexdigest()

    return {"ordered": digest(row_hashes), "unordered": digest(sorted(row_hashes))}


def same_result(gold_sql: str, a: ExecResult, b: ExecResult, cfg: ScoringConfig) -> bool:
    """Compare two executions of a gold query with scoring semantics."""
    equal, _ = compare(a, b, ordered=row_order_matters(gold_sql, cfg), cfg=cfg)
    return equal


@dataclass(frozen=True)
class Snapshot:
    path: Path
    manifest: Record

    def matching_ids(self, items: Sequence[GoldenItem], *, successful_only: bool = False) -> set[str]:
        entries = {row["id"]: row for row in self.manifest["items"] if row["ok"] or not successful_only}
        return {item.id for item in items if item.id in entries and _matches(entries[item.id], item)}

    def records(self) -> Iterator[Record]:
        try:
            with gzip.open(self.path / "results.jsonl.gz", "rt", encoding="utf-8") as source:
                for line in source:
                    row = json.loads(line)
                    if not isinstance(row, dict) or not isinstance(row.get("id"), str):
                        raise ValueError("Snapshot result has no question ID")
                    yield row
        except (EOFError, ValueError):
            raise SnapshotError("Active gold snapshot has unreadable results") from None

    def matching_results(self, items: Sequence[GoldenItem], ids: set[str]) -> Iterator[tuple[GoldenItem, ExecResult]]:
        pending = {item.id: item for item in items if item.id in ids}
        if not pending:
            return
        with closing(self.records()) as records:
            for row in records:
                if (item := pending.get(row["id"])) is not None:
                    if not _matches(row, item):
                        raise SnapshotError("Active gold snapshot manifest and results disagree")
                    del pending[item.id]
                    yield item, execution_result(row)
                    if not pending:
                        return
        raise SnapshotError("Active gold snapshot is missing one or more result records")


def _matches(row: Record, item: GoldenItem) -> bool:
    return row["db_host"] == item.db_host and row["gold_sql_hash"] == _sql_hash(item.gold_sql)


def load_current(root: Path = DEFAULT_SNAPSHOTS_DIR) -> Snapshot | None:
    try:
        snapshot_id = (root / "current").read_text(encoding="ascii").strip()
    except FileNotFoundError:
        return None
    if not _ID.fullmatch(snapshot_id):
        raise SnapshotError("Invalid active gold snapshot ID")
    path = root / snapshot_id
    try:
        manifest = json.loads((path / "manifest.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise SnapshotError("Active gold snapshot is missing its manifest") from None
    if (not isinstance(manifest, dict) or manifest.get("snapshot_id") != snapshot_id
            or not isinstance(manifest.get("items"), list) or len(manifest["items"]) != manifest.get("item_count")):
        raise SnapshotError("Invalid active gold snapshot manifest")
    return Snapshot(path, manifest)


def activate_snapshot(snapshot_id: str, root: Path = DEFAULT_SNAPSHOTS_DIR) -> None:
    if not _ID.fullmatch(snapshot_id) or not (root / snapshot_id / "manifest.json").is_file():
        raise SnapshotError("Gold snapshot does not exist")
    with TemporaryDirectory(dir=root) as temp:
        pointer = Path(temp) / "current"
        pointer.write_text(snapshot_id + "\n", encoding="ascii")
        pointer.replace(root / "current")


def execution_result(row: Record) -> ExecResult:
    return ExecResult(
        ok=row["ok"], columns=row["columns"], rows=decode_value(row["rows"]),
        ms=row["ms"], error=row["error"], error_type=row["error_type"], column_types=row["column_types"],
        error_category=row.get("error_category"), error_code=row.get("error_code"), error_name=row.get("error_name"),
    )


def _dataset(config: Config) -> DatasetRead:
    dataset = read_dataset(config.dataset.path, config.dataset.field_map)
    if dataset.errors:
        raise ConfigError(f"Golden dataset has {len(dataset.errors)} error(s). {dataset.errors[0]}")
    return dataset


def _execute(item: GoldenItem, config: Config, executor: Executor) -> ExecResult:
    result = executor.execute(item.db_host, item.gold_sql)
    if result.ok and len(result.rows) > int(config.clickhouse.max_result_rows):
        return ExecResult(
            False, ms=result.ms, error="too_many_rows: ClickHouse exceeded max_result_rows",
            error_type="gold_error", error_category="too_many_rows",
        )
    return result if result.ok else replace(result, error_type="gold_error")


def check_gold(
    item: GoldenItem, config: Config, executor: Executor, *,
    check_cancel: Callable[[], None] | None = None,
) -> tuple[ExecResult, list[str]]:
    first = _execute(item, config, executor)
    if check_cancel is not None:
        check_cancel()
    second = _execute(item, config, executor)
    warnings = []
    if (first.ok or second.ok) and not same_result(item.gold_sql, first, second, config.scoring):
        warnings.append("nondeterministic")
    if uses_volatile_functions(item.gold_sql):
        warnings.append("volatile_sql")
    if first.ok and not first.rows:
        warnings.append("zero_rows")
    if first.ok and len(first.rows) > _WARNING_ROWS:
        warnings.append("many_rows")
    return first, warnings


def _package_versions() -> dict[str, str]:
    packages = {}
    for package in ("nl2sql_bench", "clickhouse-connect", "sqlglot"):
        try:
            packages[package] = version(package)
        except PackageNotFoundError:
            continue
    return packages


def create_snapshot(
    config: Config, executor: Executor, *, root: Path = DEFAULT_SNAPSHOTS_DIR,
    ids: Sequence[str] | None = None, on_progress: Callable[[Record], None] | None = None,
    should_cancel: Callable[[], bool] | None = None,
) -> Record:
    return _build_snapshot(config, executor, root, ids, on_progress, should_cancel)


def refresh_snapshot(
    config: Config, executor: Executor, ids: Sequence[str], *,
    root: Path = DEFAULT_SNAPSHOTS_DIR, expected_hash: str | None = None,
    on_progress: Callable[[Record], None] | None = None,
    should_cancel: Callable[[], bool] | None = None,
) -> Record:
    previous = load_current(root)
    if previous and Path(previous.manifest["dataset_path"]).resolve() != Path(config.dataset.path).resolve():
        previous = None
    return _build_snapshot(
        config, executor, root, ids, on_progress, should_cancel,
        previous=previous, refresh=True, expected_hash=expected_hash,
    )


def _build_snapshot(
    config: Config, executor: Executor, root: Path, ids: Sequence[str] | None,
    on_progress: Callable[[Record], None] | None, should_cancel: Callable[[], bool] | None, *,
    previous: Snapshot | None = None, refresh: bool = False, expected_hash: str | None = None,
) -> Record:
    dataset = _dataset(config)
    original_hash = dataset.digest
    if expected_hash is not None and original_hash != expected_hash:
        raise SnapshotError("Golden dataset changed before snapshot creation")
    all_items = dataset.items
    items = all_items
    if ids is not None:
        wanted = set(ids)
        items = [item for item in all_items if item.id in wanted]
        if len(items) != len(wanted):
            raise ConfigError("Snapshot selection contains unknown question IDs")
    if not items and not refresh:
        raise ConfigError("Select at least one question for the gold snapshot")

    require_resolved(config.clickhouse.max_result_rows)
    databases = {item.db_host: config.clickhouse.profile_for(item.db_host).database for item in items}
    require_resolved(databases)
    retained = {}
    if previous is not None:
        selected = {item.id for item in items}
        by_id = {item.id: item for item in all_items if item.id not in selected}
        retained = {
            entry["id"]: entry for entry in previous.manifest["items"]
            if (item := by_id.get(entry["id"])) is not None and _matches(entry, item)
        }
        for entry in retained.values():
            if config.clickhouse.profile_for(entry["db_host"]).database != entry["database"]:
                raise SnapshotError("ClickHouse 데이터베이스가 바뀌었습니다. 골든셋을 다시 불러오세요.")
            databases[entry["db_host"]] = entry["database"]
    redact = secret_pattern(asdict(config))
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    entries: list[Record] = []

    def check_cancel() -> None:
        if should_cancel is not None and should_cancel():
            raise SnapshotCancelled

    with TemporaryDirectory(prefix=".snapshot-", dir=root) as temp:
        staging = Path(temp)
        with gzip.open(staging / "results.jsonl.gz", "wt", encoding="utf-8") as output:
            if previous is not None and retained:
                with closing(previous.records()) as records:
                    for row in records:
                        check_cancel()
                        if (entry := retained.pop(row["id"], None)) is not None:
                            if any(row[key] != entry[key] for key in ("db_host", "gold_sql_hash", "database")):
                                raise SnapshotError("Active gold snapshot manifest and results disagree")
                            entries.append(entry)
                            output.write(_json(row) + "\n")
                if retained:
                    raise SnapshotError("Active gold snapshot is missing one or more result records")
            for done, item in enumerate(items, start=1):
                check_cancel()
                executed_at = datetime.now(UTC).isoformat()
                first, warnings = check_gold(item, config, executor, check_cancel=check_cancel)

                entry = {
                    "id": item.id, "db_host": item.db_host, "database": databases[item.db_host],
                    "gold_sql_hash": _sql_hash(item.gold_sql), "item_hash": item_hash(item), "ok": first.ok,
                    "error": mask_secrets(first.error, redact=redact), "error_type": first.error_type,
                    "error_category": first.error_category, "error_code": first.error_code,
                    "error_name": first.error_name,
                    "warnings": warnings,
                }
                entries.append(entry)
                output.write(_json({
                    **entry, "columns": list(first.columns), "column_types": list(first.column_types),
                    "rows": [[encode_value(cell) for cell in row] for row in first.rows],
                    "row_count": len(first.rows), "result_hash": _result_hash(first),
                    "order_sensitive": row_order_matters(item.gold_sql, config.scoring),
                    "ms": first.ms, "executed_at": executed_at,
                }) + "\n")
                if on_progress is not None:
                    on_progress({
                        "phase": "snapshot", "id": item.id, "status": "ok" if first.ok else "error",
                        "done": done, "total": len(items),
                    })

        check_cancel()
        ok = sum(entry["ok"] for entry in entries)
        manifest = {
            "dataset_path": config.dataset.path, "dataset_hash": original_hash, "item_count": len(entries), "success_count": ok,
            "failure_count": len(entries) - ok, "warning_count": sum(bool(entry["warnings"]) for entry in entries),
            "databases": databases, "package_versions": _package_versions(), "items": entries,
        }
        while True:
            check_cancel()
            if dataset_hash(config.dataset.path) != original_hash:
                raise SnapshotError("Golden dataset changed during snapshot creation")
            completed = datetime.now(UTC)
            snapshot_id = completed.strftime("%Y%m%d-%H%M%S")
            manifest.update(snapshot_id=snapshot_id, created_at=completed.isoformat())
            (staging / "manifest.json").write_text(_json(manifest) + "\n", encoding="utf-8")
            try:
                staging.rename(root / snapshot_id)
            except OSError as exc:
                if exc.errno not in {EEXIST, ENOTEMPTY}:
                    raise
                sleep(1 - completed.microsecond / 1_000_000)
            else:
                break
        activate_snapshot(snapshot_id, root)
    return manifest


def verify_snapshot(config: Config, executor: Executor, *, root: Path = DEFAULT_SNAPSHOTS_DIR) -> Record:
    snapshot = load_current(root)
    if snapshot is None:
        raise SnapshotError("No active gold snapshot. Create a snapshot first.")
    require_resolved(config.clickhouse.max_result_rows)
    items = {item.id: item for item in _dataset(config).items}
    changed = []
    checked = 0
    for row in snapshot.records():
        checked += 1
        item = items.get(row["id"])
        if item is None or not _matches(row, item):
            reason = "gold_changed"
        else:
            live = _execute(item, config, executor)
            if not live.ok:
                reason = "execution_failed"
            elif not same_result(item.gold_sql, execution_result(row), live, config.scoring):
                reason = "result_changed"
            else:
                continue
        changed.append({"id": row["id"], "reason": reason})
    if checked != snapshot.manifest["item_count"]:
        raise SnapshotError("Active gold snapshot has a different result count than its manifest")
    return {"snapshot_id": snapshot.manifest["snapshot_id"], "checked": checked, "changed": changed}
