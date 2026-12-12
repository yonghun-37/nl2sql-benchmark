import json
import re
from collections.abc import Callable, Generator, Sequence
from contextlib import closing
from dataclasses import asdict, replace
from pathlib import Path

from nl2sql_bench.config import ConfigError, secret_pattern
from nl2sql_bench.pipeline.evaluate import evaluation_items
from nl2sql_bench.report.load import (
    TRACK_MISMATCH_WARNING, QuestionKey, Record, Run, is_scored, load_runs, question_key, run_labels,
)
from nl2sql_bench.scoring.metrics import order_difficulties
from nl2sql_bench.scoring.paired import paired_compare
from nl2sql_bench.settings import string_list
from nl2sql_bench.types import GoldenItem
from nl2sql_bench.web.storage import InvalidRunPath, artifact, mask_run_data, read_object

METRIC_FIELDS = (
    "benchmark_index", "ex", "ex_ci_95", "valid_sql_rate", "latency_ms", "total_tokens", "mismatch_reasons",
    "r_ves", "tool_calls_mean", "max_steps_hit_rate", "run_sql_calls_mean", "run_sql_policy_blocks",
)

ITEM_FIELDS = (
    "id", "question", "difficulty", "db_host", "gold_sql", "pred_sql", "status", "gold_exec",
    "pred_exec", "mismatch_reason", "ex", "valid_sql", "em_norm", "error",
    "gold_from", "gold_preview", "pred_preview",
)


def read_metadata(directory: Path) -> tuple[Record | None, Record | None]:
    return read_object(artifact(directory, "summary.json")), read_object(artifact(directory, "run_meta.json"))


def legacy_job(directory: Path, summary: Record | None, run_meta: Record | None) -> Record:
    meta = (summary or {}).get("meta", {})
    return {
        "run_id": directory.name,
        "system": meta.get("system") or (run_meta or {}).get("system"),
        "job_status": "done" if summary is not None else "interrupted",
        "started_at": meta.get("started_at"), "finished_at": meta.get("finished_at"),
        "error": None,
    }


def _rows(directory: Path, filename: str) -> Generator[Record, None, None]:
    try:
        with artifact(directory, filename).open("rb") as source:
            for line in source:
                if not line.strip():
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    # Generation resumes by truncating a partial final prediction.
                    if filename == "predictions.jsonl" and not line.endswith(b"\n"):
                        return
                    raise
                if not isinstance(row, dict):
                    raise ValueError(f"{filename} must contain JSON objects")
                yield row
    except FileNotFoundError:
        pass


def read_item(directory: Path, filename: str, qid: str) -> Record | None:
    with closing(_rows(directory, filename)) as rows:
        return next((row for row in rows if row.get("id") == qid), None)


def prediction_states(directory: Path) -> list[Record]:
    return [
        {"id": row["id"], "status": row.get("status") or ("ok" if row.get("pred_sql") else "no_sql")}
        for row in _rows(directory, "predictions.jsonl") if isinstance(row.get("id"), str)
    ]


def result_states(directory: Path, judgments: dict[str, Record] | None = None) -> list[Record]:
    fields = ("id", "difficulty", "status", "ex", "mismatch_reason")
    states = []
    for row in _rows(directory, "results.jsonl"):
        if not isinstance(row.get("id"), str):
            continue
        state = {key: row.get(key) for key in fields}
        if judgments is not None and row["id"] in judgments:
            state["judge_verdict"] = judgments[row["id"]]["verdict"]
        for side in ("gold", "pred"):
            execution = row.get(f"{side}_exec")
            if isinstance(execution, dict) and (category := execution.get("error_category")):
                state[f"{side}_error_category"] = category
            elif (side == "gold" and row.get("mismatch_reason") == "gold_error") or (
                side == "pred" and isinstance(execution, dict) and execution.get("error")
            ):
                state[f"{side}_error_category"] = "other"
        states.append(state)
    return states


