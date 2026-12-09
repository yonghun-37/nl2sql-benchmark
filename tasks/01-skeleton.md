# 01 — Project skeleton, config, golden loader

Scope (see DESIGN.md §3.1, §7, §8, §9, §10):
- `pyproject.toml` (package `nl2sql_bench`, console script `nlb = nl2sql_bench.cli:main`), `.gitignore` (`.venv/ runs/ reports/ .env data/*` except `data/sample_golden.jsonl`), create `.venv` and install editable with dev deps.
- `config.py`: load YAML, `${VAR}` env substitution (+ optional `.env` loading, simple parser, no extra dep), dataclasses for config sections, `masked_dump()` that hides secrets.
- `types.py`: `GoldenItem(id, question, gold_sql, db_host, difficulty, extra: dict)`.
- `dataset.py`: read JSONL with `field_map`; auto id `q0001…` if no id field; report malformed lines with line numbers (collect, don't crash on first); duplicate id detection; filter helpers (limit, difficulty, ids); `dataset_hash()` (sha256 of file bytes).
- `data/sample_golden.jsonl`: ~12 synthetic items, fields `question, query, db_ip, level` (level ∈ easy/medium/hard), ClickHouse-flavoured SQL on fictional tables.
- `configs/example.yaml` as in DESIGN §8 (field_map matching the sample).
- `cli.py` with argparse subcommands from §7; only `validate` implemented now (schema check part only: counts per difficulty/db_host, errors). Others print "not implemented yet" and exit 2.
- Tests for config env substitution, masking, loader (field map, auto id, malformed lines, duplicates).
