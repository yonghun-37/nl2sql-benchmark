import asyncio
import hashlib
import json
import re
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from contextlib import AbstractAsyncContextManager, AsyncExitStack, contextmanager, nullcontext
from dataclasses import asdict, replace
from datetime import datetime
from math import isfinite
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
from typing import Any, BinaryIO
from urllib.parse import quote

from nl2sql_bench.ch_settings import require_solver_accounts
from nl2sql_bench.config import Config, ConfigError, SystemConfig, mask_secrets, require_resolved, secret_pattern
from nl2sql_bench.dataset import filter_items, read_dataset, same_dataset_fields
from nl2sql_bench.executor.solver_sql import SolverClickHouseExecutor, SolverSQL
from nl2sql_bench.judge_settings import read_judge_settings
from nl2sql_bench.pipeline.locking import acquire_prediction_lock
from nl2sql_bench.prompts import (
    PromptStore, PromptTemplate, has_leakage, lint_prompt, prompt_identity, read_prompt,
    reference_date, validate_reference_date, write_prompt,
)
from nl2sql_bench.run_spec import PreparedRun
from nl2sql_bench.settings import DEFAULT_SETTINGS_PATH, SettingsStore
from nl2sql_bench.systems.base import NL2SQLSystem, build_system
from nl2sql_bench.systems.llm_mcp import LLMMCPSystem
from nl2sql_bench.types import GenerationTrace, GoldenItem, Prediction, Question


type SystemFactory = Callable[[SystemConfig], AbstractAsyncContextManager[NL2SQLSystem]]


class GenerationError(ValueError):
    """A run could not be prepared or persisted."""


def _write_json(path: Path, record: dict[str, Any]) -> None:
    with TemporaryDirectory(dir=path.parent) as directory:
        staged = Path(directory) / path.name
        staged.write_text(
            json.dumps(record, ensure_ascii=False, allow_nan=False, indent=2) + "\n",
            encoding="utf-8", errors="backslashreplace",
        )
        staged.replace(path)


def _completed_ids(output: BinaryIO, run_id: str, system: str) -> set[str]:
    completed: set[str] = set()
    output.seek(0)
    while line := output.readline():
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except (ValueError, RecursionError):
            if line.endswith(b"\n"):
                raise GenerationError("Invalid JSON in predictions.jsonl") from None
            # A crash can leave an unterminated final record. Keep earlier rows.
            output.truncate(output.tell() - len(line))
            break
        item_id = record.get("id") if isinstance(record, dict) else None
        if not isinstance(item_id, str) or not item_id.strip() or item_id in completed:
            raise GenerationError("Missing or duplicate id in predictions.jsonl")
        if record.get("run_id", run_id) != run_id or record.get("system", system) != system:
            raise GenerationError("Existing predictions belong to a different run or system")
        completed.add(item_id)
        if not line.endswith(b"\n"):
            output.write(b"\n")
    output.seek(0, 2)
    return completed


@contextmanager
def _locked_predictions(path: Path, *, resume: bool) -> Iterator[BinaryIO]:
    try:
        output = path.open("a+b" if resume else "x+b")
    except FileExistsError:
        raise GenerationError("Predictions already exist. Use --resume or choose a new --run-id") from None
    with output:
        try:
            acquire_prediction_lock(output)
        except (BlockingIOError, PermissionError):
            raise GenerationError("This run already has an active writer") from None
        yield output  # Closing the handle releases the lock, including after a process crash.