def trace_summary(directory: Path, trace_path: object, *, redact: re.Pattern[str] | None) -> Record | None:
    if not isinstance(trace_path, str) or not trace_path.startswith("traces/"):
        return None
    try:
        trace = read_object(artifact(directory, trace_path))
    except InvalidRunPath:
        return None
    if not trace:
        return None

    trace = mask_run_data(mask_run_data(trace, secret_pattern(trace)), redact)
    sql_calls = {entry["call_id"]: entry for entry in trace.get("run_sql", []) if isinstance(entry, dict)
                 and isinstance(entry.get("call_id"), str)}
    calls: list[Record] = []
    by_id: dict[str, Record] = {}
    for message in trace.get("messages", []):
        if message.get("role") == "assistant":
            for call in message.get("tool_calls", []):
                entry = {"name": call.get("name"), "arguments": call.get("arguments"), "result": None}
                sql_call = sql_calls.get(call.get("id"))
                if entry["name"] == "run_sql" and sql_call is not None:
                    entry.update({key: sql_call.get(key) for key in ("status", "row_count", "elapsed_ms", "preview_truncated")})
                calls.append(entry)
                by_id[call.get("id")] = entry
        elif message.get("role") == "tool" and (entry := by_id.get(message.get("tool_call_id"))) is not None:
            content = message.get("content")
            if isinstance(content, str):
                entry["result"] = content[:4000 if entry["name"] == "run_sql" else 500]
    return {"tool_calls": calls}


def read_report_runs(directories: Sequence[Path], *config: object) -> list[Run]:
    for directory in directories:
        for filename in ("summary.json", "run_meta.json", "results.jsonl"):
            artifact(directory, filename)

    runs = []
    for directory, run in zip(directories, load_runs(directories), strict=True):
        raw = [*config, *read_metadata(directory), run.results]
        redact = secret_pattern(raw)
        runs.append(replace(
            run, meta=mask_run_data(run.meta, redact),
            system_config=mask_run_data(run.system_config, redact),
            overall=mask_run_data(run.overall, redact),
            by_difficulty=mask_run_data({"by_difficulty": run.by_difficulty}, redact)["by_difficulty"],
            results={qid: mask_run_data(row, redact) for qid, row in run.results.items()},
        ))
    return runs


def compare_runs(runs: Sequence[Run], ids: Sequence[str], *, dataset_hash: str | None = None) -> Record:
    leaderboard = []
    by_difficulty = {}
    mismatch_reasons = {}
    matrix: dict[QuestionKey, Record] = {}
    observed: set[str] = set()
    question_sets = [{question_key(row) for row in run.results.values()} for run in runs]
    common = set.intersection(*question_sets) if question_sets else set()
    keys_by_id: dict[str, set[QuestionKey]] = {}
    for questions in question_sets:
        for key in questions:
            keys_by_id.setdefault(key[0], set()).add(key)

    for run, run_id, label in zip(runs, ids, run_labels(runs), strict=True):
        overall = {key: run.overall.get(key) for key in METRIC_FIELDS}
        digest = run.report_meta.get("dataset_hash")
        leaderboard.append({
            **run.meta, "run_id": run_id, "label": label, "overall": overall, "dataset_hash": digest,
            "different_gold": bool(dataset_hash and digest and digest != dataset_hash),
        })
        by_difficulty[run_id] = {difficulty: metrics.get("ex") for difficulty, metrics in run.by_difficulty.items()}
        mismatch_reasons[run_id] = overall["mismatch_reasons"]
        observed.update(run.by_difficulty)
        for row in run.results.values():
            difficulty = row.get("difficulty")
            if isinstance(difficulty, str):
                observed.add(difficulty)
            entry = matrix.setdefault(question_key(row), {
                key: row.get(key) for key in ("id", "question", "db_host", "difficulty")
            })
            entry.setdefault("cells", {})[run_id] = {
                "ex": row["ex"] if is_scored(row) else None,
                "status": row.get("status"), "mismatch_reason": row.get("mismatch_reason"),
            }

    payload = {
        "leaderboard": leaderboard, "by_difficulty": by_difficulty, "mismatch_reasons": mismatch_reasons,
        "difficulties": order_difficulties(observed, (name for run in runs for name in run.difficulty_order)),
        "matrix": list(matrix.values()),
        "snapshot_mismatch": len({run.meta.get("snapshot_id") for run in runs}) > 1,
        "track_warning": TRACK_MISMATCH_WARNING if len({run.meta.get("track", "no_exec") for run in runs}) > 1 else None,
        "dataset_mismatch": len({row["dataset_hash"] for row in leaderboard if row["dataset_hash"]}) > 1,
        "question_set_mismatch": {
            "mismatch": any(questions != common for questions in question_sets),
            "common_count": len(common),
            "changed_id_count": sum(len(keys) > 1 for keys in keys_by_id.values()),
            "per_run_counts": {run_id: len(questions) for run_id, questions in zip(ids, question_sets, strict=True)},
        },
    }
    if len(runs) == 2:
        payload["paired"] = asdict(paired_compare(runs[0].results, runs[1].results))
    elif len(runs) > 2:
        payload["paired_vs_first"] = [
            {"run_id": run_id, **asdict(paired_compare(runs[0].results, run.results))}
            for run_id, run in zip(ids[1:], runs[1:], strict=True)
        ]
    return payload


