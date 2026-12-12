import re
from collections.abc import Sequence
from html import escape
from pathlib import Path
from tempfile import TemporaryDirectory

from nl2sql_bench.leakage import read_hits
from nl2sql_bench.report.dashboard import single_run_page
from nl2sql_bench.report.load import Record, Run, load_runs, prompt_label

_MISSING = "–"


def _text(value: object) -> str:
    return _MISSING if value is None else str(value)


def _display(run: Run, value: object) -> str:
    text = _text(value)
    return run.report_redact.sub("***", text) if run.report_redact is not None else text


def _number(value: float | None) -> str:
    return _MISSING if value is None else f"{value:,.1f}"


def _percent(value: float | None) -> str:
    return _MISSING if value is None else f"{value:.1%}"


def _with_ci(value: float | None, ci: list[float] | None, *, percent: bool = False) -> str:
    format_value = _percent if percent else _number
    text = format_value(value)
    return f"{text} ({format_value(ci[0])}–{format_value(ci[1])})" if ci else text


def _distribution(values: Record | None, *, legacy_mean: float | None = None) -> str:
    if not values:
        return _number(legacy_mean)
    numbers = [values.get(key) for key in ("mean", "p50", "p90")]
    return " / ".join(map(_number, numbers)) if any(value is not None for value in numbers) else _MISSING


def _scores(metrics: Record) -> list[str]:
    return [
        _with_ci(metrics.get("benchmark_index"), metrics.get("benchmark_index_ci_95")),
        _with_ci(metrics.get("ex"), metrics.get("ex_ci_95"), percent=True),
        _number(metrics.get("r_ves")), _percent(metrics.get("valid_sql_rate")),
    ]


def _metadata(run: Run) -> dict[str, str]:
    meta = {**run.meta, **run.report_meta}
    mcp = meta["mcp"]
    servers = mcp.get("servers", {})
    allowed = mcp.get("allowed_tools")
    if allowed is not None:
        tools = ", ".join(allowed) or "없음"
    else:
        selections = [f"{name} ({', '.join(data['tools']) or '없음'})"
                      for name, data in servers.items() if data["tools"] is not None]
        tools = ", ".join(selections) or _MISSING
    meta_values = {
        "시스템": _text(meta.get("system")), "모델": _text(meta.get("model")),
        "프롬프트 해시": _text(meta.get("prompt_hash")),
        "MCP 서버 / 전송": ", ".join(f"{name} ({data['transport']})" for name, data in servers.items()) or _MISSING,
        "허가 도구": tools,
        "골든셋 경로": _text(meta.get("dataset_path")), "골든셋 해시": _text(meta.get("dataset_hash")),
        "정답 소스": _text(meta.get("gold_source")), "정답 스냅샷": _text(meta.get("snapshot_id")),
        "평가 완료": _text(meta.get("finished_at") or meta.get("started_at")), "Git 커밋": _text(meta.get("git_commit")),
    }
    return {key: _display(run, value) for key, value in meta_values.items()}


