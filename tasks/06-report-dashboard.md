# 06 — Export + offline HTML dashboard

Scope (DESIGN.md §6):
- `report/load.py`: load one or more run dirs (results.jsonl + summary.json + run_meta.json if present).
- `report/export.py`: `nlb export --runs runs/* --format csv|xlsx|jsonl --out PATH`. Rows = results flattened (one row per run×question; nested dicts flattened with dot keys; long SQL kept). XLSX: sheets `summary` (one row per run with key metrics), `by_difficulty`, `results`, `wide` (question × system correct matrix). CSV: write `<out>_results.csv` and `<out>_summary.csv`. Excel-safe: prevent formula injection (prefix `'` for cells starting with = + - @).
- `report/dashboard.py` + `report/template.html`: `nlb report --runs runs/* --out reports/dashboard.html`. Single self-contained file, NO external CDN/fonts; data inlined as JSON in a `<script type="application/json">` tag (escape `</`). Vanilla JS + inline SVG charts.
  Views: leaderboard (Benchmark Index, EX ± CI, Valid SQL, p50/p90 latency, avg tokens, prompt hash, run date), EX by difficulty grouped bars, mismatch_reason distribution per system, question × system matrix (filters: difficulty, db_host, "all wrong", "only X correct"), question detail panel (question, gold_sql vs pred_sql side by side, reason, errors, tool call count). Korean UI labels. Light theme, readable, works for ~2000 questions × 10 systems without freezing (virtualize or paginate the matrix).
- Tests: export round-trip on fixture runs, formula-injection guard, dashboard HTML contains inlined data and no `http://`/`https://` asset references, `</script>` in data is escaped.
