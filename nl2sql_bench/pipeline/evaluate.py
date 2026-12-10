import json
import subprocess
from collections import Counter
from collections.abc import Callable
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from datetime import UTC, datetime
from importlib.metadata import PackageNotFoundError, version
from math import isfinite
from pathlib import Path
from shutil import copy2
from tempfile import TemporaryDirectory
from threading import Lock
from typing import Any, NoReturn

from nl2sql_bench.config import Config, ScoringConfig, mask_secrets, require_resolved
from nl2sql_bench.dataset import dataset_hash, filter_items, load_dataset
from nl2sql_bench.executor.clickhouse import Executor
from nl2sql_bench.scoring.compare import compare
from nl2sql_bench.scoring.metrics import compute_metrics
from nl2sql_bench.scoring.sql_norm import em_norm, has_top_level_order_by
from nl2sql_bench.types import ExecResult, GoldenItem


type _Record = dict[str, Any]
_STATUSES = {"ok", "no_sql", "error", "timeout"}
_COUNTS = ("input_tokens", "output_tokens", "llm_calls", "tool_calls")
_META_FIELDS = ("run_id", "system", "model", "prompt_hash", "prompt_path")


class EvaluationError(ValueError):
    """Evaluation input could not be used."""


class EvaluationCancelled(Exception):
    """In-flight items finished and evaluation stopped without publishing partial results."""


def _reject_constant(value: str) -> NoReturn:
    raise ValueError(f"Invalid JSON constant {value}")


def _read_predictions(path: Path) -> tuple[dict[str, _Record], dict[str, str]]:
    records: dict[str, _Record] = {}
    metadata: dict[str, str] = {}
    with path.open("rb") as source:
        for line_number, line in enumerate(source, start=1):
            if not line.strip():
                continue
            location = f"{path.name} line {line_number}"
            try:
                row = json.loads(line.decode("utf-8"), parse_constant=_reject_constant)
            except (ValueError, RecursionError):
                raise EvaluationError(f"{location}: invalid UTF-8 JSON") from None
            if not isinstance(row, dict):
                raise EvaluationError(f"{location}: expected a JSON object")
            item_id = row.get("id")
            if not isinstance(item_id, str) or not item_id.strip():
                raise EvaluationError(f"{location}: id must be a non-empty string")
            if item_id in records:
                raise EvaluationError(f"{location}: duplicate id")
            pred_sql = row.get("pred_sql")
            if pred_sql is not None and not isinstance(pred_sql, str):
                raise EvaluationError(f"{location}: pred_sql must be a string or null")
            status = row.get("status")
            if status is not None and (not isinstance(status, str) or status not in _STATUSES):
                raise EvaluationError(f"{location}: unknown prediction status")
            for field in _COUNTS:
                value = row.get(field)
                if value is not None and (type(value) is not int or value < 0):
                    raise EvaluationError(f"{location}: {field} must be a non-negative integer")
            latency = row.get("latency_ms")
            if latency is not None and (type(latency) not in (int, float) or latency < 0 or not isfinite(latency)):
                raise EvaluationError(f"{location}: latency_ms must be finite and non-negative")

            meta = row.pop("meta", None)
            if meta is None:
                meta = {}
            if not isinstance(meta, dict):
                raise EvaluationError(f"{location}: meta must be a JSON object")
            for field in _META_FIELDS:
                value = row.get(field)
                if value is None:
                    value = meta.get(field)
                if value is None:
                    continue
                if not isinstance(value, str) or not value.strip():
                    raise EvaluationError(f"{location}: {field} must be a non-empty string")
                if metadata.setdefault(field, value) != value:
                    raise EvaluationError(f"{location}: inconsistent {field}")
            records[item_id] = row
    return records, metadata


def _exec_summary(result: ExecResult) -> _Record:
    return {"ok": result.ok, "rows": len(result.rows), "ms": result.ms, "error": result.error}


def _score(
    item: GoldenItem, prediction: _Record, gold: ExecResult, executor: Executor,
    scoring: ScoringConfig, run_id: str, system: str | None,
) -> _Record:
    pred_sql = prediction.get("pred_sql")
    if pred_sql is not None and not pred_sql.strip():
        pred_sql = None
    status = prediction.get("status") or ("ok" if pred_sql else "no_sql")
    if status == "ok" and pred_sql is None:
        status = "no_sql"

    pred = ExecResult(False, error_type=status)
    exact_match = False
    if pred_sql is not None and status == "ok":
        pred = executor.execute(item.db_host, pred_sql)
        exact_match = em_norm(item.gold_sql, pred_sql)
    ordered = scoring.strict_order == "always" or (
        scoring.strict_order == "auto" and gold.ok and pred.ok and has_top_level_order_by(item.gold_sql)
    )
    ex, reason = compare(gold, pred, ordered, scoring)
    if gold.ok and status == "no_sql":
        reason = "no_sql"
    return {
        **prediction,
        "id": item.id, "run_id": run_id, "system": system,
        "difficulty": item.difficulty, "db_host": item.db_host, "question": item.question,
        "gold_sql": item.gold_sql, "pred_sql": pred_sql, "status": status,
        "gold_exec": _exec_summary(gold), "pred_exec": _exec_summary(pred),
        "ex": ex, "valid_sql": pred.ok, "em_norm": exact_match, "mismatch_reason": reason,
    }