def _tables(run: Run) -> list[tuple[str, list[str], list[list[str]]]]:
    overall = run.overall
    score_labels = ["Benchmark Index", "실행 정확도 (EX)", "R-VES", "유효 SQL"]
    headline = list(zip(score_labels, _scores(overall), strict=True))
    tokens = overall.get("total_tokens") or {}
    headline += [
        ("문항 / 채점", f"{_text(overall.get('items'))} / {_text(overall.get('scored'))}"),
        ("지연 (ms, 평균 / p50 / p90)", _distribution(overall.get("latency_ms"))),
        ("토큰 (합계 / 평균)", f"{_text(tokens.get('sum'))} / {_number(tokens.get('mean'))}"),
        ("LLM 단계 (평균 / p50 / p90)", _distribution(overall.get("llm_calls"), legacy_mean=overall.get("llm_calls_mean"))),
        ("도구 호출 (평균 / p50 / p90)", _distribution(overall.get("tool_calls"), legacy_mean=overall.get("tool_calls_mean"))),
        ("최대 단계 도달률", _percent(overall.get("max_steps_hit_rate"))),
    ]
    if judge := run.judge_metrics:
        headline.extend([
            ("EX (LLM 판정 반영, 보조)", _percent(judge["ex_judge"])),
            ("EX (검토 반영, 보조)", _percent(judge["ex_review"])),
            ("판정 비용 (호출 / 토큰)", f"{judge['judge_calls']:,} / {judge['judge_tokens']:,}"),
        ])
        if judge["reviewed_count"]:
            agreement = f"{judge['judge_agreement_count']}/{judge['reviewed_count']} ({_percent(judge['judge_agreement'])})"
            headline.append(("판정·검토 일치 (보조)", agreement))
    if overall.get("gold_errors"):
        headline.insert(len(score_labels) + 1, ("채점 불가(정답 실행 실패)", str(overall["gold_errors"])))
    if run.meta["track"] == "exec":
        headline.extend([
            ("run_sql 호출 (문항당 평균)", _number(overall.get("run_sql_calls_mean"))),
            ("run_sql 정책 차단", _text(overall.get("run_sql_policy_blocks"))),
        ])
    buckets = overall.get("ex_by_tool_calls") or {}
    reasons = overall.get("mismatch_reasons") or {}
    by_tool = overall.get("tool_calls_by_name") or {}
    return [
        ("평가 지표 (괄호는 95% 신뢰구간)", ["지표", "값"], [list(row) for row in headline]),
        ("난이도별 점수", ["난이도", "채점 문항", *score_labels],
         [[_display(run, name), _text(group.get("scored")), *_scores(group)]
          for name, group in run.by_difficulty.items()]),
        ("DB 호스트별 점수", ["DB 호스트", "채점 문항", *score_labels],
         [[_display(run, name), _text(group.get("scored")), *_scores(group)]
          for name, group in run.by_db_host.items()]),
        ("오류 유형", ["사유", "문항"], [[_display(run, reason), str(count)] for reason, count in reasons.items()]),
        ("도구별 사용량", ["도구", "총 호출", "사용 문항 비율"],
         [[_display(run, tool), str(values["total"]), _percent(values["item_share"])] for tool, values in by_tool.items()]),
        ("도구 호출 구간별 EX", ["호출 횟수", "채점 문항", "EX"],
         [[name, str(values["scored"]), _percent(values["ex"])] for name, values in buckets.items()]),
    ]


def _html_table(title: str, headers: list[str], rows: list[list[str]]) -> str:
    head = "".join(f'<th scope="col">{escape(label)}</th>' for label in headers)
    body = "".join(
        f'<tr><th scope="row">{escape(row[0])}</th>'
        + "".join(f"<td>{escape(cell)}</td>" for cell in row[1:]) + "</tr>" for row in rows
    )
    if not body:
        body = f'<tr><td colspan="{len(headers)}">{_MISSING}</td></tr>'
    return (
        f'<section class="panel"><h2 class="panel-title">{escape(title)}</h2>'
        f'<div class="table-scroll" role="region" aria-label="{escape(title)}" tabindex="0">'
        f"<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></div></section>"
    )


def _wrong_items(run: Run) -> str:
    items = []
    for row in run.results.values():
        if row.get("ex") is True and not row.get("mismatch_reason"):
            continue
        id_, question, gold, pred, reason = (
            escape(_display(run, row.get(key))) for key in ("id", "question", "gold_sql", "pred_sql", "mismatch_reason")
        )
        items.append(
            f'<details><summary>{id_} · {reason}</summary><p class="detail-question">{question}</p>'
            f'<div class="sql-pair"><div><h3>정답 SQL</h3><pre class="sql">{gold}</pre></div>'
            f'<div><h3>예측 SQL</h3><pre class="sql">{pred}</pre></div></div></details>'
        )
    return (
        '<section class="panel single-errors"><h2>오답 및 오류 문항</h2>'
        + ("".join(items) or "<p>오답 또는 오류 문항이 없습니다.</p>") + "</section>"
    )


