import asyncio
import re
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from threading import Event
from typing import Literal
from uuid import uuid4

from nl2sql_bench.config import ClickHouseConfig, Config, ConfigError, mask_secrets, secret_pattern
from nl2sql_bench.dataset import dataset_fields
from nl2sql_bench.executor.clickhouse import ClickHouseExecutor, Executor
from nl2sql_bench.gold.snapshot import (
    DEFAULT_SNAPSHOTS_DIR, SnapshotCancelled, SnapshotError, create_snapshot, refresh_snapshot,
)
from nl2sql_bench.judge_settings import JudgeSettings
from nl2sql_bench.mcp_client import MCPError
from nl2sql_bench.pipeline.evaluate import EvaluationCancelled, EvaluationError, evaluate
from nl2sql_bench.pipeline.generate import GenerationError, SystemFactory, generate
from nl2sql_bench.pipeline.judge import JudgeBusy, pinned_judge, run_judge
from nl2sql_bench.report.load import Record
from nl2sql_bench.run_spec import PreparedRun
from nl2sql_bench.settings import SettingsStore
from nl2sql_bench.web.storage import InvalidRunPath, artifact, read_object, run_directories, write_job

type JobStatus = Literal["queued", "running", "done", "failed", "cancelled", "interrupted"]
type ExecutorFactory = Callable[[ClickHouseConfig], Executor]

ACTIVE = {"queued", "running"}


def _now() -> str:
    return datetime.now(UTC).isoformat()


@dataclass(frozen=True)
class GenerationOptions:
    difficulty: str | None = None
    limit: int | None = None
    ids: list[str] | None = None
    resume: bool = False
    prepared: PreparedRun | None = None
    ves_enabled: bool | None = None


@dataclass
class Job:
    directory: Path
    system: str | None
    generation: GenerationOptions | None
    status: JobStatus = "queued"
    queued_at: str = field(default_factory=_now)
    started_at: str | None = None
    finished_at: str | None = None
    error: str | None = None
    report_warning: str | None = None
    ledger_warning: str | None = None
    ves_enabled: bool | None = None
    progress: list[Record] = field(default_factory=list)
    changed: asyncio.Event = field(default_factory=asyncio.Event)
    cancel_requested: Event = field(default_factory=Event)
    active_task: asyncio.Task[Path | Record] | None = None
    judge: JudgeSettings | None = None
    judging: bool = False
    judge_warning: str | None = None
    snapshot: bool = False
    refresh_ids: list[str] | None = None
    snapshot_dataset_hash: str | None = None
    snapshot_dataset_selection: tuple[Path, dict[str, str]] | None = None

    def record(self) -> Record:
        return {
            **({"job_id": self.directory.name} if self.snapshot else
               {"run_id": self.directory.name, "system": self.system}),
            "job_status": self.status,
            "queued_at": self.queued_at, "started_at": self.started_at, "finished_at": self.finished_at,
            "error": self.error,
            **({"report_warning": self.report_warning} if self.report_warning else {}),
            **({"ledger_warning": self.ledger_warning} if self.ledger_warning else {}),
            **({"ves_enabled": self.ves_enabled} if self.ves_enabled is not None else {}),
            **({"phase": "judge"} if self.judging else {}),
            **({"judge_warning": self.judge_warning} if self.judge_warning else {}),
        }

    def notify(self) -> None:
        self.changed.set()
        self.changed = asyncio.Event()

    def add_progress(self, event: Record) -> None:
        self.progress.append(event)
        self.notify()


