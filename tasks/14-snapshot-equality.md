# 14 — Snapshot equality must use scoring semantics

Bug (review of 13): `gold/snapshot.py` decides "same result" by comparing the whole `_result_hash` dict (ordered + unordered) with `normalize_value(cell, 0)`. Consequences on real ClickHouse:
- Gold SQL without a top-level ORDER BY returns rows in nondeterministic order (parallel execution) → false `nondeterministic` warnings at snapshot time and false `result_changed` in `nlb gold verify`.
- Float aggregates (sum/avg over Float64) can differ in the last bits between executions → same false positives.

Fix:
1. Single helper `same_result(gold_sql, a: ExecResult, b: ExecResult, cfg) -> bool` that calls the scoring `compare()` with `ordered = has_top_level_order_by(gold_sql)` (respecting `scoring.strict_order`) and `cfg.float_tol`. Use it for the double-execution nondeterminism check and for verify (decode the snapshot rows and compare against the live result). Hashes may stay as a fast path only: if the relevant hash (ordered when ordered, else unordered) matches → equal; otherwise fall back to `same_result`.
2. Store in the snapshot record which hash is authoritative (`order_sensitive: bool`).
3. Verify output distinguishes `result_changed` from `order_only_changed` (the latter only reported for order-insensitive queries as info, not a failure) — actually: for order-insensitive gold, order-only differences are NOT reported at all.
4. Tests: unordered gold with shuffled rows → no warning / no drift; ordered gold with swapped rows → drift; float sum differing at 1e-12 relative → no drift; differing at 1e-3 → drift; strict_order=always honored.
