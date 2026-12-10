# 07 — Polish + runbook README

1. Difficulty ordering: everywhere difficulties are listed (dashboard charts/filters, summary by_difficulty, XLSX by_difficulty sheet), order them by the key order of `scoring.difficulty_weights` from config (store that order in summary.json so the report can use it), then any remaining difficulties alphabetically. Currently the dashboard shows easy, hard, medium.
2. `README.md` (Korean) — runbook for the company PC:
   - install (Python 3.12, venv, `pip install -e .`), offline install hint (`pip download` → wheelhouse) in case the company PC has no internet.
   - `.env` variables: CH_USER, CH_PASSWORD, LITELLM_BASE_URL, LITELLM_API_KEY, OM_MCP_URL, OM_TOKEN.
   - Step-by-step first run: copy `configs/example.yaml` → `configs/local.yaml`; set `dataset.path` and `field_map` to real field names; `nlb validate` → `nlb validate --exec` (fix gold failures) → `nlb mcp-tools --system ...` (check hidden tools) → `nlb run --system ... --limit 5` smoke test → full run → `nlb report` / `nlb export`.
   - Comparing models: add a system entry per LiteLLM model alias with the same prompt; never edit a prompt between compared runs; prompt hash shown in dashboard.
   - Scoring rules summary (EX, ORDER BY rule, column order/alias ignored, float tolerance, gold failures excluded, Benchmark Index formula).
   - Security notes: solver has no DB access; never commit `data/`, `runs/`, `reports/`, `.env`.
   - Command reference table.
3. Add `configs/local.yaml` to `.gitignore` (`configs/local*.yaml`).
Tests for ordering. Run full test suite.