class JobManager:
    """Own the web queue and live progress on the server's event loop."""

    def __init__(
        self, dataset_config: Callable[[], Config], runs_dir: Path, *, redact: re.Pattern[str] | None = None,
        system_factory: SystemFactory | None = None, executor_factory: ExecutorFactory = ClickHouseExecutor,
        snapshots_dir: Path = DEFAULT_SNAPSHOTS_DIR,
        scoring_config: Callable[[], Config] | None = None, settings_store: SettingsStore | None = None,
    ) -> None:
        self.dataset_config = dataset_config
        self.runs_dir = runs_dir
        self.redact = redact
        self.system_factory = system_factory
        self.settings_store = settings_store
        self.executor_factory = executor_factory
        self.scoring_config = scoring_config or dataset_config
        self.jobs: dict[str, Job] = {}
        self.snapshots_dir = snapshots_dir
        self.snapshot_job: Job | None = None
        self._queue: asyncio.Queue[Job | None]
        self._worker: asyncio.Task[None] | None = None
        self._stopping = False

    def start(self) -> None:
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        for directory in run_directories(self.runs_dir):
            try:
                record = read_object(artifact(directory, "job.json"))
            except (OSError, ValueError):
                continue
            if record and record.get("job_status") in ("queued", "running"):
                record.update(job_status="interrupted", finished_at=_now())
                write_job(directory, mask_secrets(record, redact=self.redact))
        self.jobs.clear()
        self.snapshot_job = None
        self._stopping = False
        self._queue = asyncio.Queue()
        self._worker = asyncio.create_task(self._work())

    async def stop(self) -> None:
        self._stopping = True
        jobs = list(self.jobs.values())
        if self.snapshot_job is not None:
            jobs.append(self.snapshot_job)
        for job in jobs:
            if job.status in ACTIVE:
                self._request_cancel(job, "interrupted")
        self._queue.put_nowait(None)
        if self._worker is not None:
            await self._worker

    def enqueue(
        self, directory: Path, system: str | None, generation: GenerationOptions | None, *,
        judge: JudgeSettings | None = None,
    ) -> Job:
        ves_enabled = generation.ves_enabled if generation is not None else None
        if ves_enabled is None and (generation is None or generation.resume):
            for filename in ("run_meta.json", "job.json"):
                previous = read_object(artifact(directory, filename)) or {}
                if type(previous.get("ves_enabled")) is bool:
                    ves_enabled = previous["ves_enabled"]
                    break
        job = Job(directory, system, generation, ves_enabled=ves_enabled, judge=judge, judging=judge is not None)
        write_job(directory, mask_secrets(job.record(), redact=self.redact))
        self.jobs[directory.name] = job
        self._queue.put_nowait(job)
        return job

    def enqueue_snapshot(
        self, *, ids: list[str] | None = None, dataset_hash: str | None = None,
        dataset_selection: tuple[Path, dict[str, str]] | None = None,
    ) -> Job:
        job = Job(
            self.snapshots_dir / uuid4().hex, None, None, snapshot=True,
            refresh_ids=ids, snapshot_dataset_hash=dataset_hash, snapshot_dataset_selection=dataset_selection,
        )
        self.snapshot_job = job
        self._queue.put_nowait(job)
        return job

    def cancel(self, job: Job) -> None:
        self._request_cancel(job, "cancelled")

    def _request_cancel(self, job: Job, status: JobStatus) -> None:
        if job.cancel_requested.is_set():
            return
        job.cancel_requested.set()
        if job.status == "queued":
            self._finish(job, status)
        elif job.active_task is not None:
            job.active_task.cancel()

    def _finish(self, job: Job, status: JobStatus, error: str | None = None) -> None:
        job.status = status
        job.finished_at = _now()
        job.error = error
        self._persist(job)

    def _persist(self, job: Job) -> None:
        if not job.snapshot:
            write_job(job.directory, mask_secrets(job.record(), redact=self.redact))
        job.notify()

    async def _work(self) -> None:
        while (job := await self._queue.get()) is not None:
            if job.status == "queued":
                try:
                    await self._run(job)
                except (OSError, InvalidRunPath):
                    job.status = "failed"
                    job.finished_at = _now()
                    job.error = "Could not save job state. Check the runs directory."
                    job.notify()

    async def _run(self, job: Job) -> None:
        job.status = "running"
        job.started_at = _now()
        self._persist(job)
        options = job.generation
        loop = asyncio.get_running_loop()

        def progress(event: Record) -> None:
            loop.call_soon_threadsafe(job.add_progress, event)

        try:
            if job.snapshot:
                def snapshot() -> None:
                    config = self.scoring_config()
                    executor = self.executor_factory(config.clickhouse)
                    if job.refresh_ids is None:
                        create_snapshot(
                            config, executor, root=self.snapshots_dir, on_progress=progress,
                            should_cancel=job.cancel_requested.is_set,
                        )
                    else:
                        dataset = config.dataset
                        if (Path(dataset.path), dataset_fields(dataset.field_map)) != job.snapshot_dataset_selection:
                            raise SnapshotError("골든셋 경로 또는 필드 매핑이 바뀌었습니다. 다시 불러오세요.")
                        refresh_snapshot(
                            config, executor, job.refresh_ids, root=self.snapshots_dir, on_progress=progress,
                            should_cancel=job.cancel_requested.is_set, expected_hash=job.snapshot_dataset_hash,
                        )

                await asyncio.to_thread(snapshot)
            elif job.judge is not None:
                await self._run_judge(job, job.judge)
            else:
                await self._run_evaluation(job, progress)
        except (asyncio.CancelledError, EvaluationCancelled, SnapshotCancelled):
            self._finish(job, "interrupted" if self._stopping else "cancelled")
        except (ConfigError, EvaluationError, GenerationError, JudgeBusy, MCPError, SnapshotError) as exc:
            detail = mask_secrets(str(exc), redact=self.redact)
            if options is not None and options.prepared is not None:
                detail = mask_secrets(detail, redact=secret_pattern(asdict(options.prepared.system)))
            self._finish(job, "failed", detail)
        except OSError:
            self._finish(job, "failed", "Could not read or write benchmark files. Check the configured paths.")
        except Exception:
            self._finish(job, "failed", "Benchmark failed. Check the system, dataset, and ClickHouse configuration.")
        else:
            self._finish(job, "done")

    async def _run_evaluation(self, job: Job, progress: Callable[[Record], None]) -> None:
        options = job.generation
        if options is not None:
            assert job.system is not None
            for name in ("run_meta.json", "prompt.md", "predictions.jsonl", "traces"):
                artifact(job.directory, name)
            job.active_task = asyncio.create_task(generate(
                self.dataset_config(), job.system, run_id=job.directory.name, runs_dir=self.runs_dir,
                resume=options.resume, limit=options.limit, difficulty=options.difficulty, ids=options.ids,
                on_progress=job.add_progress, system_factory=self.system_factory, reserved_run_dir=True,
                prepared=options.prepared, settings_store=self.settings_store,
            ))
            try:
                await job.active_task
            finally:
                job.active_task = None

        if job.cancel_requested.is_set():
            raise EvaluationCancelled
        for name in ("run_meta.json", "predictions.jsonl", "summary.json", "results.jsonl"):
            artifact(job.directory, name)
        def score() -> Record:
            config = self.scoring_config()
            if job.ves_enabled is not None:
                ves = replace(config.scoring.ves, enabled=job.ves_enabled)
                config = replace(config, scoring=replace(config.scoring, ves=ves))
            return evaluate(
                config, job.directory, self.executor_factory(config.clickhouse),
                on_progress=progress, should_cancel=job.cancel_requested.is_set,
                prompt_in_run_only=True, snapshots_dir=self.snapshots_dir,
            )

        summary = await asyncio.to_thread(score)
        job.system = summary["meta"]["system"] or job.system
        job.report_warning = summary.get("report_warning")
        job.ledger_warning = summary.get("ledger_warning")
        judge = pinned_judge(read_object(artifact(job.directory, "run_meta.json")))
        if judge.enabled and not job.cancel_requested.is_set():
            try:
                await self._run_judge(job, judge)
            except (ValueError, OSError):
                job.judge_warning = "LLM 판정에 실패했습니다. 판정 모델과 실행 파일을 확인하세요."

    async def _run_judge(self, job: Job, options: JudgeSettings) -> None:
        assert self.settings_store is not None
        job.judging = True

        def warn(message: str) -> None:
            job.judge_warning = message

        task = asyncio.create_task(run_judge(
            job.directory, self.settings_store, options, on_progress=job.add_progress, on_warning=warn,
        ))
        job.active_task = task
        try:
            result = await task
            job.report_warning = result["report_warning"]
        finally:
            job.active_task = None
