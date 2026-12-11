import csv
import hashlib
import json
from pathlib import Path

from nl2sql_bench.pipeline.locking import acquire_file_lock
from nl2sql_bench.report.load import Record, mcp_metadata, prompt_label


LEDGER_NAME = "ledger.jsonl"
_CSV_FIELDS = (
    "run_id", "run_dir", "finished_at", "system", "model", "prompt_hash", "prompt_name", "prompt_leakage_suspected", "mcp_digest", "dataset_hash",
    "items", "snapshot_id", "benchmark_index", "ci", "ex", "ex_ci_95", "r_ves", "valid_sql_rate",
    "latency_p50_ms", "tokens", "tool_calls_mean", "reeval",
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
                                           "valid_sql_rate", "tool_calls_mean")},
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
        end = output.seek(0, 2)
        pos = end
        # A process may have stopped while writing its last line.
        while pos:
            start = max(0, pos - 4096)
            output.seek(start)
            newline = output.read(pos - start).rfind(b"\n")
            if newline >= 0:
                pos = start + newline + 1
                break
            pos = start
        if pos != end:
            output.truncate(pos)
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
                latest[row["run_id"]] = row
    except FileNotFoundError:
        return []
    return sorted(reversed(latest.values()), key=lambda row: row.get("finished_at") or "", reverse=True)


def write_ledger_csv(rows: list[Record], path: Path) -> None:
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
        writer.writerows([cell(row.get(key)) for key in _CSV_FIELDS] for row in rows)
