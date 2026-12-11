# 13 — Gold result snapshot + result previews

Scope: DESIGN.md §14 (all subsections). Depends on tickets 11–12 being merged (web settings tab exists).

1. `gold/snapshot.py`: create/load/activate snapshots per §14.1; type-preserving value codec (`gold/codec.py`) for every type `normalize_value` handles plus ClickHouse types returned by clickhouse-connect (Decimal, date, datetime incl. tz, UUID, IPv4/IPv6, bytes, list/tuple/dict, NaN/±Inf, None). gzip JSONL streaming read/write. Atomic directory creation (write to tmp dir → rename).
2. Two executions per gold for nondeterminism check; static lint for volatile functions (use sqlglot when it parses, regex fallback); zero-row and >10,000-row warnings.
3. Evaluate: `scoring.gold_source` auto|snapshot|live per §14.2; per-result `gold_from`; summary counts; `gold_missing` reason excluded from EX like gold_error.
4. Result previews per §14.4 in results.jsonl; export only with `--include-previews` (CLI flag + web export option).
5. CLI: `nlb gold snapshot|verify|status`.
6. Web: API `GET /api/gold`, `POST /api/gold/snapshot` (queued job with progress events), `POST /api/gold/verify`; settings tab "정답 스냅샷" section; confirm-step line; item detail shows gold vs pred preview side by side with column alignment from the compare permutation and differing cells marked with a `--grader` underline (not fill). Keep §12.3 visual language.
7. Tests: codec round-trip property — for a table of tricky values, `compare(live_gold, pred) == compare(decode(encode(live_gold)), pred)`; auto fallback when sql hash changed; snapshot mode → gold_missing; nondeterminism detection with a fake executor returning different rows; lint cases; previews truncated; export excludes previews by default; web snapshot job.

## Fix from review of 12 (frontend)
- Left rail's right border stops at the first viewport height on long pages (#/new, #/settings). Make the rail `position: sticky; top: 0; height: 100vh; overflow-y: auto` (desktop) so the divider spans the full page and the run list scrolls independently.