def _git_commit() -> str | None:
    try:
        completed = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=Path(__file__).resolve().parents[2],
            capture_output=True, text=True, check=False, timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return completed.stdout.strip() if completed.returncode == 0 else None


def _package_versions() -> dict[str, str]:
    versions: dict[str, str] = {}
    for package in ("nl2sql_bench", "clickhouse-connect", "sqlglot", "PyYAML", "openai", "mcp"):
        try:
            versions[package] = version(package)
        except PackageNotFoundError:
            pass
    return versions


def _prompt_hash(run_dir: Path, metadata: dict[str, str], *, in_run_only: bool) -> str | None:
    if "prompt_hash" in metadata:
        return metadata["prompt_hash"]
    if "prompt_path" in metadata:
        path = Path(metadata["prompt_path"])
        bundled = run_dir / path
        if in_run_only:
            bundled = bundled.resolve()
            if not bundled.is_relative_to(run_dir.resolve()):
                return None
            candidates = (bundled,)
        else:
            # The CLI also accepts project prompt paths for imported predictions.
            candidates = tuple(dict.fromkeys((bundled, path)))
        for candidate in candidates:
            try:
                return dataset_hash(candidate)
            except FileNotFoundError:
                continue
    return None


def _read_run_meta(run_dir: Path) -> _Record:
    try:
        metadata = json.loads((run_dir / "run_meta.json").read_text(encoding="utf-8"), parse_constant=_reject_constant)
    except FileNotFoundError:
        return {}
    except (ValueError, RecursionError):
        raise EvaluationError("run_meta.json is not valid JSON") from None
    if not isinstance(metadata, dict):
        raise EvaluationError("run_meta.json must be a JSON object")
    for field in _META_FIELDS:
        value = metadata.get(field)
        if value is not None and (not isinstance(value, str) or not value.strip()):
            raise EvaluationError(f"run_meta.json: {field} must be a non-empty string")
    return metadata


def evaluation_items(items: list[GoldenItem], run_meta: _Record) -> list[GoldenItem]:
    """Select the original generation scope and any scopes added on resume."""
    if "filters" not in run_meta:
        return items
    resumed = run_meta.get("resume_filters", [])
    if not isinstance(resumed, list):
        raise EvaluationError("run_meta.json: resume_filters must be a list")
    selected_ids: set[str] = set()
    for filters in [run_meta["filters"], *resumed]:
        if not isinstance(filters, dict):
            raise EvaluationError("run_meta.json: filters must be an object")
        limit, difficulty, ids = (filters.get(key) for key in ("limit", "difficulty", "ids"))
        if (limit is not None and (type(limit) is not int or limit < 0)
            or difficulty is not None and not isinstance(difficulty, str)
            or ids is not None and (not isinstance(ids, list) or any(not isinstance(item, str) for item in ids))):
            raise EvaluationError("run_meta.json: invalid generation filters")
        selected_ids.update(item.id for item in filter_items(items, limit=limit, difficulty=difficulty, ids=ids))
    return [item for item in items if item.id in selected_ids]


def _write_outputs(run_dir: Path, results: list[_Record], summary: _Record) -> None:
    with TemporaryDirectory(dir=run_dir) as staging_dir:
        staged_results = Path(staging_dir) / "results.jsonl"
        staged_summary = Path(staging_dir) / "summary.json"
        with staged_results.open("w", encoding="utf-8") as output:
            for row in results:
                output.write(json.dumps(mask_secrets(row), ensure_ascii=False, allow_nan=False) + "\n")
        with staged_summary.open("w", encoding="utf-8") as output:
            json.dump(summary, output, indent=2, ensure_ascii=False, allow_nan=False)
            output.write("\n")
        results_path = run_dir / staged_results.name
        previous_results = Path(staging_dir) / "previous-results.jsonl"
        had_results = results_path.exists() or results_path.is_symlink()
        if had_results:
            copy2(results_path, previous_results, follow_symlinks=False)
        staged_results.replace(results_path)
        try:
            staged_summary.replace(run_dir / staged_summary.name)
        except OSError:
            if had_results:
                previous_results.replace(results_path)
            else:
                results_path.unlink()
            raise


