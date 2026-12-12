import json
import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from nl2sql_bench.config import TraceConfig, mask_secrets
from nl2sql_bench.types import GoldenItem

LEAKAGE_FILE = "leakage.json"
_SQL_TOKENS = re.compile(
    r"(?P<literal>'(?:''|\\.|[^'\\])*')"
    r'|(?P<identifier>"(?:""|\\.|[^"\\])*"|`(?:``|\\.|[^`\\])*`)'
    r"|(?P<comment>--[^\r\n]*|/\*[\s\S]*?(?:\*/|\Z))"
)


@dataclass(frozen=True)
class LeakHit:
    trace_item_id: str
    gold_item_id: str
    tool_name: str
    snippet: str


@dataclass
class LeakageScan:
    checked_traces: int = 0
    hits: list[LeakHit] = field(default_factory=list)
    truncated_traces: int = 0

    def summary(self) -> dict[str, int]:
        return {"checked_traces": self.checked_traces, "hits": len(self.hits),
                "truncated_traces": self.truncated_traces}


def normalize_sql(sql: str) -> str:
    def unquote(match: re.Match[str]) -> str:
        text = match.group()
        if match.lastgroup == "comment":
            return " "
        if match.lastgroup == "identifier":
            quote = text[0]
            return text[1:-1].replace(quote * 2, quote).replace("\\" + quote, quote)
        return text

    return " ".join(_SQL_TOKENS.sub(unquote, sql).lower().split()).rstrip("; ")


def _text_values(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, list):
        for entry in value:
            yield from _text_values(entry)
    elif isinstance(value, dict):
        for entry in value.values():
            yield from _text_values(entry)


def _response_text(content: str) -> Iterator[str]:
    if content.lstrip().startswith(("{", "[")):
        try:
            yield from _text_values(json.loads(content))
        except (ValueError, RecursionError):
            pass
    yield content


def scan_traces(
    run_dir: Path, items: Iterable[GoldenItem], *, trace_limit: int | str = TraceConfig().max_chars,
    system_type: str | None = None, redact: re.Pattern[str] | None = None,
) -> LeakageScan:
    scan = LeakageScan()
    traces = run_dir / "traces"
    if system_type == "llm_only" or traces.is_symlink() or not traces.is_dir():
        return scan
    try:
        limit = int(trace_limit)
    except (TypeError, ValueError):
        limit = TraceConfig().max_chars
    needles = {}
    for item in items:
        normalized = normalize_sql(item.gold_sql)
        if len(normalized) >= 40:
            snippet = normalize_sql(mask_secrets(item.gold_sql, redact=redact))[:160]
            needles[item.id] = normalized, snippet

    saw_tool = False
    for path in sorted(traces.glob("*.json")):
        if path.is_symlink():
            continue
        try:
            trace = json.loads(path.read_bytes())
        except (OSError, ValueError, RecursionError):
            continue
        if not isinstance(trace, dict) or not isinstance(messages := trace.get("messages"), list):
            continue
        trace_id = trace.get("id")
        if not isinstance(trace_id, str):
            trace_id = path.stem
        names = {}
        scan.checked_traces += 1
        truncated = trace.get("truncated")
        for message in messages:
            if not isinstance(message, dict):
                continue
            if message.get("role") == "assistant" and isinstance(calls := message.get("tool_calls"), list):
                for call in calls:
                    if isinstance(call, dict) and isinstance(call.get("id"), str) and isinstance(call.get("name"), str):
                        names[call["id"]] = call["name"]
            if message.get("role") != "tool":
                continue
            saw_tool = True
            if not isinstance(content := message.get("content"), str):
                continue
            if truncated is None and len(content) >= limit:
                truncated = True
            call_id = message.get("tool_call_id")
            name = names.get(call_id) if isinstance(call_id, str) else None
            name = name or message.get("name")
            tool_name = name if isinstance(name, str) and name else "알 수 없음"
            normalized_texts = [normalize_sql(text) for text in _response_text(content)]
            for gold_id, (needle, snippet) in needles.items():
                if any(needle in text for text in normalized_texts):
                    scan.hits.append(LeakHit(
                        mask_secrets(trace_id, redact=redact), mask_secrets(gold_id, redact=redact),
                        mask_secrets(tool_name, redact=redact), snippet,
                    ))
        scan.truncated_traces += truncated is True
    return scan if saw_tool or system_type == "llm_mcp" else LeakageScan()


def scan_run(run_dir: str | Path, items: Iterable[GoldenItem]) -> list[LeakHit]:
    return scan_traces(Path(run_dir), items).hits


def read_hits(run_dir: Path) -> list[LeakHit]:
    path = run_dir / LEAKAGE_FILE
    if path.is_symlink():
        return []
    try:
        payload = json.loads(path.read_bytes())
    except FileNotFoundError:
        return []
    if not isinstance(payload, list):
        raise ValueError("Invalid leakage hit list")
    fields = ("trace_item_id", "gold_item_id", "tool_name", "snippet")
    hits = []
    for row in payload:
        if not isinstance(row, dict) or any(not isinstance(row.get(key), str) for key in fields):
            raise ValueError("Invalid leakage hit")
        hits.append(LeakHit(*(row[key] for key in fields)))
    return hits