def _resume_run_meta(current: dict[str, Any], metadata: dict[str, Any]) -> dict[str, Any]:
    current = {"track": "no_exec", **current}
    if isinstance(current.get("spec"), dict):
        current["spec"] = {"track": "no_exec", **current["spec"]}
    mutable = {"filters", "hidden_tools", "mcp_tools_hash", "mcp_servers", "mcp_allowed_tools",
               "prompt_leakage_suspected", "dataset_field_map"}
    if "prompt" not in current:
        mutable.update(("prompt", "reference_date"))
    if (
        not same_dataset_fields(current.get("dataset_field_map"), metadata["dataset_field_map"])
        or any(current.get(key) != metadata[key] for key in metadata.keys() - mutable)
    ):
        raise GenerationError("Run metadata differs from the current system, prompt, schema, or dataset")
    if current.get("mcp_tools_hash") != metadata.get("mcp_tools_hash"):
        raise GenerationError("MCP tool catalog differs from the catalog recorded at generation")
    filters = metadata["filters"]
    previous = current.get("resume_filters", [])
    updated = current.copy()
    if filters != current.get("filters") and filters not in previous:
        updated["resume_filters"] = [*previous, filters]
    if "hidden_tools" in metadata:
        updated["hidden_tools"] = sorted(set(current.get("hidden_tools", [])) | set(metadata["hidden_tools"]))
    for key in ("mcp_servers", "mcp_allowed_tools", "prompt", "reference_date", "prompt_leakage_suspected"):
        if key in metadata:
            updated[key] = metadata[key]
    return updated


def _read_run_meta(path: Path) -> dict[str, Any]:
    try:
        current = json.loads(path.read_bytes())
    except FileNotFoundError:
        return {}
    if not isinstance(current, dict):
        raise GenerationError("Invalid run metadata")
    return current


def _system_snapshot(config: SystemConfig, redact: re.Pattern[str] | None) -> dict[str, Any]:
    snapshot = asdict(config)
    del snapshot["_prompt_text"], snapshot["_reference_date"]
    # Keep the legacy serialized defaults so existing run metadata still matches on resume.
    if not config.llm.headers:
        del snapshot["llm"]["headers"]
    if not config.llm.api_key_optional:
        del snapshot["llm"]["api_key_optional"]
    if config.llm.use_env_proxy:
        del snapshot["llm"]["use_env_proxy"]
    if not config.mcp_servers:
        del snapshot["mcp_servers"]
    if config.mcp is not None and config.mcp.auth == "bearer":
        del snapshot["mcp"]["auth"]
    servers = list(snapshot.get("mcp_servers", {}).values())
    if snapshot["mcp"] is not None:
        servers.append(snapshot["mcp"])
    for server in servers:
        if server["transport"] == "auto":
            del server["transport"]
        if server["use_env_proxy"]:
            del server["use_env_proxy"]
    return mask_secrets(snapshot, redact=redact, label_maps={"mcp_servers"})


async def _solve(
    system: NL2SQLSystem, item: GoldenItem, semaphore: asyncio.Semaphore, item_timeout: float,
) -> tuple[str, Prediction, GenerationTrace, int]:
    trace = GenerationTrace()
    question = Question(item.question, item.db_host, item.difficulty)
    async with semaphore:
        started = perf_counter()
        deadline = asyncio.timeout(item_timeout)
        try:
            async with deadline:
                prediction = await system.generate(question, trace=trace)
        except Exception as exc:
            if deadline.expired():
                prediction = Prediction(None, "timeout", f"Item timed out after {item_timeout:g} seconds")
            else:
                prediction = Prediction(None, "error", str(exc) or type(exc).__name__)
        return item.id, prediction, trace, int((perf_counter() - started) * 1_000)


