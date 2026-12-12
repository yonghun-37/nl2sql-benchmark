import json
import logging
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from nl2sql_bench.judge_settings import JudgeSettings, judge_config, judge_settings
from nl2sql_bench.llm.openai_compat import OpenAICompatClient
from nl2sql_bench.pipeline.locking import acquire_prediction_lock
from nl2sql_bench.report.load import load_runs
from nl2sql_bench.report.single import build_run_reports
from nl2sql_bench.scoring.judge import (
    DECISIONS, JUDGE_FILE, REVIEW_FILE, artifact_path, eligible, item_judgment, judge_items, read_records,
)
from nl2sql_bench.settings import Record, SettingsStore

SAME_MODEL_WARNING = "판정 모델이 풀이 모델과 같습니다."
_LOG = logging.getLogger(__name__)


class JudgeBusy(ValueError):
    """Another process is writing this run."""


class ReviewConflict(ValueError):
    """The requested verdict is no longer current."""


@contextmanager
def _locked_run(directory: Path) -> Iterator[None]:
    predictions = artifact_path(directory, "predictions.jsonl")
    try:
        source = predictions.open("rb")
    except FileNotFoundError:
        # Archived runs may contain evaluation artifacts only.
        source = artifact_path(directory, "results.jsonl").open("rb")
    with source:
        try:
            acquire_prediction_lock(source)
        except (BlockingIOError, PermissionError):
            raise JudgeBusy("이 실행에 진행 중인 작업이 있습니다.") from None
        yield


def pinned_judge(value: Record | None) -> JudgeSettings:
    return judge_settings((value or {}).get("judge", {}))


def _write_rows(directory: Path, name: str, rows: Sequence[Record]) -> None:
    path = artifact_path(directory, name)
    with TemporaryDirectory(dir=directory) as temporary:
        staged = Path(temporary) / name
        with staged.open("w", encoding="utf-8") as output:
            for row in rows:
                output.write(json.dumps(row, ensure_ascii=True, allow_nan=False) + "\n")
        staged.replace(path)


def _update_reports(directory: Path, sources: Sequence[object]) -> str | None:
    try:
        build_run_reports(directory, redaction_sources=sources)
    except Exception as exc:
        _LOG.warning("Could not refresh the run report after judge or review (%s)", type(exc).__name__)
        return "보조 지표를 보고서에 저장하지 못했습니다."
    return None


async def run_judge(
    directory: Path, store: SettingsStore, options: JudgeSettings, *, limit: int | None = None,
    on_progress: Callable[[Record], None] | None = None, on_warning: Callable[[str], None] | None = None,
    redaction_sources: Sequence[object] = (),
) -> Record:
    if limit is not None and (type(limit) is not int or limit < 0):
        raise ValueError("limit must be a non-negative integer")
    config = judge_config(store, options)
    sources = [asdict(config), *store.redaction_sources(), *redaction_sources]
    with _locked_run(directory):
        for name in ("summary.json", "run_meta.json", "results.jsonl", JUDGE_FILE):
            artifact_path(directory, name)
        run, = load_runs([directory], redaction_sources=sources)
        if run.meta.get("model") == options.model_id and on_warning is not None:
            on_warning(SAME_MODEL_WARNING)
        async with OpenAICompatClient(config, retry=False) as client:
            records = await judge_items(
                list(run.results.values()), client, options.model_id or "",
                preview_rows=options.preview_rows, limit=min(limit, options.max_items) if limit is not None
                else options.max_items, reference_date=run.meta.get("reference_date"),
                redact=run.report_redact, on_progress=on_progress,
            )
        _write_rows(directory, JUDGE_FILE, records)
        return {"judged_count": len(records), "report_warning": _update_reports(directory, sources)}


def review_item(
    directory: Path, qid: str, decision: str, verdict: str, *, redaction_sources: Sequence[object] = (),
) -> Record:
    if not isinstance(decision, str) or decision not in DECISIONS:
        raise ValueError("Invalid review decision")
    with _locked_run(directory):
        judges = read_records(directory, JUDGE_FILE) or {}
        reviews = read_records(directory, REVIEW_FILE) or {}
        judgment = item_judgment(judges.get(qid), reviews.get(qid))
        if (
            judgment is None or judgment.get("verdict") != verdict
            or not eligible(load_runs([directory])[0].results.get(qid, {}))
        ):
            raise ReviewConflict("판정 결과가 바뀌었습니다. 문항을 다시 열어 확인하세요.")
        review = {
            "id": qid, "decision": decision, "timestamp": datetime.now(UTC).isoformat(), "judge_verdict": verdict,
            "judge_reason": judgment.get("reason"),
        }
        reviews[qid] = review
        _write_rows(directory, REVIEW_FILE, list(reviews.values()))
        return {"review": review, "report_warning": _update_reports(directory, redaction_sources)}
