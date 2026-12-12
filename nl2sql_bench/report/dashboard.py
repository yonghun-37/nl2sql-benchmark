import json
from collections.abc import Sequence
from importlib.resources import files
from pathlib import Path
from tempfile import TemporaryDirectory

from nl2sql_bench.report.load import TRACK_MISMATCH_WARNING, QuestionKey, Record, Run, is_scored, question_key, run_labels
from nl2sql_bench.scoring.metrics import order_difficulties

_DATA_MARKER = "__NLB_REPORT_DATA__"
_TITLE = "NL2SQL 벤치마크 대시보드"
_RESULT_FIELDS = (
    "id", "question", "difficulty", "db_host", "gold_sql", "pred_sql", "mismatch_reason", "error",
    "llm_calls", "tool_calls", "tool_calls_by_name", "trace_path",
)
_METRIC_FIELDS = (
    "benchmark_index", "ex", "ex_ci_95", "valid_sql_rate", "latency_ms", "total_tokens", "mismatch_reasons",
)


def _question(row: Record) -> Record:
    fields = {key: row[key] for key in _RESULT_FIELDS if key in row}
    fields["ex"] = row["ex"] if is_scored(row) else None
    for key in ("gold_exec", "pred_exec"):
        execution = row.get(key)
        if isinstance(execution, dict) and execution.get("error"):
            fields[f"{key}_error"] = execution["error"]
    return fields


def _run_data(run: Run, label: str, question_indices: dict[QuestionKey, int]) -> Record:
    return {
        **run.meta,
        "system_config": run.system_config,
        "label": label,
        "overall": {key: run.overall.get(key) for key in _METRIC_FIELDS},
        "by_difficulty": {name: metrics.get("ex") for name, metrics in run.by_difficulty.items()},
        "results": [
            {**_question(row), "question_index": question_indices.setdefault(question_key(row), len(question_indices))}
            for row in run.results.values()
        ],
    }


def _template() -> str:
    return files("nl2sql_bench.report").joinpath("template.html").read_text(encoding="utf-8")


def single_run_page(body: str) -> str:
    head = _template().partition("<body>")[0].replace(_TITLE, "NL2SQL 평가 보고서")
    return f"{head}<body>\n{body}\n</body>\n</html>\n"


def build_dashboard(runs: Sequence[Run], out: str | Path) -> Path:
    """Publish a self-contained dashboard with inert, inline run data."""
    indices: dict[QuestionKey, int] = {}
    observed = {name for run in runs for name in run.by_difficulty}
    observed.update(
        name for run in runs for row in run.results.values()
        if isinstance(name := row.get("difficulty"), str) and name
    )
    payload = {
        "runs": [_run_data(run, label, indices) for run, label in zip(runs, run_labels(runs), strict=True)],
        "difficulties": order_difficulties(observed, (name for run in runs for name in run.difficulty_order)),
        "track_warning": TRACK_MISMATCH_WARNING if len({run.meta.get("track", "no_exec") for run in runs}) > 1 else None,
    }
    data = json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    # Prevent the HTML parser from leaving or changing state inside the JSON script.
    data = data.replace("</", "<\\/").replace("<!--", "\\u003c!--")
    template = _template()
    output = Path(out)
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output.parent) as temp_dir:
        staged = Path(temp_dir) / output.name
        staged.write_text(template.replace(_DATA_MARKER, data, 1), encoding="utf-8")
        staged.replace(output)
    return output
