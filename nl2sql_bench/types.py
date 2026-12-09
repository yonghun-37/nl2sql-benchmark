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
