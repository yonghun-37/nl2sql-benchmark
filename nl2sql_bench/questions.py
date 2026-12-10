import random
import re
from collections import Counter, defaultdict
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from nl2sql_bench.config import ConfigError
from nl2sql_bench.settings import Record, string_list
from nl2sql_bench.types import GoldenItem

_BALANCED = "난이도별 균등 샘플"
_RUN_CHOICES = ("from_run", "same_as_run", "all_wrong")


@dataclass(frozen=True)
class QuestionPreset:
    name: str
    description: str
    source: str
    ids: list[str] | None = None
    rule: Record = field(default_factory=dict)


@dataclass(frozen=True)
class QuestionSelection:
    ids: list[str]
    counts_by_difficulty: dict[str, int]
    unknown_ids: list[str]
    sample: list[Record]
    preset: str | None = None
    rule: Record | None = None

    def snapshot(self) -> Record:
        return {"ids": self.ids, "preset": self.preset, "rule": self.rule}

    def preview(self) -> Record:
        return {**self.snapshot(), "counts_by_difficulty": self.counts_by_difficulty,
                "unknown_ids": self.unknown_ids, "sample": self.sample}


def _ids(value: object) -> list[str]:
    if isinstance(value, str):
        return list(dict.fromkeys(part for part in re.split(r"[,\s]+", value) if part))
    return string_list(value, "ids")


def _rule(value: Any) -> Record:
    if not isinstance(value, dict) or value.keys() - {"difficulty", "db_host", "sample"}:
        raise ConfigError("Invalid question selection rule")
    rule = {key: string_list(value[key], key) for key in ("difficulty", "db_host") if key in value}
    if "sample" not in value:
        return rule
    sample = value["sample"]
    if not isinstance(sample, dict) or sample.keys() - {"n", "per", "seed"}:
        raise ConfigError("Invalid question sample")
    n, per, seed = sample.get("n"), sample.get("per", "none"), sample.get("seed", 0)
    if type(n) is not int or n <= 0 or per not in ("difficulty", "none") or type(seed) is not int:
        raise ConfigError("sample requires a positive integer n, per difficulty or none, and an integer seed")
    return {**rule, "sample": {"n": n, "per": per, "seed": seed}}


def parse_preset(value: object, source: str) -> QuestionPreset:
    if not isinstance(value, dict) or value.keys() - {"name", "description", "ids", "rule"}:
        raise ConfigError("Invalid question preset")
    name, description = value.get("name"), value.get("description", "")
    if not isinstance(name, str) or not name.strip() or not isinstance(description, str):
        raise ConfigError("Question preset needs a name and a string description")
    if ("ids" in value) == ("rule" in value):
        raise ConfigError("Question preset requires either ids or rule")
    return QuestionPreset(name.strip(), description, source,
                          ids=_ids(value["ids"]) if "ids" in value else None,
                          rule=_rule(value.get("rule", {})))


def question_presets(yaml_presets: list[Record], saved_presets: list[Record]) -> dict[str, QuestionPreset]:
    sample = {"sample": {"n": 10, "per": "difficulty", "seed": 0}}
    presets = {
        "전체": QuestionPreset("전체", "골든셋의 모든 문항", "builtin"),
        "스모크 테스트": QuestionPreset("스모크 테스트", "난이도별 표본 10문항", "builtin", rule=sample),
        _BALANCED: QuestionPreset(_BALANCED, "문항 수와 시드를 지정하는 난이도별 표본", "builtin", rule=sample),
    }
    for source, entries in (("yaml", yaml_presets), ("settings", saved_presets)):
        for value in entries:
            preset = parse_preset(value, source)
            if preset.name in presets:
                raise ConfigError("Duplicate question preset name")
            presets[preset.name] = preset
    return presets


def _narrow(items: list[GoldenItem], filters: Mapping[str, list[str]]) -> list[GoldenItem]:
    difficulty, hosts = set(filters.get("difficulty", [])), set(filters.get("db_host", []))
    return [
        item for item in items
        if (not difficulty or item.difficulty in difficulty) and (not hosts or item.db_host in hosts)
    ]


