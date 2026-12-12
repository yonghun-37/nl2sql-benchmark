from bisect import bisect_left
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from math import sqrt
from statistics import fmean
from typing import Any


type _Result = Mapping[str, Any]
_Z_95 = 1.959963984540054
UNGRADED_REASONS = frozenset({"gold_error", "gold_missing"})
STOP_REASONS = frozenset({"submitted", "max_steps", "no_sql", "error"})


def _wilson_95(matches: int, count: int) -> list[float] | None:
    return _wilson_interval(matches / count, count) if count else None


def _wilson_interval(rate: float, count: float) -> list[float]:
    adjustment = _Z_95**2 / count
    center = (rate + adjustment / 2) / (1 + adjustment)
    radius = _Z_95 * sqrt((rate * (1 - rate) + adjustment / 4) / count) / (1 + adjustment)
    return [0.0 if rate == 0 else center - radius, 1.0 if rate == 1 else center + radius]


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


def _distribution(values: Sequence[float]) -> dict[str, float | None]:
    ordered = sorted(values)
    return {
        "mean": fmean(ordered) if ordered else None,
        "p50": _percentile(ordered, 0.5),
        "p90": _percentile(ordered, 0.9),
    }


def _tool_metrics(results: Sequence[_Result], system_type: str | None, track: str) -> dict[str, Any]:
    metrics: dict[str, Any] = dict.fromkeys(
        ("tool_calls", "tool_calls_mean", "tool_calls_by_name", "max_steps_hit_rate", "ex_by_tool_calls"),
    )
    if system_type == "llm_only" and track != "exec":
        return metrics
    if track == "exec":
        metrics.update(run_sql_calls_mean=0.0 if results else None,
                       run_sql_policy_blocks=sum(row.get("run_sql_policy_blocks") or 0 for row in results))
    stops = [
        reason for row in results if isinstance(reason := row.get("stop_reason"), str) and reason in STOP_REASONS
    ]
    if stops:
        metrics["max_steps_hit_rate"] = stops.count("max_steps") / len(stops)
    observed = [row for row in results if type(row.get("tool_calls")) is int]
    if not observed:
        return metrics

    calls = _distribution([row["tool_calls"] for row in observed])
    totals: Counter[str] = Counter()
    users: Counter[str] = Counter()
    bucket_names = ("0", "1–2", "3–5", "6+")
    counts: Counter[str] = Counter()
    matches: Counter[str] = Counter()
    for row in observed:
        if isinstance(by_name := row.get("tool_calls_by_name"), Mapping):
            for name, count in by_name.items():
                if type(count) is int and count > 0:
                    totals[name] += count
                    users[name] += 1
        if type(row.get("ex")) is bool and row.get("mismatch_reason") not in UNGRADED_REASONS:
            count = row["tool_calls"]
            bucket = bucket_names[bisect_left((0, 2, 5), count)]
            counts[bucket] += 1
            matches[bucket] += row["ex"]
    if track == "exec":
        metrics["run_sql_calls_mean"] = totals["run_sql"] / len(results)
    return {
        **metrics,
        "tool_calls": calls, "tool_calls_mean": calls["mean"],
        "tool_calls_by_name": {
            name: {"total": totals[name], "item_share": users[name] / len(observed)} for name in sorted(totals)
        },
        "ex_by_tool_calls": {
            name: {"scored": counts[name], "ex": matches[name] / counts[name] if counts[name] else None}
            for name in bucket_names
        },
    }


def compute_efficiency(results: Sequence[_Result], system_type: str | None, *, track: str = "no_exec") -> dict[str, Any]:
    llm_calls = _distribution([row["llm_calls"] for row in results if type(row.get("llm_calls")) is int])
    return {"llm_calls": llm_calls, "llm_calls_mean": llm_calls["mean"], **_tool_metrics(results, system_type, track)}


def _summarize(
    results: Sequence[_Result], weights: Mapping[str, float], system_type: str | None, ves_enabled: bool, track: str,
) -> dict[str, Any]:
    count = len(results)
    mismatches = Counter(row["mismatch_reason"] for row in results if row["mismatch_reason"])
    gold_errors = mismatches["gold_error"]
    gold_missing = mismatches["gold_missing"]
    scored = count - gold_errors - gold_missing
    matches = sum(row["ex"] for row in results if row["mismatch_reason"] not in UNGRADED_REASONS)
    latencies = [row["latency_ms"] for row in results if row.get("latency_ms") is not None]
    input_tokens = sum(row.get("input_tokens") or 0 for row in results)
    output_tokens = sum(row.get("output_tokens") or 0 for row in results)

    weighted_ex = weight_sum = 0.0
    strata: list[tuple[float, int]] = []
    for difficulty, rows in _group(results, "difficulty").items():
        eligible = [row for row in rows if row["mismatch_reason"] not in UNGRADED_REASONS]
        if eligible:
            weight = weights.get(difficulty, 1)
            weighted_ex += weight * (sum(row["ex"] for row in eligible) / len(eligible))
            weight_sum += weight
            strata.append((weight, len(eligible)))

    index_rate = weighted_ex / weight_sum if weight_sum else None
    # Kish effective sample size for the per-question weights implied by the index.
    effective_count = 1 / sum((weight / weight_sum) ** 2 / size for weight, size in strata) if weight_sum else 0
    index_ci = _wilson_interval(index_rate, effective_count) if index_rate is not None else None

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
        "latency_ms": _distribution(latencies),
        "input_tokens": {"sum": input_tokens, "mean": per_item(input_tokens)},
        "output_tokens": {"sum": output_tokens, "mean": per_item(output_tokens)},
        "total_tokens": {"sum": input_tokens + output_tokens, "mean": per_item(input_tokens + output_tokens)},
        **compute_efficiency(results, system_type, track=track),
        "mismatch_reasons": dict(sorted(mismatches.items())),
        "benchmark_index": 100 * index_rate if index_rate is not None else None,
        "benchmark_index_ci_95": [100 * bound for bound in index_ci] if index_ci else None,
        **({
            "r_ves": 100 * sum(row["ves"]["reward"] for row in results
                               if row["mismatch_reason"] not in UNGRADED_REASONS) / scored if scored else None,
        } if ves_enabled else {}),
    }


def compute_metrics(
    results: Sequence[_Result], difficulty_weights: Mapping[str, float], *,
    system_type: str | None = None, ves_enabled: bool = False, track: str = "no_exec",
) -> dict[str, Any]:
    """Summarize question results overall and within each difficulty and database host."""
    difficulties = _group(results, "difficulty")
    return {
        "overall": _summarize(results, difficulty_weights, system_type, ves_enabled, track),
        "by_difficulty": {
            name: _summarize(difficulties[name], difficulty_weights, system_type, ves_enabled, track)
            for name in order_difficulties(difficulties, difficulty_weights)
        },
        "by_db_host": {
            key: _summarize(rows, difficulty_weights, system_type, ves_enabled, track)
            for key, rows in _group(results, "db_host").items()
        },
    }
