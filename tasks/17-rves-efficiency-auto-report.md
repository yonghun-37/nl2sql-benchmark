# Ticket 17 — R-VES, tool-use efficiency, automatic report and run ledger

Today a run writes `runs/<id>/{run_meta.json,predictions.jsonl,results.jsonl,summary.json}`. A
static dashboard only exists when someone runs `nlb report`, and there is no history across runs.
This ticket adds two metrics and makes every finished evaluation produce a report and a ledger entry.
Update DESIGN.md (§ metrics, § outputs, § web) and README.

## A. R-VES (reward-based valid efficiency score, BIRD style)

Per item, among EX-correct items only:
- Time the gold SQL and the predicted SQL on ClickHouse, **interleaved** (g, p, g, p, …),
  `scoring.ves.repeats` times each (default 3). Take the median for each.
- Prefer server time. If `clickhouse-connect` exposes the query summary (`result.summary`
  `elapsed_ns`, from the `X-ClickHouse-Summary` header), use it. Check what the installed version
  provides; do not guess. Otherwise fall back to the client wall time. Record which one was used
  (`ves_clock: "server" | "client"`).
- Ratio `τ = gold_ms / pred_ms` (guard `pred_ms <= 0` → treat as τ ≥ 2).
- Reward: τ ≥ 2 → 1.25; 1 ≤ τ < 2 → 1.0; 0.5 ≤ τ < 1 → 0.75; 0.25 ≤ τ < 0.5 → 0.5; τ < 0.25 → 0.25.
  EX-wrong, error, or no-SQL items → 0.
- `r_ves = 100 × mean(reward)` over all scored items. Also report it by difficulty and db_host,
  like EX.
- Per item, store `ves: {gold_ms, pred_ms, ratio, reward, clock}` in results.jsonl.
- Timing runs use the same readonly executor and guard as scoring. Use the same `max_execution_time`.
  If a timing run fails or times out, reward = 0 and store the reason.
- Config: `scoring.ves.enabled` (default true), `scoring.ves.repeats` (default 3, 1–10). The web
  new-run flow shows a checkbox "효율(R-VES) 측정" in the confirm step, on by default, with a hint
  "정답 문항마다 정답·예측 SQL을 3번씩 더 실행합니다".
- Timing uses `use_query_cache=0` if the setting exists on the server, so cached results do not
  distort it. Pass it as a per-query setting and ignore it if ClickHouse rejects it.
- Concurrency: timing runs go through the same scoring concurrency limit, and the two queries for
  one item run back to back, not in parallel with each other.
- R-VES is not part of the Benchmark Index. It is reported next to it.

## B. Tool-use efficiency

The data already exists per item (`llm_calls`, `tool_calls`, `tool_calls_by_name`). Summarize it:
- `tool_calls`: mean, p50, p90. `llm_calls` (steps): mean, p50, p90.
- `tool_calls_by_name`: total calls and the share of items that used each tool.
- `max_steps_hit_rate`: share of items that ended because `max_steps` was reached. Record a
  `stop_reason` per item in generation (`submitted | max_steps | no_sql | error`) if it is not
  recorded yet. Old runs without it show "–".
- `ex_by_tool_calls`: EX bucketed by tool calls (0, 1–2, 3–5, 6+), so you can see whether more
  exploration helps.
- `llm_only` runs show tool metrics as "–", not 0.

## C. Automatic report and ledger

After every successful evaluation (CLI `nlb evaluate`/`nlb run` and web jobs):
1. Write `runs/<id>/report.html`: a self-contained single-run report from the existing dashboard
   template code. No network, fonts embedded or system fallback, light/dark via
   `prefers-color-scheme`. It contains:
   - the header: system (model, prompt hash, MCP servers + transport + allowed tools), golden set
     path/hash, gold source/snapshot id, date, git commit;
   - Benchmark Index with CI, EX, R-VES, valid SQL rate, latency, tokens, tool efficiency;
   - by-difficulty and by-db_host tables, the mismatch reason counts, the ex_by_tool_calls table;
   - the list of wrong/error items with question, gold SQL, predicted SQL and reason.
2. Write `runs/<id>/report.md`: the same numbers as a short Markdown summary for pasting into chat
   or a wiki. No result rows and no previews.
3. Append one line to `runs/ledger.jsonl`: run_id, finished_at, system name, model, prompt hash,
   MCP servers/tools digest, dataset hash, item count, gold snapshot id, benchmark_index, ci, ex,
   r_ves, valid_sql_rate, latency p50, tokens, tool_calls mean. Use a file lock (reuse
   `pipeline/locking.py`). Re-evaluating a run appends a new line with `reeval: true`; readers use the
   latest line per run_id.
4. `nlb ledger` prints the ledger as a table (latest per run, newest first), with `--csv out.csv`.
5. Report generation failure must not fail the evaluation. Log it and show a warning in the web UI.
6. `nlb report-run <run_dir>` regenerates report.html and report.md for an old run.
   For runs without R-VES data, show R-VES as "–".

## D. Web

- Run view: show R-VES and tool efficiency next to the index. A "보고서" link opens `report.html`
  (served read-only from the run dir through the existing path-safe run file access; add the route if
  needed, with the same traversal protections). Also add a "요약 복사" button that copies report.md.
- Compare view: add R-VES, tool calls mean and max_steps_hit_rate columns to the leaderboard.
- A "기록" tab (or a section in compare): the ledger as a table, newest first, with a sparkline-free
  simple table. Clicking a row opens that run. Mark rows whose dataset hash or snapshot id differs
  from the newest row ("골든셋 다름"), because their scores are not directly comparable.

## Tests (fakes only)
- Reward table boundaries (τ = 2, 1, 0.5, 0.25, and just below each), `pred_ms = 0`, a wrong item → 0.
- Interleaving order and median with a fake executor that records calls. Timing failure → 0 with a reason.
- `ves.enabled = false` → no extra executions, and r_ves is absent and shown as "–".
- Tool metrics, including llm_only showing "–" and the ex_by_tool_calls buckets.
- report.html/report.md written after evaluation, and a report failure does not fail evaluation.
- Ledger append under concurrency, the reeval line, and latest-per-run reading.
- The report route rejects traversal.

Screenshots of the run view, compare and the 기록 tab in light and dark go in `docs/specs/rves-report/`.
Final message per AGENTS.md.
