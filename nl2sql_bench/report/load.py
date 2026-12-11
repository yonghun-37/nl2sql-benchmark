import json
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NoReturn

from nl2sql_bench.config import mask_secrets, secret_pattern
from nl2sql_bench.scoring.metrics import UNGRADED_REASONS, order_difficulties

type Record = dict[str, Any]
type QuestionKey = tuple[str, str | None, str | None]


@dataclass(frozen=True)
class Run:
    meta: Record
    system_config: Record | None
    overall: Record
    by_difficulty: dict[str, Record]
    results: dict[str, Record]
    difficulty_order: tuple[str, ...] = ()

    @property
    def run_id(self) -> str:
        return self.meta["run_id"]

    @property
    def system(self) -> str | None:
        return self.meta["system"]


def _object(value: Any, location: str) -> Record:
    if isinstance(value, dict):
        return value
    raise ValueError(f"{location}: expected a JSON object")


def _reject_constant(value: str) -> NoReturn:
    raise ValueError(f"Invalid JSON constant {value}")


def _parse(data: bytes, location: str) -> Record:
    try:
        value = json.loads(data.decode("utf-8"), parse_constant=_reject_constant)
    except (ValueError, RecursionError):
        raise ValueError(f"{location}: invalid UTF-8 JSON") from None
    return _object(value, location)


def _metadata(*sources: Record, default_id: str) -> Record:
    fields = ("run_id", "system", "model", "prompt_hash", "started_at", "finished_at")
    meta = {
        key: next(
            (value for source in sources if isinstance(value := source.get(key), str) and value.strip()),
            None,
        )
        for key in fields
    }
    for key, kind in {
        "gold_source": str, "snapshot_id": str, "snapshot_items": int, "live_items": int, "missing_items": int,
    }.items():
        for source in sources:
            if key in source and (source[key] is None or type(source[key]) is kind):
                meta[key] = source[key]
                break
    meta["run_id"] = meta["run_id"] or default_id
    return meta


def _system_config(summary_meta: Record, run_meta: Record, name: str | None) -> Record | None:
    for metadata in (summary_meta, run_meta):
        snapshot = metadata.get("system_config")
        if isinstance(snapshot, dict):
            return mask_secrets(snapshot, redact=secret_pattern(snapshot))
    config = summary_meta.get("config")
    systems = config.get("systems") if isinstance(config, dict) else None
    if name is not None and isinstance(systems, list):
        for system in systems:
            if isinstance(system, dict) and system.get("name") == name:
                return mask_secrets(system, redact=secret_pattern(system))
    return None


def _difficulty_order(summary_meta: Record) -> tuple[str, ...]:
    order = summary_meta.get("difficulty_order")
    if isinstance(order, list):
        return tuple(name for name in order if isinstance(name, str))

    config = summary_meta.get("config")
    scoring = config.get("scoring") if isinstance(config, dict) else None
    weights = scoring.get("difficulty_weights") if isinstance(scoring, dict) else None
    return tuple(weights) if isinstance(weights, dict) else ()


def _load_run(directory: Path) -> Run:
    summary_path = directory / "summary.json"
    summary = _parse(summary_path.read_bytes(), str(summary_path))
    summary_meta = _object(summary.get("meta", {}), f"{summary_path}: meta")
    difficulty_order = _difficulty_order(summary_meta)
    metrics = _object(summary.get("metrics"), f"{summary_path}: metrics")
    overall = _object(metrics.get("overall"), f"{summary_path}: metrics.overall")
    difficulties = _object(metrics.get("by_difficulty", {}), f"{summary_path}: metrics.by_difficulty")
    by_difficulty = {
        name: _object(difficulties[name], f"{summary_path}: metrics.by_difficulty")
        for name in order_difficulties(difficulties, difficulty_order)
    }

    meta_path = directory / "run_meta.json"
    try:
        run_meta = _parse(meta_path.read_bytes(), str(meta_path))
    except FileNotFoundError:
        run_meta = {}

    results: dict[str, Record] = {}
    path = directory / "results.jsonl"
    with path.open("rb") as source:
        for line_number, line in enumerate(source, start=1):
            if not line.strip():
                continue
            location = f"{path} line {line_number}"
            row = _parse(line, location)
            item_id = row.get("id")
            if not isinstance(item_id, str) or not item_id.strip():
                raise ValueError(f"{location}: id must be a non-empty string")
            for key in ("question", "db_host"):
                if row.get(key) is not None and not isinstance(row[key], str):
                    raise ValueError(f"{location}: {key} must be a string or null")
            if item_id in results:
                raise ValueError(f"{location}: duplicate id")
            results[item_id] = row

    first_row = next(iter(results.values()), {})
    meta = _metadata(summary_meta, run_meta, first_row, default_id=directory.resolve().name)
    return Run(meta, _system_config(summary_meta, run_meta, meta["system"]), overall, by_difficulty, results,
               difficulty_order)


def load_runs(directories: Sequence[str | Path]) -> list[Run]:
    """Load scored runs in the order supplied by the caller."""
    if not directories:
        raise ValueError("Specify at least one evaluated run directory")
    return [_load_run(Path(directory)) for directory in directories]


def run_labels(runs: Sequence[Run], *, reserved: Sequence[str] = ()) -> list[str]:
    """Keep distinct runs identifiable, including repeated systems and run IDs."""
    used = set(reserved)
    labels: list[str] = []
    for run in runs:
        base = f"{run.system} [{run.run_id}]" if run.system and run.system != run.run_id else run.run_id
        label = base
        suffix = 2
        while label in used:
            label = f"{base} ({suffix})"
            suffix += 1
        used.add(label)
        labels.append(label)
    return labels


def is_scored(row: Record) -> bool:
    return type(row.get("ex")) is bool and row.get("mismatch_reason") not in UNGRADED_REASONS


def question_key(row: Record) -> QuestionKey:
    """Align questions across runs without merging reused IDs with different inputs."""
    return row["id"], row.get("question"), row.get("db_host")
