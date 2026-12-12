from collections import Counter
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TypedDict

from nl2sql_bench.config import ConfigError, DatasetConfig, require_resolved, resolve_env
from nl2sql_bench.dataset import ITEM_FIELDS, DatasetRead, DatasetUnavailable


class DatasetOverrides(TypedDict):
    path: str
    field_map: dict[str, str]


class DatasetSummary(TypedDict):
    path: str
    item_count: int
    missing_id_count: int
    by_difficulty: dict[str, int]
    db_host_count: int
    hash: str
    mtime: str
    error_count: int
    errors: list[str]


def dataset_overrides(value: object) -> DatasetOverrides:
    if not isinstance(value, dict) or value.keys() - {"path", "field_map"}:
        raise ConfigError("골든셋 설정에는 path와 field_map만 사용할 수 있습니다.")
    path = value.get("path", "")
    mapping = value.get("field_map", {})
    if not isinstance(path, str):
        raise ConfigError("골든셋 경로는 문자열이어야 합니다.")
    if not isinstance(mapping, dict) or any(
        key not in ITEM_FIELDS or not isinstance(name, str) for key, name in mapping.items()
    ):
        raise ConfigError("골든셋의 필드 매핑을 확인하세요.")
    return {"path": path if path.strip() else "", "field_map": {
        key: name for key, name in mapping.items() if name.strip()
    }}


def public_dataset(yaml: DatasetConfig, overrides: DatasetOverrides) -> dict[str, object]:
    fields = overrides["field_map"]
    return {
        "values": {
            "path": overrides["path"] or yaml.path,
            "field_map": {key: fields.get(key, yaml.field_map.get(key, key)) for key in ITEM_FIELDS},
        },
        "sources": {
            "path": "설정" if overrides["path"] else "YAML" if yaml.path else None,
            "field_map": {
                key: "설정" if key in fields else "YAML" if key in yaml.field_map else None for key in ITEM_FIELDS
            },
        },
    }


def effective_dataset(yaml: DatasetConfig, overrides: DatasetOverrides) -> DatasetConfig:
    values = resolve_env({
        "path": overrides["path"] or yaml.path,
        "field_map": {**yaml.field_map, **overrides["field_map"]},
    })
    path = values["path"]
    try:
        require_resolved(path)
    except ConfigError as exc:
        raise DatasetUnavailable(f"{exc}. 골든셋 경로 설정을 확인하세요.") from None
    if not path.strip():
        raise DatasetUnavailable("골든셋 경로가 설정되지 않았습니다. 설정 → 골든셋 또는 YAML dataset.path에 입력하세요.")
    try:
        resolved = str(Path(path).expanduser().resolve())
    except (OSError, RuntimeError, ValueError):
        raise DatasetUnavailable(f"골든셋 파일을 찾을 수 없습니다: {path}") from None
    return replace(yaml, path=resolved, field_map=values["field_map"])


def dataset_summary(path: str, dataset: DatasetRead) -> DatasetSummary:
    return {
        "path": path,
        "item_count": len(dataset.items),
        "missing_id_count": dataset.missing_id_count,
        "by_difficulty": dict(sorted(Counter(item.difficulty for item in dataset.items).items())),
        "db_host_count": len({item.db_host for item in dataset.items}),
        "hash": dataset.digest,
        "mtime": datetime.fromtimestamp(dataset.mtime_ns / 1_000_000_000, UTC).isoformat(),
        "error_count": len(dataset.errors),
        "errors": dataset.errors[:3],
    }
