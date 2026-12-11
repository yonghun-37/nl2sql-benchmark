import asyncio
import re
from collections.abc import Callable
from contextlib import closing
from dataclasses import asdict
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from urllib.parse import unquote_to_bytes

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from sqlglot.errors import SqlglotError

from nl2sql_bench.config import Config, ConfigError, mask_secrets, secret_pattern
from nl2sql_bench.gold.editor import EditorDataset, GoldenEditor, Record, parse_select, required_text
from nl2sql_bench.gold.snapshot import Snapshot, check_gold, execution_result, item_hash, load_current
from nl2sql_bench.report.load import is_scored
from nl2sql_bench.scoring.compare import row_order_matters
from nl2sql_bench.scoring.preview import result_preview
from nl2sql_bench.scoring.sql_norm import has_top_level_order_by
from nl2sql_bench.types import GoldenItem
from nl2sql_bench.web.jobs import ACTIVE, ExecutorFactory, JobManager
from nl2sql_bench.web.runs import read_item, read_metadata, result_states, run_outcome
from nl2sql_bench.web.storage import InvalidRunPath, artifact, run_directories

_WARNING_BADGES = {"zero_rows", "nondeterministic", "volatile_sql"}


@lru_cache(maxsize=64)
def _grades(directory: Path, version: tuple[int, int, int, int]) -> dict[str, bool]:
    return {row["id"]: row["ex"] for row in result_states(directory) if is_scored(row)}


def _always_wrong(runs: Path) -> set[str]:
    wrong: set[str] = set()
    correct: set[str] = set()
    for directory in run_directories(runs):
        try:
            stat = artifact(directory, "results.jsonl").stat()
            for qid, ex in _grades(directory, (stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)).items():
                (correct if ex else wrong).add(qid)
        except (OSError, InvalidRunPath, ValueError):
            continue
    return wrong - correct


def mask_snapshot_event(record: Record, redact: re.Pattern[str] | None) -> Record:
    if "error" in record:
        return {**record, "error": mask_secrets(record["error"], redact=redact)}
    return record


def _snapshot_result(snapshot: Snapshot, qid: str, redact: re.Pattern[str] | None) -> Record | None:
    with closing(snapshot.records()) as records:
        for row in records:
            if row["id"] == qid:
                result = execution_result({**row, "rows": row["rows"][:20]})
                return {
                    "snapshot_id": snapshot.manifest["snapshot_id"], "executed_at": row["executed_at"],
                    "row_count": row["row_count"], "ms": row["ms"], "preview": result_preview(result, redact),
                    "warnings": row["warnings"], "error": mask_secrets(result.error, redact=redact),
                    "order_sensitive": row["order_sensitive"],
                    "ok": result.ok,
                }
    return None


