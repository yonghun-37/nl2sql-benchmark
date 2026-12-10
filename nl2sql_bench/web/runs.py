import json
import re
from collections.abc import Generator, Sequence
from contextlib import closing
from dataclasses import replace
from pathlib import Path

from nl2sql_bench.config import secret_pattern
from nl2sql_bench.report.load import QuestionKey, Record, Run, is_scored, load_runs, question_key, run_labels
from nl2sql_bench.scoring.metrics import order_difficulties
from nl2sql_bench.web.storage import InvalidRunPath, artifact, mask_run_data, read_object

METRIC_FIELDS = (
    "benchmark_index", "ex", "ex_ci_95", "valid_sql_rate", "latency_ms", "total_tokens", "mismatch_reasons",
)

ITEM_FIELDS = (
    "id", "question", "difficulty", "db_host", "gold_sql", "pred_sql", "status", "gold_exec",
    "pred_exec", "mismatch_reason", "ex", "valid_sql", "em_norm", "error",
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


def result_states(directory: Path) -> list[Record]:
    fields = ("id", "difficulty", "status", "ex", "mismatch_reason")
    return [
        {key: row.get(key) for key in fields}
        for row in _rows(directory, "results.jsonl")
        if isinstance(row.get("id"), str)
    ]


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
    calls: list[Record] = []
    by_id: dict[str, Record] = {}
    for message in trace.get("messages", []):
        if message.get("role") == "assistant":
            for call in message.get("tool_calls", []):
                entry = {"name": call.get("name"), "arguments": call.get("arguments"), "result": None}
                calls.append(entry)
                by_id[call.get("id")] = entry
        elif message.get("role") == "tool" and (entry := by_id.get(message.get("tool_call_id"))) is not None:
            content = message.get("content")
            if isinstance(content, str):
                entry["result"] = content[:500]
    return {"tool_calls": calls}


def read_report_runs(directories: Sequence[Path], config: Record) -> list[Run]:
    for directory in directories:
        for filename in ("summary.json", "run_meta.json", "results.jsonl"):
            artifact(directory, filename)

    runs = []
    for directory, run in zip(directories, load_runs(directories), strict=True):
        raw = [config, *read_metadata(directory), run.results]
        redact = secret_pattern(raw)
        runs.append(replace(
            run, meta=mask_run_data(run.meta, redact),
            system_config=mask_run_data(run.system_config, redact),
            overall=mask_run_data(run.overall, redact),
            by_difficulty=mask_run_data({"by_difficulty": run.by_difficulty}, redact)["by_difficulty"],
            results={qid: mask_run_data(row, redact) for qid, row in run.results.items()},
        ))
    return runs


def compare_runs(runs: Sequence[Run], ids: Sequence[str]) -> Record:
    leaderboard = []
    by_difficulty = {}
    mismatch_reasons = {}
    matrix: dict[QuestionKey, Record] = {}
    observed: set[str] = set()

    for run, run_id, label in zip(runs, ids, run_labels(runs), strict=True):
        overall = {key: run.overall.get(key) for key in METRIC_FIELDS}
        leaderboard.append({**run.meta, "run_id": run_id, "label": label, "overall": overall})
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

    return {
        "leaderboard": leaderboard, "by_difficulty": by_difficulty, "mismatch_reasons": mismatch_reasons,
        "difficulties": order_difficulties(observed, (name for run in runs for name in run.difficulty_order)),
        "matrix": list(matrix.values()),
    }
