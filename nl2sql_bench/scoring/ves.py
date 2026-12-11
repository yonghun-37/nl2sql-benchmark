from collections.abc import Callable
from math import isfinite
from statistics import median
from typing import Any

from nl2sql_bench.types import ExecResult


def ves_reward(ratio: float) -> float:
    for minimum, reward in ((2, 1.25), (1, 1.0), (0.5, 0.75), (0.25, 0.5)):
        if ratio >= minimum:
            return reward
    return 0.25


def measure_ves(
    execute: Callable[[str, str], ExecResult], host: str, gold_sql: str, pred_sql: str | None, repeats: int,
    should_cancel: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    ves = {"gold_ms": None, "pred_ms": None, "ratio": None, "reward": 0.0, "clock": None}
    if pred_sql is None:
        return ves

    samples: dict[str, list[ExecResult]] = {"gold": [], "pred": []}
    for _ in range(repeats):
        if should_cancel is not None and should_cancel():
            return ves
        for role, sql in (("gold", gold_sql), ("pred", pred_sql)):
            try:
                result = execute(host, sql)
            except Exception as exc:
                reason = "timeout" if isinstance(exc, TimeoutError) else "execution_error"
                return {**ves, "reason": f"{role}: {reason}"}
            if not result.ok:
                return {**ves, "reason": f"{role}: {result.error_type or 'execution_error'}"}
            samples[role].append(result)

    use_server = all(sample.server_ms is not None for group in samples.values() for sample in group)

    def sample_median(group: list[ExecResult]) -> float:
        return median(
            sample.server_ms if use_server and sample.server_ms is not None else sample.ms for sample in group
        )

    gold_ms, pred_ms = sample_median(samples["gold"]), sample_median(samples["pred"])
    ratio = gold_ms / pred_ms if pred_ms > 0 else 2.0
    ratio = ratio if isfinite(ratio) else 2.0
    return {
        "gold_ms": gold_ms, "pred_ms": pred_ms, "ratio": ratio, "reward": ves_reward(ratio),
        "clock": "server" if use_server else "client",
    }
