import asyncio
import json
import re
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from dataclasses import asdict, replace
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock
from typing import Any, Literal
from uuid import uuid4
from zipfile import ZIP_DEFLATED, ZipFile

from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles

from nl2sql_bench.ch_settings import merge_clickhouse, read_profiles
from nl2sql_bench.config import ClickHouseConfig, Config, ConfigError, load_config, mask_secrets, secret_pattern
from nl2sql_bench.dataset import DatasetUnavailable, dataset_hash, load_dataset, open_dataset, read_dataset
from nl2sql_bench.dataset_settings import effective_dataset
from nl2sql_bench.executor.clickhouse import ClickHouseExecutor, Executor
from nl2sql_bench.gold.editor import DatasetConflict, GoldenEditor, ItemNotFound
from nl2sql_bench.gold.snapshot import DEFAULT_SNAPSHOTS_DIR, SnapshotError, load_current, verify_snapshot
from nl2sql_bench.judge_settings import judge_entry, judge_status, read_judge_settings
from nl2sql_bench.leakage import read_hits
from nl2sql_bench.mcp_client import MCPError
from nl2sql_bench.pipeline.evaluate import evaluation_items
from nl2sql_bench.pipeline.generate import SystemFactory, pin_prompt
from nl2sql_bench.pipeline.judge import SAME_MODEL_WARNING, JudgeBusy, ReviewConflict, review_item
from nl2sql_bench.prompts import PromptStore, read_prompt
from nl2sql_bench.report.export import export_runs
from nl2sql_bench.report.ledger import LEDGER_NAME, read_ledger
from nl2sql_bench.report.load import Record, load_runs
from nl2sql_bench.run_spec import benchmark_items, prepare_run
from nl2sql_bench.scoring.judge import JUDGE_FILE, REVIEW_FILE, item_judgment, read_records
from nl2sql_bench.scoring.metrics import order_difficulties
from nl2sql_bench.settings import DEFAULT_SETTINGS_PATH, SettingsEntryNotFound, SettingsStore
from nl2sql_bench.types import GoldenItem
from nl2sql_bench.web.golden import golden_routes, mask_snapshot_event
from nl2sql_bench.web.jobs import ACTIVE, ExecutorFactory, GenerationOptions, Job, JobManager
from nl2sql_bench.web.runs import (
    ITEM_FIELDS, METRIC_FIELDS, compare_runs, legacy_job, prediction_states, read_item, read_metadata,
    read_report_runs, result_states, trace_summary,
)
from nl2sql_bench.web.prompts import prompt_routes
from nl2sql_bench.web.settings import settings_routes
from nl2sql_bench.web.storage import (
    RUN_TRASH, InvalidRunPath, artifact, mask_run_data, read_object, run_directories, run_path, trash_run,
)

_LOCAL_HOST = re.compile(r"(?:127\.0\.0\.1|localhost)(?::[0-9]+)?", re.IGNORECASE | re.ASCII)
_STATIC = Path(__file__).with_name("static")


def _generation_options(body: Record) -> GenerationOptions:
    difficulty, limit, ids, resume = (body.get(key) for key in ("difficulty", "limit", "ids", "resume"))
    if difficulty is not None and (not isinstance(difficulty, str) or not difficulty.strip()):
        raise HTTPException(422, "difficulty must be a non-empty string")
    if limit is not None and (type(limit) is not int or limit < 0):
        raise HTTPException(422, "limit must be a non-negative integer")
    if ids is not None and (not isinstance(ids, list) or any(not isinstance(qid, str) or not qid.strip() for qid in ids)):
        raise HTTPException(422, "ids must be a list of non-empty question IDs")
    if "resume" in body and type(resume) is not bool:
        raise HTTPException(422, "resume must be a boolean")
    return GenerationOptions(difficulty=difficulty, limit=limit, ids=ids, resume=bool(resume))


def _frame(kind: str, payload: Record) -> str:
    return f"event: {kind}\ndata: {json.dumps(payload, ensure_ascii=True, allow_nan=False)}\n\n"


