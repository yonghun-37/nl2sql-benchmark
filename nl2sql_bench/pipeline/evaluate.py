import json
import logging
import subprocess
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from contextlib import closing
from dataclasses import asdict, replace
from datetime import UTC, datetime
from importlib.metadata import PackageNotFoundError, version
from math import isfinite
from pathlib import Path
from re import Pattern
from shutil import copy2
from tempfile import TemporaryDirectory
from threading import Lock
from typing import Any, BinaryIO, NoReturn

from nl2sql_bench.config import Config, ScoringConfig, mask_secrets, require_resolved, secret_pattern
from nl2sql_bench.dataset import dataset_hash, filter_items, read_dataset, same_dataset_fields
from nl2sql_bench.executor.clickhouse import Executor
from nl2sql_bench.gold.snapshot import DEFAULT_SNAPSHOTS_DIR, load_current
from nl2sql_bench.leakage import LEAKAGE_FILE, LeakHit, scan_traces
from nl2sql_bench.pipeline.locking import acquire_prediction_lock
from nl2sql_bench.report.ledger import LEDGER_NAME, append_ledger, ledger_entry
from nl2sql_bench.report.single import build_run_reports
from nl2sql_bench.scoring.compare import compare_with_alignment, row_order_matters
from nl2sql_bench.scoring.metrics import STOP_REASONS, UNGRADED_REASONS, compute_metrics
from nl2sql_bench.scoring.judge import RESULT_MISMATCHES
from nl2sql_bench.scoring.preview import result_preview, result_previews
from nl2sql_bench.scoring.sql_norm import em_norm
from nl2sql_bench.scoring.ves import measure_ves
from nl2sql_bench.types import ExecResult, GoldenItem


type _Record = dict[str, Any]
_STATUSES = {"ok", "no_sql", "error", "timeout"}
_COUNTS = ("input_tokens", "output_tokens", "llm_calls", "tool_calls", "run_sql_policy_blocks")
_META_FIELDS = ("run_id", "system", "model", "prompt_hash", "prompt_path")
_LOG = logging.getLogger(__name__)


class EvaluationError(ValueError):
    """Evaluation input could not be used."""


class EvaluationCancelled(Exception):
    """In-flight items finished and evaluation stopped without publishing partial results."""


def _reject_constant(value: str) -> NoReturn:
    raise ValueError(f"Invalid JSON constant {value}")


def _read_predictions(source: BinaryIO) -> tuple[dict[str, _Record], dict[str, str]]:
    records: dict[str, _Record] = {}
    metadata: dict[str, str] = {}
    for line_number, line in enumerate(source, start=1):
        if not line.strip():
            continue
        location = f"predictions.jsonl line {line_number}"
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
        stop_reason = row.get("stop_reason")
        if stop_reason is not None and (not isinstance(stop_reason, str) or stop_reason not in STOP_REASONS):
            raise EvaluationError(f"{location}: unknown stop_reason")
        for field in _COUNTS:
            value = row.get(field)
            if value is not None and (type(value) is not int or value < 0):
                raise EvaluationError(f"{location}: {field} must be a non-negative integer")
        latency = row.get("latency_ms")
        if latency is not None and (type(latency) not in (int, float) or latency < 0 or not isfinite(latency)):
            raise EvaluationError(f"{location}: latency_ms must be finite and non-negative")
        row.pop("ves", None)
        row.pop("ves_clock", None)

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
    summary = {"ok": result.ok, "rows": len(result.rows), "ms": result.ms, "error": result.error}
    if result.error_type in {"gold_error", "gold_missing"} or (
        result.error_type in {"pred_error", "timeout"} and result.error is not None
    ):
        summary["error_type"] = result.error_type
    if result.error_category is not None:
        summary.update(error_category=result.error_category, error_code=result.error_code, error_name=result.error_name)
    return summary


