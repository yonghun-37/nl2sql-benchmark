from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any


@dataclass
class GoldenItem:
    id: str
    question: str
    gold_sql: str
    db_host: str
    difficulty: str
    extra: dict[str, Any]


@dataclass
class ExecResult:
    ok: bool
    columns: Sequence[str] = ()
    rows: Sequence[Sequence[object]] = ()
    ms: float = 0.0
    error: str | None = None
    error_type: str | None = None