def pin_prompt(
    system: SystemConfig, store: SettingsStore, items: Sequence[GoldenItem], run_dir: Path,
    redact: re.Pattern[str] | None, *, current: dict[str, Any] | None = None,
    initial: dict[str, Any] | None = None, publish: bool = True,
) -> tuple[PromptTemplate, dict[str, Any]]:
    """Freeze the prompt before a job can outlive edits to the source or the settings."""
    require_resolved((system.type, system.prompt))
    library = PromptStore(store.path.parent / "prompts")
    ref = system.prompt or f"prompts/{system.type}.md"
    if not isinstance(ref, str):
        raise ConfigError("유효하지 않은 프롬프트 참조입니다.")
    path = run_dir / "prompt.md"
    meta_path = run_dir / "run_meta.json"
    if path.is_symlink() or meta_path.is_symlink():
        raise GenerationError("Invalid run prompt artifact path")
    current = current or {}
    with library.lock() if ref.startswith("user:") else nullcontext():
        saved = current.get("prompt")
        if isinstance(saved, dict):
            pinned = saved["ref"]
            if ref not in {pinned, prompt_identity(pinned)}:
                raise GenerationError("Run metadata differs from the requested prompt")
            template = PromptTemplate(pinned, saved["name"], system.type, read_prompt(path), saved["resolved_version"])
            if template.sha256 != saved["sha256"] or template.sha256 != current.get("prompt_hash"):
                raise GenerationError("Saved prompt text differs from the recorded hash")
            date = validate_reference_date(current.get("reference_date", ""))
        else:
            template = library.resolve(ref, kind=system.type, allow_file=True)
            if current.get("prompt_hash") not in {None, template.sha256}:
                raise GenerationError("Run metadata differs from the current system, prompt, schema, or dataset")
            date = "" if current.get("system_config") else reference_date(store)
        if redact and any(redact.search(value) for value in (template.text, template.ref, template.name)):
            raise ConfigError("프롬프트에 저장된 인증 정보가 포함되어 있습니다.")
        issues = lint_prompt(template.text, system.type, items, date)
        if template.version is not None and any(issue.severity == "error" for issue in issues):
            raise ConfigError("프롬프트에 사용할 수 없는 변수가 있습니다.")
        fields = {"prompt": template.metadata(), "prompt_hash": template.sha256, "reference_date": date}
        if current.get("prompt_leakage_suspected") or template.leakage_suspected or has_leakage(issues):
            fields["prompt_leakage_suspected"] = True
        if publish:
            if template.version is not None:
                library.remember_run_root(run_dir.parent)
            if not isinstance(saved, dict):
                write_prompt(path, template.text)
            updated = {**(initial or {}), **current, **fields}
            if isinstance(updated.get("spec"), dict):
                updated["spec"] = {**updated["spec"], "prompt": template.ref}
            if updated != current:
                _write_json(meta_path, updated)
    return template, fields