def _score(
    item: GoldenItem, prediction: _Record, gold: ExecResult, executor: Executor,
    scoring: ScoringConfig, run_id: str, system: str | None, gold_from: str, redact: Pattern[str] | None,
    should_cancel: Callable[[], bool] | None,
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
    ordered = gold.ok and pred.ok and row_order_matters(item.gold_sql, scoring)
    ex, reason, alignment = compare_with_alignment(gold, pred, ordered, scoring)
    gold_preview, pred_preview = result_previews(
        gold, pred, alignment, float(scoring.float_tol), ordered=ordered, matched=ex, redact=redact,
    )
    judge_preview = (
        {"judge_pred_preview": result_preview(pred, redact)}
        if reason in RESULT_MISMATCHES and alignment is not None else {}
    )
    if gold.ok and status == "no_sql":
        reason = "no_sql"
    efficiency = {}
    if scoring.ves.enabled:
        timed = getattr(executor, "execute_timed", executor.execute)
        ves = measure_ves(
            timed, item.db_host, item.gold_sql, pred_sql if ex else None, scoring.ves.repeats, should_cancel,
        )
        efficiency = {"ves": ves, "ves_clock": ves["clock"]}
    if not gold.ok and gold.error_type != "gold_missing":
        gold = replace(gold, error_type="gold_error")
    return {
        **{key: value for key, value in prediction.items() if key != "judge_pred_preview"},
        "id": item.id, "run_id": run_id, "system": system,
        "difficulty": item.difficulty, "db_host": item.db_host, "question": item.question,
        "gold_sql": item.gold_sql, "pred_sql": pred_sql, "status": status,
        "gold_exec": _exec_summary(gold), "pred_exec": _exec_summary(pred), "gold_from": gold_from,
        "gold_preview": gold_preview, "pred_preview": pred_preview,
        "ex": ex, "valid_sql": pred.ok, "em_norm": exact_match, "mismatch_reason": reason,
        **judge_preview, **efficiency,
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


def _write_outputs(
    run_dir: Path, results: list[_Record], summary: _Record, run_meta: _Record, redact: Pattern[str] | None,
    hits: list[LeakHit],
) -> None:
    with TemporaryDirectory(dir=run_dir) as staging_dir:
        stage = Path(staging_dir)
        names = ("results.jsonl", "run_meta.json", LEAKAGE_FILE, "summary.json")
        with (stage / "results.jsonl").open("w", encoding="utf-8") as output:
            for row in results:
                safe = mask_secrets(row, label_maps={"tool_calls_by_name"})
                for key in ("gold_sql", "pred_sql", "question", "error", "ves", "judge_pred_preview"):
                    if key in safe:
                        safe[key] = mask_secrets(safe[key], redact=redact)
                for side in ("gold_exec", "pred_exec"):
                    execution = safe[side]
                    if execution["error"] is not None:
                        execution["error"] = mask_secrets(execution["error"], redact=redact)[:500]
                    if "error_name" in execution:
                        execution["error_name"] = mask_secrets(execution["error_name"], redact=redact)
                output.write(json.dumps(safe, ensure_ascii=False, allow_nan=False) + "\n")
        metadata = mask_secrets(run_meta, label_maps={"dataset_field_map", "mcp_servers", "mcp_catalog_hashes"})
        for name, payload in (("run_meta.json", metadata), (LEAKAGE_FILE, [asdict(hit) for hit in hits]),
                              ("summary.json", summary)):
            with (stage / name).open("w", encoding="utf-8") as output:
                json.dump(payload, output, indent=2, ensure_ascii=False, allow_nan=False)
                output.write("\n")

        backups = stage / "previous"
        backups.mkdir()
        published: list[str] = []
        for name in names:
            path = run_dir / name
            if path.exists() or path.is_symlink():
                copy2(path, backups / name, follow_symlinks=False)
        try:
            for name in names:
                (stage / name).replace(run_dir / name)
                published.append(name)
        except OSError:
            for name in reversed(published):
                backup = backups / name
                if backup.exists() or backup.is_symlink():
                    backup.replace(run_dir / name)
                else:
                    (run_dir / name).unlink()
            raise


def _publish_reports_and_ledger(
    run_dir: Path, summary: _Record, run_meta: _Record, redact: Pattern[str] | None, *, reeval: bool,
    redaction_sources: Sequence[object],
) -> None:
    try:
        build_run_reports(run_dir, redaction_sources=redaction_sources)
    except Exception as exc:
        _LOG.warning("Could not write the run report (%s)", type(exc).__name__)
        summary["report_warning"] = "평가 보고서를 저장하지 못했습니다."
    try:
        entry = ledger_entry(summary, run_meta, run_dir.resolve().name, reeval=reeval)
        append_ledger(run_dir.resolve().parent / LEDGER_NAME, mask_secrets(entry, redact=redact))
    except Exception as exc:
        _LOG.warning("Could not append to the run ledger (%s)", type(exc).__name__)
        summary["ledger_warning"] = "평가 기록을 원장에 저장하지 못했습니다."
    if "report_warning" in summary or "ledger_warning" in summary:
        try:
            with TemporaryDirectory(dir=run_dir) as staging:
                path = Path(staging) / "summary.json"
                path.write_text(json.dumps(summary, ensure_ascii=False, allow_nan=False, indent=2) + "\n",
                                encoding="utf-8")
                path.replace(run_dir / path.name)
        except OSError:
            _LOG.warning("Could not save the report warning")


def evaluate(
    config: Config, run: str | Path, executor: Executor, *,
    on_progress: Callable[[_Record], None] | None = None,
    should_cancel: Callable[[], bool] | None = None,
    prompt_in_run_only: bool = False, snapshots_dir: Path = DEFAULT_SNAPSHOTS_DIR,
) -> _Record:
    """Score a run's predictions and publish its per-item and aggregate results."""
    run_dir = Path(run)
    with (run_dir / "predictions.jsonl").open("rb") as source:
        try:
            acquire_prediction_lock(source)
        except (BlockingIOError, PermissionError):
            raise EvaluationError("This run already has an active writer") from None
        return _evaluate(config, run_dir, source, executor, on_progress, should_cancel, prompt_in_run_only, snapshots_dir)


def _evaluate(
    config: Config, run_dir: Path, prediction_file: BinaryIO, executor: Executor,
    on_progress: Callable[[_Record], None] | None, should_cancel: Callable[[], bool] | None,
    prompt_in_run_only: bool, snapshots_dir: Path,
) -> _Record:
    started_at = datetime.now(UTC)
    require_resolved(config.concurrency)
    require_resolved(config.scoring)
    if config.scoring.strict_order not in ("auto", "always", "never"):
        raise EvaluationError("scoring.strict_order must be auto, always, or never")
    if not isfinite(float(config.scoring.float_tol)) or float(config.scoring.float_tol) < 0:
        raise EvaluationError("scoring.float_tol must be finite and non-negative")
    gold_source = config.scoring.gold_source
    if gold_source not in ("auto", "snapshot", "live"):
        raise EvaluationError("scoring.gold_source must be auto, snapshot, or live")
    weights = {key: float(weight) for key, weight in config.scoring.difficulty_weights.items()}
    if any(not isfinite(weight) or weight < 0 for weight in weights.values()):
        raise EvaluationError("scoring.difficulty_weights must be finite and non-negative")
    if int(config.concurrency) <= 0:
        raise EvaluationError("concurrency must be a positive integer")

    predictions, metadata = _read_predictions(prediction_file)
    run_meta = _read_run_meta(run_dir)
    reeval = (run_dir / "summary.json").exists()
    redaction_sources = [asdict(config), run_meta]
    redact = secret_pattern(redaction_sources)
    metadata.update({field: run_meta[field] for field in _META_FIELDS if run_meta.get(field) is not None})
    run_id = metadata.get("run_id") or run_dir.resolve().name
    system = metadata.get("system")
    configured_system = next((entry for entry in config.systems if entry.name == system), None)
    model = metadata.get("model") or (configured_system.llm.model if configured_system is not None else None)
    system_config = run_meta.get("system_config")
    system_type = system_config.get("type") if isinstance(system_config, dict) else None
    if system_type is None and configured_system is not None:
        system_type = configured_system.type
    prompt_hash = _prompt_hash(run_dir, metadata, in_run_only=prompt_in_run_only)
    dataset = read_dataset(config.dataset.path, config.dataset.field_map)
    if dataset.errors:
        raise EvaluationError(f"Golden dataset has {len(dataset.errors)} error(s). {dataset.errors[0]}")
    golden_hash = dataset.digest
    if run_meta.get("dataset_hash") not in (None, golden_hash):
        raise EvaluationError("Golden dataset differs from the dataset recorded at generation")
    recorded_map = run_meta.get("dataset_field_map")
    if recorded_map is not None and not same_dataset_fields(recorded_map, config.dataset.field_map):
        raise EvaluationError("Dataset field mapping differs from the mapping recorded at generation")
    items = evaluation_items(dataset.items, run_meta)

    snapshot = load_current(snapshots_dir) if gold_source != "live" else None
    matches = snapshot.matching_ids(items) if snapshot is not None else set()
    other_items = [item for item in items if item.id not in matches]

    def score_inputs() -> Iterator[tuple[GoldenItem, ExecResult | None, str]]:
        if snapshot is not None:
            for item, gold in snapshot.matching_results(items, matches):
                yield item, gold, "snapshot"
        for item in other_items:
            if gold_source == "snapshot":
                yield item, ExecResult(False, error="No matching gold snapshot result", error_type="gold_missing"), "missing"
            else:
                yield item, None, "live"

    remaining = Counter((item.db_host, item.gold_sql) for item in other_items)
    cache: dict[tuple[str, str], Future[ExecResult]] = {}
    lock = Lock()

    def live_gold(item: GoldenItem) -> ExecResult:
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
        return gold.result()

    def score_item(item: GoldenItem, gold: ExecResult | None, source: str) -> _Record:
        return _score(
            item, predictions.get(item.id, {}), live_gold(item) if gold is None else gold,
            executor, config.scoring, run_id, system, source, redact, should_cancel,
        )

    def report(row: _Record, done: int) -> None:
        if on_progress is not None:
            reason = row["mismatch_reason"]
            status = "error" if reason in UNGRADED_REASONS or reason == "pred_error" else row["status"]
            if reason == "timeout":
                status = "timeout"
            on_progress({
                "phase": "evaluate", "id": row["id"], "status": status,
                "ex": row["ex"], "mismatch_reason": reason, "done": done, "total": len(items),
            })

    workers = int(config.concurrency)
    pending: set[Future[_Record]] = set()
    scored: dict[str, _Record] = {}
    with closing(score_inputs()) as inputs, ThreadPoolExecutor(max_workers=workers) as pool:
        while True:
            while len(pending) < workers and not (should_cancel and should_cancel()):
                score_input = next(inputs, None)
                if score_input is None:
                    break
                pending.add(pool.submit(score_item, *score_input))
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

    sources = Counter(row["gold_from"] for row in results)
    gold_metadata = {
        "gold_source": gold_source, "snapshot_id": snapshot.manifest["snapshot_id"] if snapshot is not None else None,
        "snapshot_items": sources["snapshot"], "live_items": sources["live"], "missing_items": sources["missing"],
    }
    breakdown: dict[str, Counter[str]] = {"gold": Counter(), "pred": Counter()}
    for row in results:
        for side, counts in breakdown.items():
            execution = row[f"{side}_exec"]
            category = execution.get("error_category")
            if category or execution.get("error_type") in {"gold_error", "pred_error", "timeout"}:
                counts[category or "other"] += 1
    effective_modes = getattr(executor, "effective_modes", None)
    modes = effective_modes() if effective_modes is not None else {}
    hosts = {item.db_host for item in items}
    leakage = scan_traces(run_dir, dataset.items, trace_limit=config.trace.max_chars,
                          system_type=system_type, redact=redact)
    track = "exec" if run_meta.get("track") == "exec" else "no_exec"
    summary = {
        "meta": {
            **gold_metadata,
            **mask_secrets({"run_id": run_id, "system": system, "model": model}, redact=redact),
            "system_type": system_type,
            "track": track,
            "config": config.masked_dump(),
            "difficulty_order": list(weights),
            "dataset_hash": golden_hash, "prompt_hash": prompt_hash, "git_commit": _git_commit(),
            "package_versions": _package_versions(), "started_at": started_at.isoformat(),
            "finished_at": datetime.now(UTC).isoformat(),
            **{
                field: mask_secrets(run_meta[field])
                for field in ("system_config", "schema_hash", "mcp_tools_hash", "filters", "resume_filters",
                              "prompt", "prompt_leakage_suspected", "reference_date", "exec_limits",
                              "solver_clickhouse_settings_modes", "solver_limits_notice")
                if field in run_meta
            },
        },
        "metrics": compute_metrics(results, weights, system_type=system_type, ves_enabled=config.scoring.ves.enabled,
                                   track=track),
        "error_breakdown": breakdown,
        "leakage": leakage.summary(),
    }
    if should_cancel is not None and should_cancel():
        raise EvaluationCancelled
    safe_modes = mask_secrets({host: mode for host, mode in modes.items() if host in hosts}, redact=redact, redact_keys=True)
    published_meta = {
        **run_meta, **gold_metadata, "ves_enabled": config.scoring.ves.enabled, "track": track,
        "clickhouse_settings_modes": safe_modes,
    }
    _write_outputs(run_dir, results, summary, published_meta, redact, leakage.hits)
    _publish_reports_and_ledger(
        run_dir, summary, published_meta, redact, reeval=reeval, redaction_sources=redaction_sources,
    )
    return summary