def create_app(
    config_path: str | Path | None, runs_dir: str | Path = "runs", *,
    settings_path: str | Path = DEFAULT_SETTINGS_PATH,
    system_factory: SystemFactory | None = None, executor_factory: ExecutorFactory = ClickHouseExecutor,
    snapshots_dir: str | Path = DEFAULT_SNAPSHOTS_DIR,
) -> FastAPI:
    config = load_config(config_path, defer_dataset=True) if config_path is not None else Config()
    config_values = asdict(config)
    store = SettingsStore(settings_path, config_path)
    redact = secret_pattern(config_values)
    root = Path(runs_dir).resolve()
    snapshots = Path(snapshots_dir).resolve()
    library = PromptStore(store.path.parent / "prompts")
    executor_lock = Lock()
    cached_executor: tuple[ClickHouseConfig, ClickHouseExecutor] | None = None

    def dataset_config() -> Config:
        return replace(config, dataset=effective_dataset(config.dataset, store.dataset()))

    editor = GoldenEditor(lambda: dataset_config().dataset, store.path.with_name("golden-edits.jsonl"),
                          list(config.scoring.difficulty_weights))

    def scoring_config() -> Config:
        return replace(dataset_config(), clickhouse=merge_clickhouse(config.clickhouse, store.clickhouse()))

    def scoring_executor(clickhouse: ClickHouseConfig) -> Executor:
        if executor_factory is not ClickHouseExecutor:
            return executor_factory(clickhouse)
        nonlocal cached_executor
        with executor_lock:
            if cached_executor is None or cached_executor[0] != clickhouse:
                cached_executor = clickhouse, ClickHouseExecutor(
                    clickhouse, secret_sources=[config_values, *store.redaction_sources()],
                )
            return cached_executor[1]

    manager = JobManager(
        dataset_config, root, redact=redact, system_factory=system_factory, executor_factory=scoring_executor,
        snapshots_dir=snapshots, scoring_config=scoring_config, settings_store=store,
    )

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        manager.start()
        try:
            yield
        finally:
            await manager.stop()

    app = FastAPI(lifespan=lifespan)

    def credential_pattern() -> re.Pattern[str] | None:
        return secret_pattern([config_values, *store.redaction_sources()])

    def public(value: Any, *sources: object) -> Any:
        return mask_run_data(value, secret_pattern([config_values, *store.redaction_sources(), *sources, value]))

    def reply(value: Any, *sources: object, status_code: int = 200) -> JSONResponse:
        return JSONResponse(public(value, *sources), status_code=status_code)

    def current_dataset_hash() -> str | None:
        try:
            return dataset_hash(dataset_config().dataset.path)
        except (ConfigError, OSError):
            return None

    def directory(run_id: str) -> Path:
        if run_id == RUN_TRASH:
            raise HTTPException(404, "Run not found")
        path = run_path(root, run_id)
        if not path.is_dir():
            raise HTTPException(404, "Run not found")
        return path

    def current_report(path: Path, filename: str) -> Path | None:
        report = artifact(path, filename)
        results = artifact(path, "results.jsonl")
        if report.is_file() and results.is_file():
            updated = [results.stat().st_mtime_ns]
            for name in (JUDGE_FILE, REVIEW_FILE):
                if (sidecar := artifact(path, name)).is_file():
                    updated.append(sidecar.stat().st_mtime_ns)
            if report.stat().st_mtime_ns >= max(updated):
                return report
        return None

    def has_report(path: Path, filename: str) -> bool:
        try:
            return current_report(path, filename) is not None
        except InvalidRunPath:
            return False

    def job_record(path: Path, summary: Record | None, run_meta: Record | None) -> Record:
        if (job := manager.jobs.get(path.name)) is not None:
            record = job.record()
        else:
            record = read_object(artifact(path, "job.json")) or legacy_job(path, summary, run_meta)
        track = (run_meta or {}).get("track", (summary or {}).get("meta", {}).get("track"))
        return {**record, "track": "exec" if track == "exec" else "no_exec"}

    def scoped_items(run_meta: Record | None, job: Job | None) -> list[GoldenItem]:
        dataset = dataset_config().dataset
        items, errors = load_dataset(dataset.path, dataset.field_map)
        if errors:
            raise HTTPException(422, f"Golden dataset has {len(errors)} error(s). {errors[0]}")
        metadata = run_meta or {}
        if job is not None and (options := job.generation) is not None:
            filters = {"difficulty": options.difficulty, "limit": options.limit, "ids": options.ids}
            if not options.resume or "filters" not in metadata:
                metadata = {"filters": filters}
            else:
                resumed = metadata.get("resume_filters", [])
                if not isinstance(resumed, list):
                    raise ValueError("run_meta.json: resume_filters must be a list")
                metadata = {**metadata, "resume_filters": [*resumed, filters]}
        return evaluation_items(items, metadata)

    @app.middleware("http")
    async def guard_mutations(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
        if request.method in {"POST", "PUT", "DELETE"} and request.scope["path"].startswith("/api/"):
            hosts = request.headers.getlist("host")
            if (
                request.headers.getlist("x-nlb") != ["1"]
                or len(hosts) != 1 or not _LOCAL_HOST.fullmatch(hosts[0])
            ):
                return JSONResponse({"detail": "This request requires X-NLB: 1 and a localhost Host header"},
                                    status_code=403)
        return await call_next(request)

    @app.exception_handler(RequestValidationError)
    async def invalid_request(_: Request, __: RequestValidationError) -> JSONResponse:
        return JSONResponse({"detail": "Invalid request body or query parameters"}, status_code=422)

    @app.exception_handler(InvalidRunPath)
    async def invalid_path(_: Request, exc: InvalidRunPath) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=400)

    @app.exception_handler(SnapshotError)
    @app.exception_handler(ConfigError)
    async def invalid_config(_: Request, exc: ConfigError | SnapshotError) -> JSONResponse:
        return JSONResponse({"detail": mask_secrets(str(exc), redact=credential_pattern())}, status_code=422)

    @app.exception_handler(DatasetUnavailable)
    async def unavailable_dataset(_: Request, exc: DatasetUnavailable) -> JSONResponse:
        return reply({"detail": str(exc), "settings_url": "#/settings"}, status_code=422)

    @app.exception_handler(SettingsEntryNotFound)
    @app.exception_handler(ItemNotFound)
    async def missing_entry(_: Request, exc: SettingsEntryNotFound | ItemNotFound) -> JSONResponse:
        return JSONResponse({"detail": mask_secrets(str(exc), redact=credential_pattern())}, status_code=404)

    @app.exception_handler(DatasetConflict)
    async def dataset_conflict(_: Request, exc: DatasetConflict) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=409)

    @app.exception_handler(ValueError)
    async def invalid_file(_: Request, __: ValueError) -> JSONResponse:
        return JSONResponse({"detail": "Invalid benchmark data. Check the configured files."}, status_code=422)

    @app.exception_handler(OSError)
    async def file_error(_: Request, __: OSError) -> JSONResponse:
        return JSONResponse({"detail": "Could not read or write benchmark files. Check the configured paths."},
                            status_code=500)

    @app.get("/api/setup")
    def setup(status_only: bool = False) -> JSONResponse:
        overrides = store.dataset()
        has_dataset = bool((overrides["path"] or config.dataset.path).strip())
        default, hosts = read_profiles(store.clickhouse())
        missing = [] if has_dataset else ["dataset_path"]
        if not (default or any(hosts.values()) or config.clickhouse.default_sources or any(config.clickhouse.hosts.values())):
            missing.append("clickhouse")
        if status_only:
            return reply({"missing": missing})
        items = benchmark_items(replace(config, dataset=effective_dataset(config.dataset, overrides))) if has_dataset else []
        difficulties = Counter(item.difficulty for item in items)
        order = order_difficulties(difficulties, config.scoring.difficulty_weights)
        systems = []
        for system in config.systems:
            try:
                template = library.resolve(system.prompt or f"prompts/{system.type}.md", allow_file=True)
                digest = template.sha256
            except ConfigError:
                digest = None
            systems.append({"name": system.name, "type": system.type, "model": system.llm.model, "prompt_hash": digest})
        return reply({
            "systems": systems,
            "ves": asdict(config.scoring.ves),
            "missing": missing,
            "dataset": {
                "total": len(items), "difficulty_order": order,
                "by_difficulty": {name: difficulties[name] for name in order},
                "by_db_host": dict(sorted(Counter(item.db_host for item in items).items())),
            },
        })

    @app.get("/api/runs")
    async def runs() -> JSONResponse:
        entries = []
        sources = []
        for path in run_directories(root):
            try:
                summary, run_meta = read_metadata(path)
                if summary is None and run_meta is None and not any(
                    artifact(path, name).is_file() for name in ("job.json", "predictions.jsonl")
                ):
                    continue
                record = job_record(path, summary, run_meta)
            except (OSError, ValueError):
                continue
            overall = (summary or {}).get("metrics", {}).get("overall", {})
            job = manager.jobs.get(path.name)
            progress = job.progress[-1] if job and job.progress else None
            entries.append({
                **record, "metrics": {key: overall.get(key) for key in METRIC_FIELDS} if overall else None,
                "progress": {key: progress[key] for key in ("phase", "done", "total")} if progress else None,
            })
            sources.extend((summary, run_meta))
        entries.sort(key=lambda row: (row.get("started_at") or row.get("queued_at") or "", row["run_id"]),
                     reverse=True)
        return reply(entries, *sources)

    @app.post("/api/runs")
    async def start_run(body: dict[str, Any]) -> JSONResponse:
        ves_enabled = body.get("ves_enabled")
        if "judge_enabled" in body and type(body["judge_enabled"]) is not bool:
            raise HTTPException(422, "judge_enabled must be a boolean")
        if "ves_enabled" in body and type(ves_enabled) is not bool:
            raise HTTPException(422, "ves_enabled must be a boolean")
        effective = dataset_config()
        if "spec" in body:
            if body.keys() - {"spec", "run_name", "run_id", "ves_enabled", "judge_enabled"}:
                raise HTTPException(422, "Submit either a run spec or a configured system")
            try:
                prepared = await prepare_run(effective, store, body["spec"], body.get("run_name"))
            except DatasetUnavailable:
                raise
            except (ConfigError, MCPError) as exc:
                return reply({"detail": str(exc)}, status_code=400)
            system = prepared.system.name
            options = GenerationOptions(ids=prepared.spec.questions.ids, prepared=prepared)
        else:
            system = body.get("system")
            if not isinstance(system, str) or sum(entry.name == system for entry in config.systems) != 1:
                raise HTTPException(422, "Select a configured system")
            options = _generation_options(body)
        options = replace(options, ves_enabled=ves_enabled)
        if options.prepared is not None and public(system, asdict(options.prepared.system)) != system:
            raise HTTPException(422, "Choose a run name that does not contain credentials")
        run_id = body.get("run_id")
        if run_id is None:
            if options.resume:
                raise HTTPException(422, "run_id is required to resume")
            prefix = re.sub(r"[^A-Za-z0-9._+-]+", "-", system)[:64]
            run_id = f"{prefix}-{datetime.now(UTC):%Y%m%d-%H%M%S}-{uuid4().hex[:8]}"
        if not isinstance(run_id, str):
            raise HTTPException(422, "run_id must be a string")
        if options.prepared is not None and public(run_id, asdict(options.prepared.system)) != run_id:
            raise HTTPException(422, "Choose a run ID that does not contain credentials")
        items = benchmark_items(effective)
        path = run_path(root, run_id)
        if (job := manager.jobs.get(run_id)) is not None and job.status in ACTIVE:
            raise HTTPException(409, "Run already has an active job")
        judge = None
        if options.resume:
            directory(run_id)
        else:
            defaults = read_judge_settings(store)
            if body.get("judge_enabled", defaults.enabled):
                judge = replace(defaults, enabled=True)
                judge_entry(store.load(), judge)
            try:
                path.mkdir()
            except FileExistsError:
                raise HTTPException(409, "Run already exists. Select resume or choose a new run ID.") from None
        try:
            if (prepared := options.prepared) is not None:
                pattern = secret_pattern([config_values, asdict(prepared.system), *store.redaction_sources()])
                initial = {
                    "run_id": run_id, "system": system,
                    "model": mask_secrets(prepared.spec.model.model_id, redact=pattern),
                    "filters": {"ids": prepared.spec.questions.ids, "limit": None, "difficulty": None},
                    **prepared.metadata(pattern),
                }
            else:
                initial = {"run_id": run_id, "system": system, "track": "no_exec"}
                system_config = next(entry for entry in config.systems if entry.name == system)
                pattern = secret_pattern([config_values, *store.redaction_sources()])
            if judge is not None:
                initial["judge"] = asdict(judge)
            if not options.resume:
                pin_prompt(
                    prepared.system if prepared is not None else system_config, store, items,
                    path, pattern, initial=initial,
                )
            job = manager.enqueue(path, system, options)
        except (OSError, ConfigError):
            if not options.resume:
                with suppress(OSError):
                    for name in ("prompt.md", "run_meta.json"):
                        artifact(path, name).unlink(missing_ok=True)
                    path.rmdir()
            raise
        return reply({"run_id": run_id, "job_status": job.status}, status_code=202)

    @app.delete("/api/runs/{run_id}", status_code=204)
    async def delete_run(run_id: str) -> Response:
        try:
            path = directory(run_id)
        except InvalidRunPath as exc:
            raise HTTPException(404, "Run not found") from exc
        if (job := manager.jobs.get(run_id)) is not None and job.status in ACTIVE:
            raise HTTPException(409, "Run already has an active job")
        trash_run(path)
        manager.jobs.pop(run_id, None)
        return Response(status_code=204)

    @app.post("/api/runs/{run_id}/cancel")
    async def cancel(run_id: str) -> JSONResponse:
        directory(run_id)
        job = manager.jobs.get(run_id)
        if job is None or job.status not in ACTIVE:
            raise HTTPException(409, "Run has no active job")
        manager.cancel(job)
        return reply({"run_id": run_id, "job_status": job.status}, status_code=202)

    @app.post("/api/runs/{run_id}/evaluate")
    async def reevaluate(run_id: str) -> JSONResponse:
        path = directory(run_id)
        if (job := manager.jobs.get(run_id)) is not None and job.status in ACTIVE:
            raise HTTPException(409, "Run already has an active job")
        if not artifact(path, "predictions.jsonl").is_file():
            raise HTTPException(409, "Run has no predictions to evaluate")
        with open_dataset(dataset_config().dataset.path):
            pass
        summary, run_meta = read_metadata(path)
        system = job_record(path, summary, run_meta).get("system")
        job = manager.enqueue(path, system, None)
        return reply({"run_id": run_id, "job_status": job.status}, status_code=202)

    @app.post("/api/runs/{run_id}/judge")
    async def start_judge(run_id: str) -> JSONResponse:
        path = directory(run_id)
        if (job := manager.jobs.get(run_id)) is not None and job.status in ACTIVE:
            raise HTTPException(409, "Run already has an active job")
        summary, run_meta = read_metadata(path)
        if summary is None or not artifact(path, "results.jsonl").is_file():
            raise HTTPException(409, "채점을 끝낸 실행에서 LLM 판정을 실행하세요.")
        options = read_judge_settings(store)
        judge_entry(store.load(), options)
        job = manager.enqueue(path, job_record(path, summary, run_meta).get("system"), None, judge=options)
        return reply({"run_id": run_id, "job_status": job.status}, status_code=202)

    @app.put("/api/runs/{run_id}/review")
    async def save_review(run_id: str, body: Record) -> JSONResponse:
        path = directory(run_id)
        if (job := manager.jobs.get(run_id)) is not None and job.status in ACTIVE:
            raise HTTPException(409, "Run already has an active job")
        qid, decision, verdict = (body.get(key) for key in ("id", "decision", "judge_verdict"))
        if not all(isinstance(value, str) and value for value in (qid, decision, verdict)):
            raise HTTPException(422, "Invalid review")
        try:
            result = review_item(path, qid, decision, verdict, redaction_sources=[config_values, *store.redaction_sources()])
        except (JudgeBusy, ReviewConflict) as exc:
            raise HTTPException(409, str(exc)) from None
        return reply(result)

    @app.get("/api/runs/{run_id}")
    async def detail(run_id: str, sheet: bool = False) -> JSONResponse:
        path = directory(run_id)
        summary, run_meta = read_metadata(path)
        job = manager.jobs.get(run_id)
        record = job_record(path, summary, run_meta)
        model = (run_meta or {}).get("model") or (summary or {}).get("meta", {}).get("model")
        if model is None and job is not None and job.generation is not None:
            if job.generation.prepared is not None:
                model = job.generation.prepared.spec.model.model_id
            else:
                model = next((system.llm.model for system in config.systems if system.name == job.system), None)
        payload = {
            "summary": summary, "run_meta": run_meta, "job": record, "model": model,
            "reports": {"html": has_report(path, "report.html"), "markdown": has_report(path, "report.md")},
        }
        judgments = None
        if summary is not None:
            try:
                judge_ui = judge_status(store.read())
            except FileNotFoundError:
                judge_ui = judge_status({"connections": []})
            judgments = read_records(path, JUDGE_FILE)
            reviews = read_records(path, REVIEW_FILE)
            metrics = load_runs([path])[0].judge_metrics if judgments is not None or reviews is not None else None
            warning = record.get("judge_warning")
            if judge_ui["available"] and model == judge_ui["model_id"] and warning != SAME_MODEL_WARNING:
                warning = " ".join(filter(None, (warning, SAME_MODEL_WARNING)))
            payload["judge"] = {"available": judge_ui["available"], "warning": warning, "metrics": metrics}
        if (summary or {}).get("leakage", {}).get("hits"):
            payload["leakage_hits"] = [asdict(hit) for hit in read_hits(path)]
        if sheet:
            configured_order = config.scoring.difficulty_weights
            if summary is not None and (record["job_status"] not in ACTIVE or record.get("phase") == "judge"):
                rows = result_states(path, judgments)
                saved_order = summary.get("meta", {}).get("difficulty_order")
                if isinstance(saved_order, list):
                    configured_order = saved_order
            else:
                rows = [{"id": item.id, "difficulty": item.difficulty} for item in scoped_items(run_meta, job)]
            payload["sheet"] = {
                "items": rows,
                "difficulty_order": order_difficulties(
                    (row["difficulty"] for row in rows if isinstance(row["difficulty"], str)), configured_order,
                ),
                "has_predictions": artifact(path, "predictions.jsonl").is_file(),
            }
        return reply(payload)

    @app.get("/api/runs/{run_id}/prompt")
    def run_prompt(run_id: str) -> JSONResponse:
        path = directory(run_id)
        metadata = read_object(artifact(path, "run_meta.json")) or {}
        prompt_path = artifact(path, "prompt.md")
        if not prompt_path.is_file():
            raise HTTPException(404, "Saved prompt not found")
        return reply({"prompt": metadata.get("prompt"), "text": read_prompt(prompt_path)}, metadata)

    @app.get("/api/runs/{run_id}/spec")
    async def run_spec(run_id: str, include_scoring: bool = False) -> JSONResponse:
        path = directory(run_id)
        metadata = read_object(artifact(path, "run_meta.json")) or {}
        spec = metadata.get("spec")
        if not isinstance(spec, dict):
            raise HTTPException(404, "This run has no saved spec")
        if include_scoring and type(metadata.get("ves_enabled")) is bool:
            spec = {**spec, "ves_enabled": metadata["ves_enabled"]}
        return reply(spec, metadata)

    @app.get("/api/runs/{run_id}/report.{format}")
    def run_report(run_id: str, format: Literal["html", "md"]) -> FileResponse:
        path = current_report(directory(run_id), f"report.{format}")
        if path is None:
            raise HTTPException(404, "Run report not found")
        return FileResponse(
            path, media_type="text/html" if format == "html" else "text/plain",
            headers={
                "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; sandbox",
                "X-Content-Type-Options": "nosniff", "Cache-Control": "no-store",
            },
        )

    def job_stream(
        job: Job | None, record: Record, *, extras: Record | None = None, sources: tuple[object, ...] = (),
    ) -> StreamingResponse:
        def render(payload: Record) -> Record:
            if job is not None and job.snapshot:
                return mask_snapshot_event(payload, credential_pattern())
            return public(payload, *sources)

        history = job.progress.copy() if job is not None else []
        snapshot = render({**record, **(extras or {}), "progress": history})

        async def stream() -> AsyncIterator[str]:
            yield _frame("snapshot", snapshot)
            if job is None:
                return
            observed = record["job_status"]
            cursor = len(history)
            while observed in ACTIVE:
                changed = job.changed
                updates = job.progress[cursor:]
                cursor += len(updates)
                current = job.record()
                if not job.snapshot:
                    current["track"] = record["track"]
                for event in updates:
                    yield _frame("progress", render(event))
                if current["job_status"] != observed:
                    observed = current["job_status"]
                    yield _frame("status", render(current))
                if observed in ACTIVE:
                    try:
                        await asyncio.wait_for(changed.wait(), timeout=15)
                    except TimeoutError:
                        yield ": keep-alive\n\n"

        return StreamingResponse(stream(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    @app.get("/api/runs/{run_id}/events")
    async def events(run_id: str) -> StreamingResponse:
        path = directory(run_id)
        job = manager.jobs.get(run_id)
        summary, run_meta = read_metadata(path) if job is None else (None, read_object(artifact(path, "run_meta.json")))
        return job_stream(
            job, job_record(path, summary, run_meta),
            extras={"predictions": prediction_states(path)}, sources=(summary, run_meta),
        )

    @app.get("/api/gold")
    async def gold_status() -> JSONResponse:
        def status() -> Record:
            snapshot = load_current(snapshots)
            if snapshot is None:
                return {"snapshot": None, "covered_ids": [], "issues": [], "different_gold": False}
            manifest = {key: value for key, value in snapshot.manifest.items() if key != "items"}
            different_gold = False
            covered_ids = []
            try:
                dataset = dataset_config().dataset
                different_gold = Path(manifest["dataset_path"]).resolve() != Path(dataset.path)
                current = read_dataset(dataset.path, dataset.field_map)
                different_gold |= current.digest != manifest["dataset_hash"]
                if not current.errors:
                    covered = snapshot.matching_ids(current.items, successful_only=True)
                    covered_ids = [item.id for item in current.items if item.id in covered]
            except ConfigError:
                pass
            issues = [
                {key: item[key] for key in ("id", "warnings", "ok", "error")}
                for item in snapshot.manifest["items"] if item["warnings"] or not item["ok"]
            ]
            return {"snapshot": manifest, "covered_ids": covered_ids, "issues": issues, "different_gold": different_gold}

        payload = await asyncio.to_thread(status)
        job = manager.snapshot_job
        return reply({
            **payload, "gold_source": config.scoring.gold_source, "job": job.record() if job is not None else None,
        })

    @app.post("/api/gold/snapshot")
    async def snapshot_gold() -> JSONResponse:
        if manager.snapshot_job is not None and manager.snapshot_job.status in ACTIVE:
            raise HTTPException(409, "A gold snapshot job is already queued or running")
        job = manager.enqueue_snapshot()
        return reply(job.record(), status_code=202)

    @app.get("/api/gold/events/{job_id}")
    async def gold_events(job_id: str) -> StreamingResponse:
        job = manager.snapshot_job
        if job is None or job.directory.name != job_id:
            raise HTTPException(404, "Gold snapshot job not found")
        return job_stream(job, job.record())

    @app.post("/api/gold/verify")
    def verify_gold() -> JSONResponse:
        effective = scoring_config()
        return reply(verify_snapshot(effective, scoring_executor(effective.clickhouse), root=snapshots))

    @app.get("/api/runs/{run_id}/items/{qid:path}")
    @app.get("/api/runs/{run_id}/items")
    def item(run_id: str, qid: str, live: bool = False) -> JSONResponse:
        path = directory(run_id)
        summary, run_meta = read_metadata(path)
        job = manager.jobs.get(run_id)
        in_progress = live and job is not None and job.status in ACTIVE and not job.judging
        row = None if in_progress else read_item(path, "results.jsonl", qid)
        if row is None:
            row = read_item(path, "predictions.jsonl", qid)
            if row is None and summary is not None and not in_progress:
                raise HTTPException(404, "Question result not found")
            if row is not None:
                dataset = dataset_config().dataset
                items, _ = load_dataset(dataset.path, dataset.field_map)
            else:
                items = scoped_items(run_meta, job)
            if (gold := next((item for item in items if item.id == qid), None)) is not None:
                row = row or {"id": qid}
                row.update(question=gold.question, difficulty=gold.difficulty, db_host=gold.db_host,
                           gold_sql=gold.gold_sql)
            if row is None:
                raise HTTPException(404, "Question result not found")
        payload = {key: row[key] for key in ITEM_FIELDS if key in row}
        if not in_progress:
            judgment = (read_records(path, JUDGE_FILE) or {}).get(qid)
            review = (read_records(path, REVIEW_FILE) or {}).get(qid)
            if shown := item_judgment(judgment, review):
                payload.update(judge=shown, review=review)
        trace = trace_summary(path, row.get("trace_path"),
                              redact=secret_pattern([config_values, summary, run_meta, row, *store.redaction_sources()]))
        return reply({**payload, "trace": trace}, summary, run_meta, row)

    def selected_runs(runs: str, *, skip_missing: bool = False) -> list[Path]:
        ids = dict.fromkeys(run_id.strip() for run_id in runs.split(","))
        if "" in ids:
            raise HTTPException(422, "Specify evaluated run IDs separated by commas")
        paths = []
        for run_id in ids:
            try:
                path = directory(run_id)
            except HTTPException as exc:
                if skip_missing and exc.status_code == 404:
                    continue
                raise
            if not artifact(path, "summary.json").is_file():
                if skip_missing and not path.is_dir():
                    continue
                raise HTTPException(409, "Select runs with completed evaluation results")
            paths.append(path)
        return paths

    @app.get("/api/compare")
    def compare(runs: str) -> JSONResponse:
        loaded = []
        ids = []
        sources = (config_values, *store.redaction_sources())
        for path in selected_runs(runs, skip_missing=True):
            try:
                loaded.extend(read_report_runs([path], *sources))
            except FileNotFoundError:
                if not path.is_dir():
                    continue
                raise
            ids.append(mask_secrets(path.name, redact=redact))
        return reply(compare_runs(loaded, ids, dataset_hash=current_dataset_hash()))

    @app.get("/api/ledger")
    def ledger() -> JSONResponse:
        directories = {path.name for path in run_directories(root)}
        rows = []
        for row in read_ledger(artifact(root, LEDGER_NAME)):
            name = row.get("run_dir")
            if (name if isinstance(name, str) else row["run_id"]) in directories:
                rows.append(row)
        newest = rows[0] if rows else {}
        current = current_dataset_hash()
        return reply([
            {**row, "different_gold": bool(current and row.get("dataset_hash") and row["dataset_hash"] != current),
             "different_snapshot": row.get("snapshot_id") != newest.get("snapshot_id")}
            for row in rows
        ])

    @app.get("/api/export")
    def export(
        runs: str, format: Literal["xlsx", "csv"], background_tasks: BackgroundTasks, include_previews: bool = False,
    ) -> FileResponse:
        loaded = read_report_runs(selected_runs(runs), config_values, *store.redaction_sources())
        temp_dir = TemporaryDirectory()
        try:
            temp = Path(temp_dir.name)
            outputs = export_runs(loaded, format, temp / f"benchmark.{format}", include_previews=include_previews)
            if format == "csv":
                download = temp / "benchmark.zip"
                with ZipFile(download, "w", ZIP_DEFLATED) as zipped:
                    for output in outputs:
                        zipped.write(output, output.name)
                media_type = "application/zip"
            else:
                download = outputs[0]
                media_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
            background_tasks.add_task(temp_dir.cleanup)
            return FileResponse(download, media_type=media_type, filename=download.name)
        except Exception:
            temp_dir.cleanup()
            raise

    @app.get("/", include_in_schema=False)
    def index() -> FileResponse:
        return FileResponse(_STATIC / "index.html")

    app.mount("/static", StaticFiles(directory=_STATIC), name="static")
    app.include_router(settings_routes(store, config, dataset_config, directory, reply, scoring_executor, editor))
    app.include_router(prompt_routes(store, config, dataset_config, tuple({root, Path("runs").resolve()}), reply))
    app.include_router(golden_routes(
        editor, root, snapshots, manager, scoring_config, scoring_executor, credential_pattern,
    ))
    return app
