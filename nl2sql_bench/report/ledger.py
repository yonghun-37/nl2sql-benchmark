import csv
import hashlib
import json
from pathlib import Path

from nl2sql_bench.pipeline.locking import acquire_file_lock, repair_jsonl_tail
from nl2sql_bench.report.load import Record, load_runs, mcp_metadata, prompt_label
from nl2sql_bench.scoring.judge import JUDGE_FILE, REVIEW_FILE


LEDGER_NAME = "ledger.jsonl"
_AUX_FIELDS = ("ex_judge", "ex_review", "judge_agreement_count", "reviewed_count", "judge_agreement",
               "judge_calls", "judge_tokens")
_CSV_FIELDS = (
    "run_id", "run_dir", "finished_at", "system", "model", "prompt_hash", "prompt_name", "prompt_leakage_suspected", "mcp_digest", "dataset_hash",
    "items", "snapshot_id", "benchmark_index", "ci", "ex", "ex_ci_95", "r_ves", "valid_sql_rate",
    "latency_p50_ms", "tokens", "tool_calls_mean", "track", "run_sql_calls_mean", "run_sql_policy_blocks", "reeval",
    *_AUX_FIELDS,
)


def ledger_entry(summary: Record, run_meta: Record, run_dir: str, *, reeval: bool) -> Record:
    meta = summary["meta"]
    overall = summary["metrics"]["overall"]
    mcp = mcp_metadata(meta, run_meta)
    digest = None
    if mcp:
        identity = {"servers": mcp, "tools_hash": run_meta.get("mcp_tools_hash")}
        digest = hashlib.sha256(json.dumps(identity, sort_keys=True).encode("utf-8")).hexdigest()
    return {
        **{key: meta.get(key) for key in ("run_id", "finished_at", "system", "model", "prompt_hash",
                                        "dataset_hash", "snapshot_id")},
        **{key: overall.get(key) for key in ("items", "benchmark_index", "ex", "ex_ci_95", "r_ves",
                                           "valid_sql_rate", "tool_calls_mean", "run_sql_calls_mean", "run_sql_policy_blocks")},
        "track": meta.get("track") or run_meta.get("track") or "no_exec",
        "run_dir": run_dir, "mcp_digest": digest, "ci": overall.get("benchmark_index_ci_95"),
        "latency_p50_ms": overall["latency_ms"]["p50"], "tokens": overall["total_tokens"]["sum"],
        "prompt_name": prompt_label(meta),
        "prompt_leakage_suspected": bool(meta.get("prompt_leakage_suspected")),
        "reeval": reeval,
    }


def append_ledger(path: Path, entry: Record) -> None:
    data = (json.dumps(entry, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8")
    if path.is_symlink():
        raise OSError("Invalid ledger path")
    with path.open("a+b", buffering=0) as output:
        acquire_file_lock(output)
        pos = repair_jsonl_tail(output)
        try:
            if output.write(data) != len(data):
                raise OSError("Incomplete ledger write")
        except OSError:
            output.truncate(pos)
            raise


def read_ledger(path: Path) -> list[Record]:
    """Return the last line for each run ID in descending finish time."""
    latest: dict[str, Record] = {}
    try:
        with path.open("rb") as source:
            acquire_file_lock(source)
            for line in source:
                if not line.strip() or not line.endswith(b"\n"):
                    continue
                row = json.loads(line)
                if not isinstance(row, dict) or not isinstance(row.get("run_id"), str):
                    raise ValueError("Invalid run ledger entry")
                latest.pop(row["run_id"], None)
                latest[row["run_id"]] = {"track": "no_exec", **row}
    except FileNotFoundError:
        return []
    return sorted(reversed(latest.values()), key=lambda row: row.get("finished_at") or "", reverse=True)


def write_ledger_csv(rows: list[Record], path: Path, *, runs_dir: Path | None = None) -> None:
    def with_auxiliary(row: Record) -> Record:
        name = row.get("run_dir") or row["run_id"]
        if runs_dir is None or not isinstance(name, str) or Path(name).name != name or name in {"", ".", ".."}:
            return row
        directory = runs_dir / name
        if directory.is_symlink() or not any((directory / file).is_file() for file in (JUDGE_FILE, REVIEW_FILE)):
            return row
        try:
            run, = load_runs([directory])
        except FileNotFoundError:
            return row
        return {**row, **{key: (run.judge_metrics or {}).get(key) for key in _AUX_FIELDS}}

    def cell(value: object) -> object:
        if isinstance(value, (dict, list)):
            return json.dumps(value, ensure_ascii=False)
        if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")):
            return "'" + value
        return value

    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as output:
        writer = csv.writer(output)
        writer.writerow(_CSV_FIELDS)
        for row in rows:
            updated = with_auxiliary(row)
            writer.writerow([cell(updated.get(key)) for key in _CSV_FIELDS])
