# Instructions for coding agents

- Read `DESIGN.md` first. It is the source of truth. Implement only the ticket you are given (`tasks/NN-*.md`). If the design is ambiguous or seems wrong, implement the simplest reasonable choice and write it under "Notes for reviewer" in your final message — do not silently redesign.
- Python 3.12. Package: `nl2sql_bench`, managed with `pyproject.toml` (setuptools). Use a local venv at `.venv`.
- Keep dependencies minimal. Allowed: `clickhouse-connect`, `pyyaml`, `httpx`, `openai`, `anthropic`, `mcp`, `openpyxl`, `sqlglot`, `pytest`, `pytest-asyncio`, `fastapi`, `uvicorn`. Ask (in Notes) before adding others.
- Type hints everywhere; dataclasses or pydantic-free plain dataclasses for records.
- Tests: `pytest` under `tests/`. Unit tests must NOT require a network, a real ClickHouse or a real LLM — use fakes. Integration tests needing ClickHouse go behind `@pytest.mark.integration` and are skipped by default.
- Never put real company data in the repo. Only synthetic sample data in `data/sample_golden.jsonl`.
- Never write secrets to files or logs. Mask `password`, `api_key`, `token` in any config dump.
- Before finishing: run `.venv/bin/pytest -q` and make sure it passes. Report the test output summary in your final message.
- Final message format: (1) what was done, (2) files changed, (3) test result, (4) Notes for reviewer.
