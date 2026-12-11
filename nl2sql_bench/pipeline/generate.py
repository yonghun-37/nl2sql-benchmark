import asyncio
import hashlib
import json
import re
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from contextlib import AbstractAsyncContextManager, contextmanager
from dataclasses import asdict
from datetime import datetime
from math import isfinite
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
from typing import Any, BinaryIO
from urllib.parse import quote

from nl2sql_bench.config import Config, SystemConfig, mask_secrets, require_resolved, secret_pattern
from nl2sql_bench.dataset import dataset_hash, filter_items, load_dataset
from nl2sql_bench.pipeline.locking import acquire_prediction_lock
from nl2sql_bench.run_spec import PreparedRun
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


def _save_run_meta(path: Path, metadata: dict[str, Any], resume: bool) -> None:
    if resume and path.exists():
        current = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(current, dict) or any(
            current.get(key) != metadata[key]
            for key in metadata.keys() - {"filters", "hidden_tools", "mcp_tools_hash", "mcp_servers", "mcp_allowed_tools"}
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
        for key in ("mcp_servers", "mcp_allowed_tools"):
            if key in metadata:
                updated[key] = metadata[key]
        if updated == current:
            return
        metadata = updated
    _write_json(path, metadata)


def _system_snapshot(config: SystemConfig, redact: re.Pattern[str] | None) -> dict[str, Any]:
    snapshot = asdict(config)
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


async def generate(
    config: Config, system_name: str, *, run_id: str | None = None, resume: bool = False,
    limit: int | None = None, difficulty: str | None = None, ids: Sequence[str] | None = None,
    runs_dir: str | Path = "runs",
    on_progress: Callable[[dict[str, Any]], None] | None = None,
    system_factory: SystemFactory | None = None, reserved_run_dir: bool = False, prepared: PreparedRun | None = None,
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

    items, errors = load_dataset(config.dataset.path, config.dataset.field_map)
    if errors:
        raise GenerationError(f"Golden dataset has {len(errors)} error(s). {errors[0]}")
    selected = filter_items(items, limit=limit, difficulty=difficulty, ids=ids)
    if prepared is not None and [item.id for item in selected] != prepared.spec.questions.ids:
        raise GenerationError("The selected questions changed after submission. Resolve the question set again.")
    redact = secret_pattern([asdict(config), asdict(system_config)])
    run_dir = Path(runs_dir) / run_id

    async with (system_factory or build_system)(system_config) as system:
        metadata = {
            "run_id": run_id, "system": system_name,
            "model": mask_secrets(system_config.llm.model, redact=redact),
            "system_config": _system_snapshot(system_config, redact),
            "prompt_hash": system.prompt_hash, "schema_hash": system.schema_hash,
            "dataset_hash": dataset_hash(config.dataset.path),
            "dataset_field_map": config.dataset.field_map,
            "filters": {"limit": limit, "difficulty": difficulty, "ids": list(ids) if ids is not None else None},
        }
        if isinstance(system, LLMMCPSystem):
            metadata["hidden_tools"] = mask_secrets(system.hidden_tools, redact=redact)
            metadata["mcp_tools_hash"] = system.mcp_tools_hash
            metadata["mcp_allowed_tools"] = mask_secrets(system.allowed_tools, redact=redact)
        if prepared is not None:
            hashes = system.catalog_hashes if isinstance(system, LLMMCPSystem) else None
            metadata.update(prepared.metadata(redact, catalog_hashes=hashes))
        if isinstance(system, LLMMCPSystem) and system.mcp_servers:
            metadata["mcp_servers"] = mask_secrets(
                {name: asdict(connection) for name, connection in system.mcp_servers.items()},
                redact=redact, redact_keys=True, label_maps={"mcp_servers"},
            )
        try:
            run_dir.mkdir(parents=True, exist_ok=resume or reserved_run_dir)
        except FileExistsError:
            raise GenerationError(f"Run {run_id} already exists. Use --resume or choose a new --run-id") from None
        with _locked_predictions(run_dir / "predictions.jsonl", resume=resume) as output:
            completed = _completed_ids(output, run_id, system_name) if resume else set()
            _save_run_meta(run_dir / "run_meta.json", metadata, resume)
            (run_dir / "traces").mkdir(exist_ok=True)
            pending = [item for item in selected if item.id not in completed]
            await _generate_pending(
                system, pending, output, run_dir, concurrency, item_timeout, trace_limit, redact,
                on_progress, already_done=len(selected) - len(pending),
            )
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
            counts: Counter[str] = Counter()
            for name, count in trace.tool_calls_by_name.items():
                counts[mask_secrets(name, redact=redact)] += count
            trace_record["tool_calls_by_name"] = dict(counts)
            for original, message in zip(trace.messages, trace_record["messages"], strict=True):
                message["role"] = original.role
                if original.role == "tool" and message["content"] is not None:
                    message["content"] = message["content"][:trace_limit]
            result = {
                "status": prediction.status,
                "stop_reason": trace.stop_reason,
                "pred_sql": mask_secrets(prediction.pred_sql, redact=redact),
                "error": mask_secrets(prediction.error, redact=redact),
            }
            _write_json(run_dir / trace_path, {
                **trace_record, "id": item_id, "status": prediction.status, "error": result["error"],
            })
            record = {
                "id": item_id, "run_id": run_dir.name, "system": system.name, **result,
                "latency_ms": latency_ms, "llm_calls": trace.llm_calls, "tool_calls": trace.tool_calls,
                **asdict(trace.usage), "trace_path": trace_path.as_posix(),
            }
            if counts:
                record["tool_calls_by_name"] = dict(counts)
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