def golden_routes(
    editor: GoldenEditor, root: Path, snapshots: Path, manager: JobManager,
    scoring_config: Callable[[], Config], executor_factory: ExecutorFactory,
    redaction: Callable[[], re.Pattern[str] | None],
) -> APIRouter:
    router = APIRouter(prefix="/api/golden")

    def active_snapshot(dataset_path: Path) -> Snapshot | None:
        snapshot = load_current(snapshots)
        if snapshot is not None and Path(snapshot.manifest["dataset_path"]).resolve() == dataset_path:
            return snapshot
        return None

    def snapshot_state(dataset: EditorDataset, snapshot: Snapshot | None) -> tuple[dict[str, Record], set[str]]:
        if snapshot is None:
            return {}, editor.recent_edits(dataset.file.path, dataset.records.keys()) & dataset.records.keys()
        entries = {row["id"]: row for row in snapshot.manifest["items"]}
        edited = editor.recent_edits(
            dataset.file.path, entries.keys() | dataset.records.keys(), snapshot.manifest["created_at"],
        )
        matching = snapshot.matching_ids([item for _, item, _ in dataset.records.values()])
        clickhouse = scoring_config().clickhouse
        matching = {
            qid for qid in matching
            if clickhouse.profile_for(dataset.item(qid).db_host).database == entries[qid]["database"]
        }
        changed = (entries.keys() - matching) | edited
        for qid in entries.keys() & dataset.records.keys():
            if qid not in matching:
                continue
            if (fingerprint := entries[qid].get("item_hash")) is not None:
                if fingerprint == item_hash(dataset.item(qid)):
                    changed.discard(qid)
                else:
                    changed.add(qid)
        return entries, changed

    def detail(qid: str) -> JSONResponse:
        dataset = editor.read()
        item = dataset.item(qid)
        snapshot = active_snapshot(dataset.file.path)
        entries, changed = snapshot_state(dataset, snapshot)
        result = _snapshot_result(snapshot, qid, redaction()) if snapshot is not None and qid in entries else None
        return JSONResponse({
            **asdict(item), "extra": mask_secrets(item.extra), "revision": dataset.file.revision,
            "result": result, "changed": qid in changed,
        })

    def history(qid: str) -> JSONResponse:
        dataset = editor.read()
        dataset.item(qid)
        history_rows = []
        redact = redaction()
        for directory in run_directories(root):
            try:
                row = read_item(directory, "results.jsonl", qid)
                if row is None:
                    continue
                summary, metadata = read_metadata(directory)
                meta = (summary or {}).get("meta", {})
                metadata = metadata or {}
                digest = meta.get("dataset_hash") or metadata.get("dataset_hash")
                sql = mask_secrets(row.get("pred_sql"), redact=secret_pattern((summary, metadata)))
                history_rows.append({
                    "run_id": directory.name, "system": meta.get("system") or metadata.get("system"),
                    "date": meta.get("finished_at") or meta.get("started_at") or metadata.get("started_at"),
                    "outcome": run_outcome(row), "pred_sql": mask_secrets(sql, redact=redact),
                    "different_gold": bool(digest and digest != dataset.file.digest),
                })
            except (OSError, InvalidRunPath, ValueError):
                continue
        return JSONResponse(sorted(history_rows, key=lambda row: row["date"] or "", reverse=True))

    @router.get("")
    def list_golden(qid: str | None = None, include_history: bool = False) -> JSONResponse:
        if qid is not None:
            return history(qid) if include_history else detail(qid)
        dataset = editor.read()
        entries, changed = snapshot_state(dataset, active_snapshot(dataset.file.path))
        wrong = _always_wrong(root)
        items = []
        for qid, (_, item, _) in dataset.records.items():
            entry = entries.get(qid)
            badges = [name for name in (entry or {}).get("warnings", []) if name in _WARNING_BADGES]
            if entry is None or not entry["ok"]:
                badges.insert(0, "snapshot_missing")
            if qid in changed:
                badges.append("changed")
            if qid in wrong:
                badges.append("all_wrong")
            items.append({
                "id": qid, "question": item.question, "gold_sql": item.gold_sql, "difficulty": item.difficulty,
                "db_host": item.db_host, "badges": badges,
            })
        job = manager.snapshot_job
        return JSONResponse({
            "items": items, "difficulties": editor.difficulties, "errors": dataset.errors,
            "readonly": bool(dataset.errors), "revision": dataset.file.revision, "dataset_hash": dataset.file.digest,
            "refresh_needed": bool(changed),
            "job": mask_snapshot_event(job.record(), redaction()) if job is not None and job.status in ACTIVE else None,
        })

    @router.post("", status_code=201)
    def add(body: Record) -> JSONResponse:
        qid = required_text(body.get("id"), "id")
        return JSONResponse(editor.mutate("add", qid, body, redaction=redaction), status_code=201)

    @router.post("/format")
    def format_query(body: Record) -> JSONResponse:
        query = parse_select(required_text(body.get("gold_sql"), "gold_sql"))
        try:
            sql = query.sql(dialect="clickhouse", pretty=True)
        except SqlglotError:
            raise ConfigError("ClickHouse SQL을 정렬할 수 없습니다.") from None
        return JSONResponse({"gold_sql": sql})

    @router.post("/run-sql")
    def run_sql(body: Record) -> JSONResponse:
        sql = required_text(body.get("gold_sql"), "gold_sql")
        host = required_text(body.get("db_host"), "db_host")
        parse_select(sql)
        effective = scoring_config()
        executed_at = datetime.now(UTC).isoformat()
        result, warnings = check_gold(
            GoldenItem("", "", sql, host, "", {}), effective, executor_factory(effective.clickhouse),
        )
        redact = redaction()
        return JSONResponse({
            "ok": result.ok, "preview": result_preview(result, redact), "row_count": len(result.rows),
            "ms": result.ms, "executed_at": executed_at, "error": mask_secrets(result.error, redact=redact),
            "warnings": warnings,
            "has_order_by": has_top_level_order_by(sql), "order_sensitive": row_order_matters(sql, effective.scoring),
        })

    @router.post("/refresh", status_code=202)
    async def refresh(body: Record) -> JSONResponse:
        def selection() -> tuple[list[str], str, tuple[Path, dict[str, str]]]:
            dataset = editor.read(required_text(body.get("revision"), "revision"))
            dataset.require_writable()
            _, changed = snapshot_state(dataset, active_snapshot(dataset.file.path))
            if not changed:
                raise HTTPException(409, "스냅샷을 갱신할 변경사항이 없습니다.")
            return (
                [qid for qid in dataset.records if qid in changed], dataset.file.digest,
                (dataset.file.path, dataset.file.fields),
            )

        ids, digest, selected = await asyncio.to_thread(selection)
        if manager.snapshot_job is not None and manager.snapshot_job.status in ACTIVE:
            raise HTTPException(409, "정답 스냅샷 작업이 이미 대기 중이거나 실행 중입니다.")
        return JSONResponse(
            manager.enqueue_snapshot(ids=ids, dataset_hash=digest, dataset_selection=selected).record(),
            status_code=202,
        )

    @router.get("/{qid:path}/history")
    def item_history(qid: str, request: Request) -> JSONResponse:
        # A slash encoded inside an ID is distinct from the literal history route suffix.
        segment = request.scope.get("raw_path", b"").rsplit(b"/", 1)[-1]
        if unquote_to_bytes(segment).endswith(b"/history"):
            return detail(f"{qid}/history")
        return history(qid)

    @router.get("/{qid:path}")
    def item_detail(qid: str) -> JSONResponse:
        return detail(qid)

    @router.put("")
    @router.put("/{qid:path}")
    def update(qid: str, body: Record) -> JSONResponse:
        return JSONResponse(editor.mutate("edit", qid, body, redaction=redaction))

    @router.delete("")
    @router.delete("/{qid:path}")
    def delete(qid: str, revision: str, session: str = "server") -> JSONResponse:
        return JSONResponse(editor.mutate("delete", qid, {"revision": revision, "session": session}, redaction=redaction))

    return router
