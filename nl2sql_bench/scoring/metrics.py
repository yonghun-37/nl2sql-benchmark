from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from math import sqrt
from statistics import fmean
from typing import Any


type _Result = Mapping[str, Any]
_Z_95 = 1.959963984540054
UNGRADED_REASONS = frozenset({"gold_error", "gold_missing"})


def _wilson_95(matches: int, count: int) -> list[float] | None:
    if not count:
        return None
    rate = matches / count
    adjustment = _Z_95**2 / count
    center = (rate + adjustment / 2) / (1 + adjustment)
    radius = _Z_95 * sqrt((rate * (1 - rate) + adjustment / 4) / count) / (1 + adjustment)
    return [0.0 if matches == 0 else center - radius, 1.0 if matches == count else center + radius]


def _percentile(ordered: Sequence[float], fraction: float) -> float | None:
    if not ordered:
        return None
    index = fraction * (len(ordered) - 1)
    lower = int(index)
    upper = min(lower + 1, len(ordered) - 1)
    return ordered[lower] + (ordered[upper] - ordered[lower]) * (index - lower)


def _group(results: Sequence[_Result], field: str) -> dict[str, list[_Result]]:
    groups: dict[str, list[_Result]] = defaultdict(list)
    for row in results:
        groups[row[field]].append(row)
    return dict(sorted(groups.items()))


def order_difficulties(difficulties: Iterable[str], configured_order: Iterable[str]) -> list[str]:
    """Order observed difficulties by configuration, then by name."""
    observed = set(difficulties)
    configured = dict.fromkeys(configured_order)
    return [name for name in configured if name in observed] + sorted(observed - configured.keys())


def _summarize(results: Sequence[_Result], weights: Mapping[str, float]) -> dict[str, Any]:
    count = len(results)
    mismatches = Counter(row["mismatch_reason"] for row in results if row["mismatch_reason"])
    gold_errors = mismatches["gold_error"]
    gold_missing = mismatches["gold_missing"]
    scored = count - gold_errors - gold_missing
    matches = sum(row["ex"] for row in results if row["mismatch_reason"] not in UNGRADED_REASONS)
    latencies = sorted(row["latency_ms"] for row in results if row.get("latency_ms") is not None)
    input_tokens = sum(row.get("input_tokens") or 0 for row in results)
    output_tokens = sum(row.get("output_tokens") or 0 for row in results)

    weighted_ex = weight_sum = 0.0
    for difficulty, rows in _group(results, "difficulty").items():
        eligible = [row for row in rows if row["mismatch_reason"] not in UNGRADED_REASONS]
        if eligible:
            weight = weights.get(difficulty, 1)
            weighted_ex += weight * (sum(row["ex"] for row in eligible) / len(eligible))
            weight_sum += weight

    def per_item(total: int) -> float | None:
        return total / count if count else None

    return {
        "items": count,
        "scored": scored,
        "gold_errors": gold_errors,
        "gold_missing": gold_missing,
        "ex": matches / scored if scored else None,
        "ex_ci_95": _wilson_95(matches, scored),
        "valid_sql_rate": per_item(sum(row["valid_sql"] for row in results)),
        "em_norm": per_item(sum(row["em_norm"] for row in results)),
        "latency_ms": {
            "p50": _percentile(latencies, 0.5),
            "p90": _percentile(latencies, 0.9),
            "mean": fmean(latencies) if latencies else None,
        },
        "input_tokens": {"sum": input_tokens, "mean": per_item(input_tokens)},
        "output_tokens": {"sum": output_tokens, "mean": per_item(output_tokens)},
        "total_tokens": {"sum": input_tokens + output_tokens, "mean": per_item(input_tokens + output_tokens)},
        "llm_calls_mean": per_item(sum(row.get("llm_calls") or 0 for row in results)),
        "tool_calls_mean": per_item(sum(row.get("tool_calls") or 0 for row in results)),
        "mismatch_reasons": dict(sorted(mismatches.items())),
        "benchmark_index": 100 * (weighted_ex / weight_sum) if weight_sum else None,
    }


def compute_metrics(results: Sequence[_Result], difficulty_weights: Mapping[str, float]) -> dict[str, Any]:
    """Summarize question results overall and within each difficulty and database host."""
    difficulties = _group(results, "difficulty")
    return {
        "overall": _summarize(results, difficulty_weights),
        "by_difficulty": {
            name: _summarize(difficulties[name], difficulty_weights)
            for name in order_difficulties(difficulties, difficulty_weights)
        },
        "by_db_host": {
            key: _summarize(rows, difficulty_weights) for key, rows in _group(results, "db_host").items()
        },
    }
