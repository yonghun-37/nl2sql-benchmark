from collections import Counter, defaultdict
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from math import ceil, comb, floor
from random import Random

from nl2sql_bench.report.load import Record, is_scored, question_key


@dataclass
class PairedResult:
    n: int
    both: int
    a_only: int
    b_only: int
    neither: int
    ex_a: float | None
    ex_b: float | None
    delta: float | None
    mcnemar_p: float | None
    ci_low: float | None
    ci_high: float | None
    a_only_ids: list[str]
    b_only_ids: list[str]
    excluded: int
    by_difficulty: dict[str, Record]


def _percentile(values: list[int], fraction: float) -> float:
    position = fraction * (len(values) - 1)
    low, high = floor(position), ceil(position)
    return values[low] + (values[high] - values[low]) * (position - low)


def _bootstrap(n: int, a_only: int, b_only: int, seed: int) -> tuple[float, float]:
    if a_only + b_only == 0:
        return 0.0, 0.0
    rng = Random(seed)
    differences = []
    # Drawing category counts gives the same resample distribution as drawing n items.
    # Given the number of A-only draws, draw B-only from the remaining draws.
    p_a = a_only / n
    p_b = b_only / (n - a_only) if a_only < n else 0.0
    for _ in range(10_000):
        a = rng.binomialvariate(n, p_a)
        b = rng.binomialvariate(n - a, p_b)
        differences.append(a - b)
    differences.sort()
    return _percentile(differences, 0.025) / n, _percentile(differences, 0.975) / n


def _summarize(pairs: list[tuple[Record, Record]], seed: int) -> PairedResult:
    outcomes: Counter[tuple[bool, bool]] = Counter()
    a_only_ids, b_only_ids = [], []
    for a, b in pairs:
        if is_scored(a) and is_scored(b):
            outcome = a["ex"], b["ex"]
            outcomes[outcome] += 1
            if outcome == (True, False):
                a_only_ids.append(a["id"])
            elif outcome == (False, True):
                b_only_ids.append(b["id"])
    n = outcomes.total()
    both = outcomes[True, True]
    a_only, b_only = len(a_only_ids), len(b_only_ids)
    discordant = a_only + b_only
    p = min(1.0, sum(comb(discordant, k) for k in range(min(a_only, b_only) + 1))
            / (1 << (discordant - 1))) if discordant else None
    low, high = _bootstrap(n, a_only, b_only, seed) if n else (None, None)
    return PairedResult(
        n=n, both=both, a_only=a_only, b_only=b_only, neither=outcomes[False, False],
        ex_a=(both + a_only) / n if n else None, ex_b=(both + b_only) / n if n else None,
        delta=(a_only - b_only) / n if n else None, mcnemar_p=p, ci_low=low, ci_high=high,
        a_only_ids=sorted(a_only_ids), b_only_ids=sorted(b_only_ids), excluded=len(pairs) - n, by_difficulty={},
    )


def paired_compare(a: Mapping[str, Record], b: Mapping[str, Record], *, seed: int = 0) -> PairedResult:
    """Compare aligned results, using run A's recorded difficulty for breakdowns."""
    right = {question_key(row): row for row in b.values()}
    pairs = [(row, right[key]) for row in a.values() if (key := question_key(row)) in right]
    groups: dict[str, list[tuple[Record, Record]]] = defaultdict(list)
    for pair in pairs:
        difficulty = pair[0].get("difficulty")
        groups[difficulty if isinstance(difficulty, str) and difficulty else "기타"].append(pair)
    result = _summarize(pairs, seed)
    for difficulty, group in sorted(groups.items()):
        stats = asdict(_summarize(group, seed))
        for key in ("a_only_ids", "b_only_ids", "by_difficulty"):
            del stats[key]
        result.by_difficulty[difficulty] = stats
    return result