def run_outcome(row: Record | None) -> str:
    if row is None or row.get("mismatch_reason") == "no_sql":
        return "unsubmitted"
    if row.get("mismatch_reason") in {"gold_error", "gold_missing", "pred_error", "timeout"} or row.get("status") in {"error", "timeout"}:
        return "error"
    if row.get("status") == "no_sql":
        return "unsubmitted"
    if row.get("ex") is False:
        return "wrong"
    return "correct" if row.get("ex") is True else "pending"


def _run_id(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ConfigError("Specify a run ID")
    return value


def select_run_questions(
    kind: str, value: object, items: list[GoldenItem], directory: Callable[[str], Path],
) -> list[str]:
    """Resolve selections from scored results or earlier generation scopes."""
    if kind == "all_wrong":
        if not isinstance(value, dict) or value.keys() != {"run_ids"}:
            raise ConfigError("all_wrong requires run_ids")
        ids = string_list(value["run_ids"], "run_ids")
        if not ids:
            raise ConfigError("Select at least one run")
        groups = [{row["id"] for row in result_states(directory(run_id)) if run_outcome(row) == "wrong"}
                  for run_id in ids]
        return sorted(set.intersection(*groups))

    if kind == "from_run":
        if not isinstance(value, dict) or value.keys() != {"run_id", "statuses"}:
            raise ConfigError("from_run requires run_id and statuses")
        statuses = set(string_list(value["statuses"], "statuses"))
        if statuses - {"wrong", "error", "unsubmitted", "no_sql", "missing"}:
            raise ConfigError("statuses must use wrong, error, or unsubmitted")
        if statuses & {"no_sql", "missing"}:
            statuses.add("unsubmitted")
    else:
        statuses = set()
    run_id = value.get("run_id") if isinstance(value, dict) else value
    path = directory(_run_id(run_id))
    run_meta = read_object(artifact(path, "run_meta.json")) or {}
    results = {row["id"]: row for row in result_states(path)}
    predictions = {row["id"]: row for row in prediction_states(path)}
    saved_ids = (run_meta.get("spec") or {}).get("questions", {}).get("ids")
    if isinstance(saved_ids, list):
        scope = string_list(saved_ids, "recorded question IDs")
    elif results:
        scope = list(results)
    elif "filters" in run_meta:
        scope = [item.id for item in evaluation_items(items, run_meta)]
    else:
        scope = list(predictions)
    if kind == "same_as_run":
        return scope
    return [qid for qid in scope if run_outcome(results.get(qid, predictions.get(qid))) in statuses]