def _sample(items: list[GoldenItem], n: int, per: str, seed: int) -> list[GoldenItem]:
    n = min(n, len(items))
    if n == len(items):
        return items
    if per == "none":
        selected = {item.id for item in random.Random(seed).sample(items, n)}
    else:
        groups: dict[str, list[GoldenItem]] = defaultdict(list)
        for item in items:
            groups[item.difficulty].append(item)
        minimum = int(n >= len(groups))
        total = len(items)
        quota = {name: len(group) * n for name, group in groups.items()}
        counts = {name: max(minimum, quota[name] // total) for name in groups}
        # Adjust the floors to the requested total by largest remaining quota.
        # All quota comparisons use integer numerators, with name as the tie-breaker.
        delta = n - sum(counts.values())
        while delta > 0:
            name = min((name for name in groups if counts[name] < len(groups[name])),
                       key=lambda name: (counts[name] * total - quota[name], name))
            counts[name] += 1
            delta -= 1
        while delta < 0:
            name = min((name for name in groups if counts[name] > minimum),
                       key=lambda name: (quota[name] - counts[name] * total, name))
            counts[name] -= 1
            delta += 1
        selected = set()
        for name, group in groups.items():
            random.Random(f"{seed}:{name}").shuffle(group)
            selected.update(item.id for item in group[:counts[name]])
    return [item for item in items if item.id in selected]


def resolve_questions(
    items: list[GoldenItem], presets: Mapping[str, QuestionPreset], body: Record, *,
    run_selection: Callable[[str, object], list[str]] | None = None, resolved: bool = False, limit: int | None = None,
) -> QuestionSelection:
    """Resolve one selector and apply the optional filters to its result."""
    if body.keys() - {"preset", "rule", "ids", *_RUN_CHOICES, "difficulty", "db_host", "n", "seed"}:
        raise ConfigError("Unexpected question selection fields")
    choices = [key for key in ("preset", "rule", "ids", *_RUN_CHOICES) if body.get(key) is not None]
    if len(choices) > 1 and not (resolved and "ids" in choices and not set(choices).intersection(_RUN_CHOICES)):
        raise ConfigError("Choose one question selection source")
    preset_name = body.get("preset")
    if preset_name is not None and (not isinstance(preset_name, str) or not preset_name.strip()):
        raise ConfigError("preset must be a non-empty name")
    rule = _rule(body["rule"]) if body.get("rule") is not None else None
    filters = {key: string_list(body[key], key) for key in ("difficulty", "db_host") if key in body}
    explicit_ids = _ids(body["ids"]) if body.get("ids") is not None else None

    if (explicit_ids is not None or preset_name != _BALANCED) and ({"n", "seed"} & body.keys()):
        raise ConfigError("n and seed are available for the stratified sampling preset")
    if preset_name is not None and explicit_ids is None:
        if preset_name not in presets:
            raise ConfigError("Question preset not found")
        preset = presets[preset_name]
        explicit_ids, rule = preset.ids, preset.rule if preset.ids is None else None
        if preset_name == _BALANCED:
            rule = _rule({"sample": {**preset.rule["sample"], **{key: body[key] for key in ("n", "seed") if key in body}}})
    if choices and choices[0] in _RUN_CHOICES:
        if run_selection is None:
            raise ConfigError("Run-based question selection is unavailable")
        explicit_ids = run_selection(choices[0], body[choices[0]])

    available = {item.id for item in items}
    unknown = [qid for qid in explicit_ids or [] if qid not in available]
    if explicit_ids is not None:
        wanted = set(explicit_ids)
        selected = [item for item in items if item.id in wanted]
    else:
        selected = _narrow(items, rule or {})
        if rule and "sample" in rule:
            selected = _sample(selected, **rule["sample"])
    selected = _narrow(selected, filters)[:limit]
    return QuestionSelection(
        [item.id for item in selected], dict(Counter(item.difficulty for item in selected)), unknown,
        [{"id": item.id, "question": item.question, "difficulty": item.difficulty, "db_host": item.db_host}
         for item in selected[:10]],
        preset_name, rule,
    )


def preset_list(items: list[GoldenItem], presets: Mapping[str, QuestionPreset]) -> list[Record]:
    return [
        {"name": preset.name, "description": preset.description, "source": preset.source,
         "count": len(resolve_questions(items, presets, {"preset": preset.name}).ids),
         "ids": preset.ids, "rule": preset.rule if preset.ids is None else None}
        for preset in presets.values()
    ]
