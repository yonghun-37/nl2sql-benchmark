import json
import os
import re
from codecs import BOM_UTF8
from collections.abc import Callable, Collection, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from stat import S_IMODE
from tempfile import TemporaryDirectory
from typing import Any, BinaryIO, Literal

from sqlglot import exp, parse
from sqlglot.errors import SqlglotError

from nl2sql_bench.config import ConfigError, DatasetConfig, mask_secrets
from nl2sql_bench.dataset import (
    DatasetRecord, ITEM_FIELDS, dataset_fields, dataset_revision, open_dataset, parse_dataset_lines,
)
from nl2sql_bench.executor.guard import SQLGuardError, guard_sql
from nl2sql_bench.pipeline.locking import acquire_file_lock, repair_jsonl_tail
from nl2sql_bench.types import GoldenItem

type Record = dict[str, Any]
type Operation = Literal["edit", "add", "delete"]
_EDIT_FIELDS = tuple(name for name in ITEM_FIELDS if name != "id")
_CONFLICT = "파일이 다른 곳에서 바뀌었습니다. 다시 불러오세요."
_SPACE = re.compile(r"[ \t\r\n]*")


class DatasetConflict(ConfigError):
    pass


class ItemNotFound(ConfigError):
    pass


def required_text(value: object, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{field}: 비어 있지 않은 문자열을 입력하세요.")
    return value


def parse_select(sql: str) -> exp.Query:
    try:
        guard_sql(sql)
    except SQLGuardError as exc:
        raise ConfigError(f"읽기 전용 SQL 검사 실패 · {exc}") from None
    try:
        parsed = parse(sql, read="clickhouse")
    except (SqlglotError, RecursionError, ValueError):
        raise ConfigError("ClickHouse SQL 문법을 확인하세요.") from None
    queries = [node for node in parsed if node is not None and not isinstance(node, exp.Semicolon)]
    if len(queries) != 1:
        raise ConfigError("단일 SELECT 또는 WITH SELECT 쿼리를 입력하세요.")
    query = queries[0]
    if not isinstance(query, exp.Query) or query.find(exp.Select) is None:
        raise ConfigError("단일 SELECT 또는 WITH SELECT 쿼리를 입력하세요.")
    if any(not select.expressions or select.args.get("into") for select in query.find_all(exp.Select)):
        raise ConfigError("SELECT 식을 입력하고 INTO 절을 제거하세요.")
    for node in parsed:
        if isinstance(node, exp.Semicolon):
            query.add_comments(node.comments)
    return query


def _json_line(row: Record, newline: bytes = b"\n") -> bytes:
    return json.dumps(row, ensure_ascii=True, allow_nan=False, separators=(",", ":")).encode("ascii") + newline


def _audit_key(value: str) -> str:
    return sha256(value.encode("utf-8", errors="surrogatepass")).hexdigest()


def _ending(line: bytes) -> bytes:
    if line.endswith(b"\r\n"):
        return b"\r\n"
    return b"\n" if line.endswith(b"\n") else b""


def _replace_fields(line: bytes, changes: dict[str, str]) -> bytes:
    """Replace named value tokens in a validated object without rounding or rewriting its other values."""
    text = line.decode("utf-8")
    decode = json.JSONDecoder().raw_decode
    spans: dict[str, tuple[int, int]] = {}

    def skip_space(offset: int) -> int:
        match = _SPACE.match(text, offset)
        assert match is not None
        return match.end()

    offset = skip_space(0) + 1  # Opening brace.
    last_value = offset
    while text[key_start := skip_space(offset)] != "}":
        key, key_end = decode(text, key_start)
        start = skip_space(skip_space(key_end) + 1)  # Colon.
        _, last_value = decode(text, start)
        spans[key] = start, last_value
        delimiter = skip_space(last_value)
        if text[delimiter] == "}":
            break
        offset = delimiter + 1

    replacements = [(*spans[key], json.dumps(value)) for key, value in changes.items() if key in spans]
    additions = [f"{json.dumps(key)}:{json.dumps(value)}" for key, value in changes.items() if key not in spans]
    if additions:
        replacements.append((last_value, last_value, ("," if spans else "") + ",".join(additions)))
    for start, end, replacement in sorted(replacements, reverse=True):
        text = text[:start] + replacement + text[end:]
    return text.encode("utf-8")


@contextmanager
def _locked_file(path: Path) -> Iterator[BinaryIO]:
    if path.is_symlink():
        raise OSError("Invalid golden edit lock or audit path")
    with os.fdopen(os.open(path, os.O_CREAT | os.O_RDWR, 0o600), "r+b", buffering=0) as file:
        acquire_file_lock(file)
        yield file


@dataclass(frozen=True)
class DatasetFile:
    path: Path
    fields: dict[str, str]
    data: bytes
    mtime_ns: int
    mode: int
    digest: str

    @property
    def revision(self) -> str:
        return dataset_revision(self.path, self.fields, self.mtime_ns, self.digest)


@dataclass
class EditorDataset:
    file: DatasetFile
    lines: list[bytes]
    records: dict[str, DatasetRecord]
    errors: list[str]

    def require_writable(self) -> None:
        if self.errors:
            raise ConfigError(f"골든셋을 읽기 전용으로 열었습니다. {self.errors[0]}")

    def item(self, qid: str) -> GoldenItem:
        if qid not in self.records:
            raise ItemNotFound("골든셋 문항을 찾을 수 없습니다.")
        return self.records[qid][1]


class GoldenEditor:
    def __init__(self, config: Callable[[], DatasetConfig], audit: Path, difficulties: list[str]) -> None:
        self.config = config
        self.audit = audit
        self.difficulties = difficulties
        self.backed_up_sessions: set[tuple[Path, str]] = set()

    def selection(self) -> tuple[Path, dict[str, str]]:
        config = self.config()
        return Path(config.path), dataset_fields(config.field_map)

    def _file(self, path: Path, fields: dict[str, str]) -> DatasetFile:
        with open_dataset(path) as file:
            before = os.fstat(file.fileno())
            data = file.read()
            after = os.fstat(file.fileno())
        if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
            raise DatasetConflict(_CONFLICT)
        return DatasetFile(path, fields, data, after.st_mtime_ns, S_IMODE(after.st_mode), sha256(data).hexdigest())

    def _read(self, path: Path, fields: dict[str, str]) -> EditorDataset:
        original = self._file(path, fields)
        lines = list(BytesIO(original.data.removeprefix(BOM_UTF8)))
        records, errors = parse_dataset_lines(lines, fields)
        return EditorDataset(original, lines, {record[1].id: record for record in records}, errors)

    def read(self, revision: str | None = None) -> EditorDataset:
        dataset = self._read(*self.selection())
        if revision is not None and revision != dataset.file.revision:
            raise DatasetConflict(_CONFLICT)
        return dataset

    def recent_edits(self, dataset_path: Path, candidates: Collection[str], after: str = "") -> set[str]:
        try:
            with self.audit.open("rb") as source:
                acquire_file_lock(source)
                path = str(dataset_path)
                path_key = _audit_key(path)
                ids_by_key = {_audit_key(qid): qid for qid in candidates}
                ids = set()
                for line in source:
                    if not line.endswith(b"\n"):
                        break
                    row = json.loads(line)
                    if row.get("operation") == "pin_ids":
                        continue
                    stored_key = row.get("dataset_path_key")
                    same_path = stored_key == path_key if stored_key else row["dataset_path"] == path
                    if same_path and row["time"] > after:
                        qid = ids_by_key.get(row["id_key"]) if "id_key" in row else row["id"]
                        if qid is not None:
                            ids.add(qid)
                return ids
        except FileNotFoundError:
            return set()

    def _backup(self, path: Path, data: bytes) -> None:
        prefix = path.name + ".bak-"
        backups = sorted(
            candidate for candidate in path.parent.iterdir()
            if candidate.name.startswith(prefix) and re.fullmatch(r"\d{8}-\d{6}", candidate.name[len(prefix):])
        )
        stamp = datetime.now(UTC)
        if backups:
            last = datetime.strptime(backups[-1].name[len(prefix):], "%Y%m%d-%H%M%S").replace(tzinfo=UTC)
            stamp = max(stamp, last + timedelta(seconds=1))
        backup = path.with_name(prefix + stamp.strftime("%Y%m%d-%H%M%S"))
        with os.fdopen(os.open(backup, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as file:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
        for expired in backups[:-9]:
            expired.unlink()

    @contextmanager
    def _writable(self, revision: str | None) -> Iterator[EditorDataset]:
        path, fields = self.selection()
        if not path.is_file():
            self._file(path, fields)
        with _locked_file(path.with_name(path.name + ".lock")):
            dataset = self._read(path, fields)
            if revision is not None and revision != dataset.file.revision:
                raise DatasetConflict(_CONFLICT)
            dataset.require_writable()
            yield dataset

    def mutate(
        self, operation: Operation, qid: str, body: Record, *, redaction: Callable[[], re.Pattern[str] | None],
    ) -> Record:
        revision = required_text(body.get("revision"), "revision")
        session = required_text(body.get("session", "server"), "session")
        with self._writable(revision) as dataset:
            if operation == "add" and qid in dataset.records:
                raise DatasetConflict("이미 있는 문항 ID입니다.")
            old = None if operation == "add" else dataset.item(qid)
            content, entry = self._change(dataset, operation, qid, old, body)
            updated = self._publish(dataset.file, content, operation, {**entry, "id": qid}, session, redaction)
            return {"id": qid, "revision": updated.revision, "dataset_hash": updated.digest}

    def pin_ids(
        self, revision: str | None = None, *, redaction: Callable[[], re.Pattern[str] | None],
        session: str = "server",
    ) -> Record:
        with self._writable(revision) as dataset:
            id_key = dataset.file.fields["id"]
            ids = []
            for number, item, row in dataset.records.values():
                if id_key not in row:
                    dataset.lines[number - 1] = _replace_fields(dataset.lines[number - 1], {id_key: item.id})
                    ids.append(item.id)
            bom = BOM_UTF8 if dataset.file.data.startswith(BOM_UTF8) else b""
            updated = self._publish(dataset.file, bom + b"".join(dataset.lines), "pin_ids",
                                    {"ids": ids, "changed_fields": [id_key]},
                                    session, redaction)
            return {"pinned_count": len(ids), "revision": updated.revision, "dataset_hash": updated.digest}

    def _publish(
        self, original: DatasetFile, content: bytes, operation: Operation | Literal["pin_ids"],
        entry: Record, session: str, redaction: Callable[[], re.Pattern[str] | None],
    ) -> DatasetFile:
        if content == original.data:
            return original
        path, fields = original.path, original.fields
        digest = sha256(content).hexdigest()
        details = {**entry, "dataset_path": str(path)}
        safe_details = mask_secrets(details, redact=redaction())
        for key in ("dataset_path", "id"):
            if key in details and safe_details[key] != details[key]:
                safe_details[f"{key}_key"] = _audit_key(details[key])
        audit_row = {
            **safe_details, "time": datetime.now(UTC).isoformat(),
            "operation": operation, "old_dataset_hash": original.digest, "new_dataset_hash": digest,
        }
        self.audit.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with TemporaryDirectory(prefix=".golden-", dir=path.parent) as staging:
            temporary = Path(staging) / path.name
            with temporary.open("wb") as output:
                output.write(content)
                output.flush()
                os.fsync(output.fileno())
            temporary.chmod(original.mode)
            if (path, session) not in self.backed_up_sessions:
                self._backup(path, original.data)
            with _locked_file(self.audit) as audit:
                start = repair_jsonl_tail(audit)
                try:
                    line = _json_line(audit_row)
                    if audit.write(line) != len(line):
                        raise OSError("Incomplete golden edit audit write")
                    os.fsync(audit.fileno())
                    if self.selection() != (path, fields) or self._file(path, fields).revision != original.revision:
                        raise DatasetConflict(_CONFLICT)
                    mtime = temporary.stat().st_mtime_ns
                    temporary.replace(path)
                except BaseException:
                    audit.truncate(start)
                    os.fsync(audit.fileno())
                    raise
        self.backed_up_sessions.add((path, session))
        return replace(original, mtime_ns=mtime, digest=digest)

    def _change(
        self, dataset: EditorDataset, operation: Operation, qid: str, old: GoldenItem | None, body: Record,
    ) -> tuple[bytes, Record]:
        fields = dataset.file.fields
        id_key = fields["id"]
        lines = dataset.lines
        bom = BOM_UTF8 if dataset.file.data.startswith(BOM_UTF8) else b""
        entry: Record = {}
        if operation == "delete":
            number, item, record = dataset.records[qid]
            entry.update(changed_fields=list(record), old_sql=item.gold_sql, new_sql=None)
            # Automatic IDs depend on line numbers. Persist just the IDs that would shift.
            for later, automatic, row in dataset.records.values():
                if later > number and id_key not in row:
                    lines[later - 1] = _replace_fields(lines[later - 1], {id_key: automatic.id})
            del lines[number - 1]
        else:
            values = {
                name: required_text(body.get(name, getattr(old, name, None)), name) for name in _EDIT_FIELDS
            }
            if values["difficulty"] not in self.difficulties and (old is None or values["difficulty"] != old.difficulty):
                raise ConfigError("설정된 난이도를 선택하세요.")
            parse_select(values["gold_sql"])
            changed = {fields[name]: value for name, value in values.items() if value != getattr(old, name, None)}
            if not changed:
                return dataset.file.data, {}
            if fields["gold_sql"] in changed:
                entry.update(old_sql=old.gold_sql if old else None, new_sql=values["gold_sql"])
            if old is None:
                newline = next((end for line in lines if (end := _ending(line))), b"\n")
                last_ending = _ending(lines[-1]) if lines else newline
                if lines and not last_ending:
                    lines[-1] += newline
                changed = {id_key: qid, **changed}
                lines.append(_json_line(changed, last_ending))
            else:
                number, _, _ = dataset.records[qid]
                lines[number - 1] = _replace_fields(lines[number - 1], changed)
            entry["changed_fields"] = list(changed)
        return bom + b"".join(lines), entry
