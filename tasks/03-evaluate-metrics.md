# 03 — Evaluate pipeline + metrics + summary

Scope (DESIGN.md §3.2–3.4, §4.3, §7):
- `pipeline/evaluate.py`: read golden + `runs/<id>/predictions.jsonl`, execute gold & pred via Executor (thread pool, `concurrency`), gold cache per (host, sql) within the run, write `results.jsonl` and `summary.json`. Items missing from predictions count as `no_sql`. gold failures excluded from EX denominator and counted separately.
- `scoring/sql_norm.py`: `em_norm(gold, pred)` — normalize via sqlglot (clickhouse) transpile/pretty-less, lowercase keywords, strip aliases/semicolons/whitespace; lexical fallback.
- `scoring/metrics.py`: EX (+ Wilson 95% CI), valid SQL rate, EM_norm, latency p50/p90/mean, token sums/averages, llm/tool call averages, mismatch_reason distribution; overall + by difficulty + by db_host; Benchmark Index with `difficulty_weights` (unknown difficulty weight 1).
- summary.json meta: run_id, system name, masked config snapshot, dataset hash, prompt file hash if present in predictions meta, git commit (if any), package versions, timestamps.
- CLI: `nlb evaluate --config --run`, and `nlb validate --exec` option that runs every gold SQL and reports failures.
- Tests with FakeExecutor and hand-written predictions fixture: metrics numbers checked exactly.

## Fix from review of 02 (do this first)
- `compare` treats `12345678901` (int) and `12345678901.0` (float) as different (`values`). Numeric values that are integral must compare equal regardless of int/float/Decimal type.
- Significant-digit rounding keys can split values that are within `float_tol` but straddle a rounding boundary. Keep the hashed-key fast path, but when it fails and either side contains non-integral floats, fall back to a tolerance-aware match: for the chosen column permutation, sort rows by a type-aware key and compare cell by cell with `math.isclose(rel_tol=float_tol, abs_tol=float_tol)` (strings/NULL exact). Ordered results compare cell by cell without sorting.
- Add regression tests for both cases (including 0.30000000000000004 vs 0.3, 1e-9 vs 0 with abs tol, and the big int case).