async def generate(
    config: Config, system_name: str, *, run_id: str | None = None, resume: bool = False,
    limit: int | None = None, difficulty: str | None = None, ids: Sequence[str] | None = None,
    runs_dir: str | Path = "runs",
    on_progress: Callable[[dict[str, Any]], None] | None = None,
    system_factory: SystemFactory | None = None, reserved_run_dir: bool = False, prepared: PreparedRun | None = None,
    settings_store: SettingsStore | None = None,
) -> Path:
    """Generate and append predictions to one run directory."""
    if prepared is None:
        matches = [system for system in config.systems if system.name == system_name]
        if len(matches) != 1:
            raise GenerationError(f"Expected one configured system named {system_name}")
        system_config = matches[0]
    else:
        system_config = prepared.system
        ids = prepared.spec.questions.ids
    require_resolved((config.concurrency, config.trace, system_config.item_timeout_s))
    try:
        concurrency = int(str(config.concurrency))
        trace_limit = int(str(config.trace.max_chars))
        item_timeout = float(system_config.item_timeout_s)
    except (TypeError, ValueError):
        raise GenerationError("Invalid concurrency, trace.max_chars, or system.item_timeout_s") from None
    if concurrency <= 0 or trace_limit < 0 or not isfinite(item_timeout) or item_timeout <= 0:
        raise GenerationError("concurrency and item_timeout_s must be positive and trace.max_chars non-negative")

    if run_id is None:
        if resume:
            raise GenerationError("--resume requires --run-id")
        run_id = f"{system_name}-{datetime.now():%Y%m%d-%H%M%S}"
    if not run_id or run_id in {".", ".."} or any(char in run_id for char in ("/", "\\", "\0")):
        raise GenerationError("run_id must be a single non-empty directory name")

    if prepared is not None and (
        prepared.dataset.path != config.dataset.path
        or not same_dataset_fields(prepared.dataset.field_map, config.dataset.field_map)
    ):
        raise GenerationError("골든셋 경로 또는 필드 매핑이 바뀌었습니다. 문항을 다시 선택하세요.")
    dataset = read_dataset(config.dataset.path, config.dataset.field_map)
    if dataset.errors:
        raise GenerationError(f"Golden dataset has {len(dataset.errors)} error(s). {dataset.errors[0]}")
    items = dataset.items
    selected = filter_items(items, limit=limit, difficulty=difficulty, ids=ids)
    if prepared is not None and [item.id for item in selected] != prepared.spec.questions.ids:
        raise GenerationError("The selected questions changed after submission. Resolve the question set again.")
    store = settings_store or SettingsStore(DEFAULT_SETTINGS_PATH, None)
    judge = read_judge_settings(store) if not (resume or reserved_run_dir) else None
    solver_profile = prepared.solver_clickhouse if prepared else None
    secret_sources = [asdict(config), asdict(system_config), *store.redaction_sources()]
    if solver_profile is not None:
        require_solver_accounts(solver_profile, (item.db_host for item in selected))
        secret_sources.append(asdict(solver_profile))
    redact = secret_pattern(secret_sources)
    run_dir = Path(runs_dir) / run_id
    try:
        run_dir.mkdir(parents=True, exist_ok=resume or reserved_run_dir)
    except FileExistsError:
        raise GenerationError(f"Run {run_id} already exists. Use --resume or choose a new --run-id") from None
    with _locked_predictions(run_dir / "predictions.jsonl", resume=resume) as output:
        path = run_dir / "run_meta.json"
        current = _read_run_meta(path) if resume or reserved_run_dir else {}
        verify_resume = resume and bool(current.get("system_config"))
        template, prompt_fields = pin_prompt(
            system_config, store, items, run_dir, redact, current=current, publish=not verify_resume,
        )
        original = system_config
        # Factories still receive a single system configuration. Runtime-only fields are never serialized.
        system_config = replace(original, prompt=template.ref)
        system_config._prompt_text = template.text
        system_config._reference_date = prompt_fields["reference_date"]
        limits = prepared.spec.exec_limits if prepared else None
        async with AsyncExitStack() as stack:
            solver = None
            if solver_profile is not None and limits is not None:
                executor = SolverClickHouseExecutor(solver_profile, limits, secret_sources=secret_sources)
                solver = SolverSQL(executor, limits, redact, concurrency=concurrency)
                stack.callback(solver.close)
            if solver is not None and system_factory is None:
                context = build_system(system_config, solver=solver)
            else:
                context = (system_factory or build_system)(system_config)
            system = await stack.enter_async_context(context)
            snapshot = _system_snapshot(original, redact)
            if template.version is not None:
                snapshot["prompt"] = template.ref
            metadata = {
                "run_id": run_id, "system": system_name,
                "model": mask_secrets(system_config.llm.model, redact=redact),
                "system_config": snapshot,
                **prompt_fields, "schema_hash": system.schema_hash,
                "dataset_hash": dataset.digest,
                "dataset_field_map": config.dataset.field_map,
                "track": "no_exec",
                "filters": {"limit": limit, "difficulty": difficulty, "ids": list(ids) if ids is not None else None},
            }
            if "judge" in current:
                metadata["judge"] = current["judge"]
            elif judge is not None and judge.enabled:
                metadata["judge"] = asdict(judge)
            if isinstance(system, LLMMCPSystem):
                metadata["hidden_tools"] = mask_secrets(system.hidden_tools, redact=redact)
                metadata["mcp_tools_hash"] = system.mcp_tools_hash
                metadata["mcp_allowed_tools"] = mask_secrets(system.allowed_tools, redact=redact)
            if prepared is not None:
                hashes = system.catalog_hashes if isinstance(system, LLMMCPSystem) else None
                metadata.update(prepared.metadata(redact, catalog_hashes=hashes))
                metadata["spec"]["prompt"] = template.ref
            if isinstance(system, LLMMCPSystem) and system.mcp_servers:
                metadata["mcp_servers"] = mask_secrets(
                    {name: asdict(connection) for name, connection in system.mcp_servers.items()},
                    redact=redact, redact_keys=True, label_maps={"mcp_servers"},
                )
            if verify_resume:
                metadata = _resume_run_meta(current, metadata)
                if "prompt" not in current:
                    write_prompt(run_dir / "prompt.md", template.text)
            completed = _completed_ids(output, run_id, system_name) if resume else set()
            if metadata != current:
                _write_json(path, metadata)
            (run_dir / "traces").mkdir(exist_ok=True)
            pending = [item for item in selected if item.id not in completed]
            try:
                await _generate_pending(
                    system, pending, output, run_dir, concurrency, item_timeout, trace_limit, redact,
                    on_progress, already_done=len(selected) - len(pending),
                )
            finally:
                if solver is not None:
                    observed_modes = await asyncio.to_thread(solver.effective_modes)
                    modes = {**metadata.get("solver_clickhouse_settings_modes", {}),
                             **mask_secrets(observed_modes, redact=redact, redact_keys=True)}
                    metadata["solver_clickhouse_settings_modes"] = modes
                    if "none" in modes.values():
                        metadata["solver_limits_notice"] = "settings_mode=none인 호스트는 서버 계정의 실행 제한을 사용합니다."
                    _write_json(path, metadata)
    return run_dir


