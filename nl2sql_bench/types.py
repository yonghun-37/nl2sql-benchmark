from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from nl2sql_bench.llm.base import Message, Usage


@dataclass
class GoldenItem:
    id: str
    question: str
    gold_sql: str
    db_host: str
    difficulty: str
    extra: dict[str, Any]


@dataclass(frozen=True, slots=True)
class Question:
    question: str
    db_host: str
    difficulty: str


@dataclass(frozen=True)
class Prediction:
    pred_sql: str | None
    status: Literal["ok", "no_sql", "error", "timeout"]
    error: str | None = None


@dataclass(frozen=True)
class SQLToolTrace:
    call_id: str
    status: Literal["ok", "error", "policy_block", "budget"]
    row_count: int | None = None
    elapsed_ms: float | None = None
    preview_truncated: bool = False


@dataclass
class GenerationTrace:
    messages: list[Message] = field(default_factory=list)
    usage: Usage = field(default_factory=Usage)
    llm_calls: int = 0
    tool_calls: int = 0
    raw_finish_reason: str | None = None
    tool_calls_by_name: dict[str, int] = field(default_factory=dict)
    stop_reason: Literal["submitted", "max_steps", "no_sql", "error"] | None = None
    run_sql: list[SQLToolTrace] = field(default_factory=list)


@dataclass
class ExecResult:
    ok: bool
    columns: Sequence[str] = ()
    rows: Sequence[Sequence[object]] = ()
    ms: float = 0.0
    error: str | None = None
    error_type: str | None = None
    column_types: Sequence[str] = ()
    server_ms: float | None = None
    error_code: int | None = None
    error_name: str | None = None
    error_category: str | None = None
    row_count: int | None = None