def evaluate(
    config: Config, run: str | Path, executor: Executor, *,
    on_progress: Callable[[_Record], None] | None = None,
    should_cancel: Callable[[], bool] | None = None,
    prompt_in_run_only: bool = False,
) -> _Record:
    """Score a run's predictions and publish its per-item and aggregate results."""
    started_at = datetime.now(UTC)
    require_resolved(config.concurrency)
    require_resolved(config.scoring)
    if config.scoring.strict_order not in ("auto", "always", "never"):
        raise EvaluationError("scoring.strict_order must be auto, always, or never")
    if not isfinite(float(config.scoring.float_tol)) or float(config.scoring.float_tol) < 0:
        raise EvaluationError("scoring.float_tol must be finite and non-negative")
    weights = {key: float(weight) for key, weight in config.scoring.difficulty_weights.items()}
    if any(not isfinite(weight) or weight < 0 for weight in weights.values()):
        raise EvaluationError("scoring.difficulty_weights must be finite and non-negative")
    if int(config.concurrency) <= 0:
        raise EvaluationError("concurrency must be a positive integer")

    run_dir = Path(run)
    predictions, metadata = _read_predictions(run_dir / "predictions.jsonl")
    run_meta = _read_run_meta(run_dir)
    metadata.update({field: run_meta[field] for field in _META_FIELDS if run_meta.get(field) is not None})
    run_id = metadata.get("run_id") or run_dir.resolve().name
    system = metadata.get("system")
    model = metadata.get("model") or next((entry.llm.model for entry in config.systems if entry.name == system), None)
    prompt_hash = _prompt_hash(run_dir, metadata, in_run_only=prompt_in_run_only)
    items, errors = load_dataset(config.dataset.path, config.dataset.field_map)
    if errors:
        raise EvaluationError(f"Golden dataset has {len(errors)} error(s). {errors[0]}")
    golden_hash = dataset_hash(config.dataset.path)
    if run_meta.get("dataset_hash") not in (None, golden_hash):
        raise EvaluationError("Golden dataset differs from the dataset recorded at generation")
    if run_meta.get("dataset_field_map") not in (None, config.dataset.field_map):
        raise EvaluationError("Dataset field mapping differs from the mapping recorded at generation")
    items = evaluation_items(items, run_meta)

    remaining = Counter((item.db_host, item.gold_sql) for item in items)
    cache: dict[tuple[str, str], Future[ExecResult]] = {}
    lock = Lock()

    def score_item(item: GoldenItem) -> _Record:
        key = (item.db_host, item.gold_sql)
        with lock:
            gold = cache.get(key)
            execute_gold = gold is None
            if gold is None:
                gold = cache[key] = Future()
            remaining[key] -= 1
            if remaining[key] == 0:
                # Workers already holding the future can still use it.
                del cache[key]
        if execute_gold:
            try:
                gold.set_result(executor.execute(*key))
            except BaseException as exc:
                gold.set_exception(exc)
        return _score(item, predictions.get(item.id, {}), gold.result(), executor, config.scoring, run_id, system)

    def report(row: _Record, done: int) -> None:
        if on_progress is not None:
            reason = row["mismatch_reason"]
            status = "error" if reason in ("gold_error", "pred_error") else row["status"]
            if reason == "timeout":
                status = "timeout"
            on_progress({
                "phase": "evaluate", "id": row["id"], "status": status,
                "ex": row["ex"], "mismatch_reason": reason, "done": done, "total": len(items),
            })

    workers = int(config.concurrency)
    remaining_items = iter(items)
    pending: set[Future[_Record]] = set()
    scored: dict[str, _Record] = {}
    with ThreadPoolExecutor(max_workers=workers) as pool:
        while True:
            while len(pending) < workers and not (should_cancel and should_cancel()):
                item = next(remaining_items, None)
                if item is None:
                    break
                pending.add(pool.submit(score_item, item))
            if not pending:
                break
            completed, pending = wait(pending, return_when=FIRST_COMPLETED)
            for future in completed:
                row = future.result()
                scored[row["id"]] = row
                report(row, len(scored))
    if should_cancel is not None and should_cancel():
        raise EvaluationCancelled
    results = [scored[item.id] for item in items]

    summary = {
        "meta": {
            "run_id": run_id, "system": system, "model": model, "config": config.masked_dump(),
            "difficulty_order": list(weights),
            "dataset_hash": golden_hash, "prompt_hash": prompt_hash, "git_commit": _git_commit(),
            "package_versions": _package_versions(), "started_at": started_at.isoformat(),
            "finished_at": datetime.now(UTC).isoformat(),
            **{
                field: mask_secrets(run_meta[field])
                for field in ("system_config", "schema_hash", "mcp_tools_hash", "filters", "resume_filters")
                if field in run_meta
            },
        },
        "metrics": compute_metrics(results, weights),
    }
    if should_cancel is not None and should_cancel():
        raise EvaluationCancelled
    _write_outputs(run_dir, results, summary)
    return summary
