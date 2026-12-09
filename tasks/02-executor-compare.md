# 02 — ClickHouse executor + result normalization/comparison

Scope (DESIGN.md §4.1, §4.2):
- `executor/clickhouse.py`: `Executor` protocol `execute(host, sql) -> ExecResult(ok, columns, rows, ms, error, error_type)`. ClickHouse impl with `clickhouse-connect`, one client per host (cached, thread-safe), settings `readonly=1`, `max_execution_time`, `max_result_rows` with overflow → error. Timeout → `error_type="timeout"`.
- SQL guard (`scoring/sql_norm.py` or `executor/guard.py`): strip comments/trailing `;`, reject multiple statements, require leading `SELECT`/`WITH` (case-insensitive, after comments/parens). Use `sqlglot` (clickhouse dialect) where useful, but guard must not reject valid ClickHouse SQL that sqlglot fails to parse — fall back to a lexical check.
- `has_top_level_order_by(sql)`: true only for outermost ORDER BY (not inside subquery/window). sqlglot first, lexical fallback.
- `scoring/normalize.py`: value normalization per §4.2.1 (floats with relative tolerance via rounding key to significant digits derived from `float_tol`; Decimal treated as float; NaN handled; nested arrays/tuples/maps).
- `scoring/compare.py`: `compare(gold: ExecResult, pred: ExecResult, ordered: bool, cfg) -> (match: bool, reason: str|None)` with column permutation matching (§4.2.3) and multiset vs ordered row comparison.
- `FakeExecutor` in tests (dict sql→result).
- Thorough unit tests: column reorder, alias difference, row reorder with/without ORDER BY, float tolerance, NULLs, duplicates in multiset, date vs datetime string, column count mismatch, empty results, ORDER BY in subquery only.

## Fix from review of 01
- `nlb validate --config configs/example.yaml` currently fails with "Missing environment variable CH_USER" even though schema validation needs no DB. Make env substitution tolerant: a missing `${VAR}` must not fail config loading; record it as unresolved, and raise a clear `ConfigError` naming the variable only when that value is actually used (e.g. when the ClickHouse executor is built, or an LLM/MCP client is created). Add tests.
- Design rule (DESIGN §5.2): the generate stage must never receive ClickHouse credentials. Keep the executor construction in a place only evaluate/validate use.
