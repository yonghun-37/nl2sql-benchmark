# 08 — Web backend (FastAPI) + job runner

Scope: DESIGN.md §12.1, §12.2. Frontend comes in ticket 09 — for now serve a placeholder `web/static/index.html`.

- Dependencies: add `fastapi`, `uvicorn` (and `sse-starlette` only if really needed — prefer a plain `StreamingResponse` with `text/event-stream`). Update AGENTS.md allowed list accordingly. For tests use FastAPI `TestClient` (`httpx` already allowed).
- `pipeline/generate.py` and `pipeline/evaluate.py`: add optional `on_progress` callback (sync callable, called from the running loop/thread; must not break CLI behaviour). Event shape in DESIGN §12.2.
- `web/jobs.py`: `JobManager` with single worker + FIFO queue, states queued/running/done/failed/cancelled/interrupted, persisted to `runs/<id>/job.json`; on startup mark stale `running` as `interrupted`. Per-run event history buffer so a late SSE subscriber gets a snapshot first. Cancel semantics per §12.2. Failures store a user-readable message (e.g. missing env var name) — never secrets.
- `web/app.py`: all endpoints in §12.2. POST guard: require header `X-NLB: 1` and Host in {127.0.0.1, localhost}[:port] → else 403. Masked configs only. Path params validated (run ids: `[A-Za-z0-9._+-]+`, must resolve inside runs dir).
- CLI: `nlb serve --config cfg.yaml [--runs-dir runs] [--port 8765]` binds 127.0.0.1 only; print the URL.
- Tests (fakes for LLM/executor injected via `create_app(..., system_factory=, executor_factory=)`): start run → events stream → done with results; queueing of a second run; cancel during generate then resume; restart marks interrupted; POST without header → 403; path traversal rejected; secrets absent from every JSON response; compare/export endpoints on fixture runs.
