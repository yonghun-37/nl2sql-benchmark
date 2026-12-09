import hashlib
import json
from pathlib import Path

import pytest

from nl2sql_bench.dataset import dataset_hash, filter_items, load_dataset
from nl2sql_bench.types import GoldenItem


def test_field_mapping_auto_ids_and_extra_fields(tmp_path: Path) -> None:
    path = tmp_path / "golden.jsonl"
    source = {"prompt": "How many?", "query": "SELECT 1", "ip": "192.0.2.1", "level": "중"}
    rows = [
        dict(source, metadata={"tags": ["sample"]}),
        dict(source, key="other", id="unmapped"),
    ]
    path.write_text("\n".join(map(json.dumps, rows)), encoding="utf-8")

    items, errors = load_dataset(
        path,
        {
            "id": "key",
            "question": "prompt",
            "gold_sql": "query",
            "db_host": "ip",
            "difficulty": "level",
        },
    )

    assert errors == []
    assert items == [
        GoldenItem(
            "q0001", "How many?", "SELECT 1", "192.0.2.1", "중", {"metadata": {"tags": ["sample"]}}
        ),
        GoldenItem("other", "How many?", "SELECT 1", "192.0.2.1", "중", {"id": "unmapped"}),
    ]


def test_collects_malformed_lines_and_duplicate_ids(tmp_path: Path) -> None:
    path = tmp_path / "golden.jsonl"
    row = {
        "question": "How many?",
        "gold_sql": "SELECT 1",
        "db_host": "192.0.2.1",
        "difficulty": "easy",
    }
    good = json.dumps(row).encode()
    path.write_bytes(
        b"\n".join(
            [
                b"{broken",
                b"[]",
                b"\xff",
                good,
                json.dumps(dict(row, id="q0004")).encode(),
                b'{"id": null}',
                b"",
                b'{"extra": NaN}',
                good,
            ]
        )
    )

    items, errors = load_dataset(path)

    assert [item.id for item in items] == ["q0004", "q0009"]
    assert errors == [
        "line 1: invalid JSON",
        "line 2: expected a JSON object",
        "line 3: invalid UTF-8",
        "line 5: duplicate id (first seen on line 4)",
        "line 6: id must be a non-empty string, question must be a non-empty string, "
        "gold_sql must be a non-empty string, db_host must be a non-empty string, "
        "difficulty must be a non-empty string",
        "line 7: invalid JSON",
        "line 8: invalid JSON",
    ]


def test_filter_matches_before_limiting_and_preserves_order() -> None:
    items = [
        GoldenItem(f"q{i}", "How many?", "SELECT 1", "192.0.2.1", difficulty, {})
        for i, difficulty in enumerate(("easy", "hard", "hard", "hard"), start=1)
    ]

    assert filter_items(items, ids={"q1", "q3", "q4"}, difficulty="hard", limit=1) == [items[2]]
    assert filter_items(items, limit=0) == []
    assert filter_items(items, ids=[]) == []
    with pytest.raises(ValueError, match="limit must be non-negative"):
        filter_items(items, limit=-1)


def test_dataset_hash_uses_original_bytes(tmp_path: Path) -> None:
    path = tmp_path / "golden.jsonl"
    content = b'{"question": "sample"}\r\n'
    path.write_bytes(content)

    assert dataset_hash(path) == hashlib.sha256(content).hexdigest()