def _markdown(value: str) -> str:
    return re.sub(r"([\\`*_|\[\]~])", r"\\\1", escape(" ".join(value.splitlines()), quote=False))


def _markdown_table(title: str, headers: list[str], rows: list[list[str]]) -> str:
    lines = [headers, ["---"] * len(headers), *(rows or [[_MISSING] * len(headers)])]
    return f"## {title}\n\n" + "\n".join("| " + " | ".join(map(_markdown, row)) + " |" for row in lines)


def build_run_reports(
    run_dir: str | Path, *, redaction_sources: Sequence[object] = (),
) -> tuple[Path, Path]:
    directory = Path(run_dir)
    run, = load_runs([directory], redaction_sources=redaction_sources)
    run_id = _display(run, run.run_id)
    metadata = _metadata(run)
    exec_track = run.meta["track"] == "exec"
    if exec_track:
        metadata["평가 트랙"] = "실행 허용"
    if notice := run.meta.get("solver_limits_notice"):
        metadata["풀이용 실행 제한"] = _display(run, notice)
    label = prompt_label(run.meta)
    if label:
        metadata["프롬프트"] = label
    if run.meta.get("prompt_leakage_suspected"):
        metadata["프롬프트 검사"] = "유출 의심"
    if run.meta.get("reference_date"):
        metadata["데이터 기준일"] = run.meta["reference_date"]
    leakage = run.report_meta.get("leakage") or {}
    if leakage.get("checked_traces"):
        leakage_line = f"검사한 트레이스 {leakage['checked_traces']}개"
        if leakage.get("hits"):
            count = len({hit.trace_item_id for hit in read_hits(directory)})
            source = "도구 응답" if exec_track else "MCP 응답"
            leakage_line = (
                f"{source}에서 골든셋 정답 SQL이 발견됐습니다 (문항 {count}개). 점수가 부풀려졌을 수 있습니다."
                if count else f"{source}에서 골든셋 정답 SQL이 발견됐습니다 (일치 {leakage['hits']}건)."
            )
        if leakage.get("truncated_traces"):
            leakage_line += f" · 잘린 트레이스 {leakage['truncated_traces']}개"
        metadata["도구 응답 유출 검사" if exec_track else "MCP 유출 검사"] = leakage_line
    prompt_path = directory / "prompt.md"
    disclosure = ""
    if label and prompt_path.is_file() and not prompt_path.is_symlink():
        text = prompt_path.read_bytes().decode("utf-8")
        disclosure = f'<details><summary>프롬프트 보기</summary><pre>{escape(_display(run, text))}</pre></details>'
    tables = _tables(run)
    labels = "".join(f"<div><dt>{escape(key)}</dt><dd>{escape(value)}</dd></div>" for key, value in metadata.items())
    badge = ' <span class="track-badge">실행 허용</span>' if exec_track else ""
    html = single_run_page(
        f'<header><div class="wrap"><h1>{escape(run_id)}{badge}</h1><dl class="single-meta">{labels}</dl></div></header>'
        '<main class="wrap">' + disclosure + "".join(_html_table(*table) for table in tables) + _wrong_items(run) + "</main>"
    )
    markdown = "\n\n".join([
        f"# NL2SQL 평가 보고서 · {_markdown(run_id)}",
        "\n".join(f"- **{name}** · {_markdown(value)}" for name, value in metadata.items()),
        *(_markdown_table(*table) for table in tables),
    ]) + "\n"
    targets = directory / "report.html", directory / "report.md"
    with TemporaryDirectory(dir=directory) as staging:
        for target, content in zip(targets, (html, markdown), strict=True):
            (Path(staging) / target.name).write_text(content, encoding="utf-8")
        for target in targets:
            (Path(staging) / target.name).replace(target)
    return targets