async def _generate_pending(
    system: NL2SQLSystem, items: list[GoldenItem], output: BinaryIO, run_dir: Path,
    concurrency: int, item_timeout: float, trace_limit: int, redact: re.Pattern[str] | None,
    on_progress: Callable[[dict[str, Any]], None] | None, already_done: int,
) -> None:
    semaphore = asyncio.Semaphore(concurrency)
    tasks = [asyncio.create_task(_solve(system, item, semaphore, item_timeout)) for item in items]
    try:
        for done, task in enumerate(asyncio.as_completed(tasks), start=already_done + 1):
            item_id, prediction, trace, latency_ms = await task
            filename = quote(item_id, safe="", errors="surrogatepass")
            if len(filename) > 240:
                filename = "!" + hashlib.sha256(filename.encode("ascii")).hexdigest()
            trace_path = Path("traces") / f"{filename}.json"
            if trace.stop_reason is None:
                trace.stop_reason = {"ok": "submitted", "no_sql": "no_sql"}.get(prediction.status, "error")
            trace_record = mask_secrets(asdict(trace), redact=redact)
            if not trace.run_sql:
                del trace_record["run_sql"]
            counts: Counter[str] = Counter()
            for name, count in trace.tool_calls_by_name.items():
                counts[mask_secrets(name, redact=redact)] += count
            trace_record["tool_calls_by_name"] = dict(counts)
            truncated = False
            for original, message in zip(trace.messages, trace_record["messages"], strict=True):
                message["role"] = original.role
                if original.role == "tool" and message["content"] is not None:
                    truncated |= len(message["content"]) > trace_limit
                    message["content"] = message["content"][:trace_limit]
            result = {
                "status": prediction.status,
                "stop_reason": trace.stop_reason,
                "pred_sql": mask_secrets(prediction.pred_sql, redact=redact),
                "error": mask_secrets(prediction.error, redact=redact),
            }
            _write_json(run_dir / trace_path, {
                **trace_record, "id": item_id, "status": prediction.status, "error": result["error"],
                "truncated": truncated,
            })
            record = {
                "id": item_id, "run_id": run_dir.name, "system": system.name, **result,
                "latency_ms": latency_ms, "llm_calls": trace.llm_calls, "tool_calls": trace.tool_calls,
                **asdict(trace.usage), "trace_path": trace_path.as_posix(),
            }
            if counts:
                record["tool_calls_by_name"] = dict(counts)
            if trace.run_sql:
                record["run_sql_policy_blocks"] = sum(entry.status == "policy_block" for entry in trace.run_sql)
            output.write((json.dumps(record, ensure_ascii=False, allow_nan=False) + "\n").encode(
                "utf-8", errors="backslashreplace",
            ))
            output.flush()
            if on_progress is not None:
                on_progress({
                    "phase": "generate", "id": item_id, "status": prediction.status,
                    "done": done, "total": already_done + len(items),
                })
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
