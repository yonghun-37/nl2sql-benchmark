# 25 — Optional "실행 허용" track: the solver may run read-only SQL

Default stays **off**. The no-exec track is the official benchmark. With the option on, the solver gets one extra
built-in tool, `run_sql`, during generation. Scoring is unchanged (same executor, same EX).

## A. Settings: a separate solver account

- Settings → ClickHouse 연결: new sub-section "문제 풀이용 계정 (실행 허용 트랙)". Same fields as the existing
  profile (default + per-host overrides: host, port, user, password, database, secure, settings_mode) stored under
  `solver_clickhouse` in `.nlb/settings.json`. Password masked everywhere, same as the grader profile.
- Explain in muted text: "SELECT 권한만 있는 읽기 전용 계정을 쓰세요. 채점용 계정과 분리하세요."
- "점검" button for it: connects, runs `SELECT 1`, reads `getSetting('readonly')`, and tries
  `SHOW GRANTS`. Warn (grader colour) if `readonly` is 0 **and** grants include anything beyond SELECT/SHOW,
  or if it is the same user as the grader account. Warning only, not a block (some setups cannot show grants).
- The solver account is never used by the grader, and the grader account is never used by the solver.

## B. The `run_sql` tool

Tool spec given to the model: `run_sql(sql: string, db_host: string?)` → text. `db_host` defaults to the item's
host; any other host is refused (the solver may only query the item's own host).

Every call goes through, in order:
1. **Statement policy** (new `nl2sql_bench/executor/solver_policy.py`, reusing `executor/guard.py`
   `prepare_select` + sqlglot ClickHouse dialect):
   - exactly one statement, top level SELECT or WITH … SELECT (EXPLAIN SELECT and DESCRIBE/SHOW TABLES/SHOW
     CREATE TABLE allowed too);
   - reject anywhere in the tree: INSERT, UPDATE, DELETE, ALTER, DROP, TRUNCATE, CREATE, RENAME, OPTIMIZE,
     SYSTEM, KILL, GRANT, REVOKE, ATTACH, DETACH, SET, USE, `INTO OUTFILE`, a `SETTINGS` clause;
   - reject table functions except `numbers`/`values`: in particular url, s3, s3Cluster, remote, remoteSecure,
     cluster, file, hdfs, mysql, postgresql, jdbc, odbc, executable, input, dictionary, azureBlobStorage;
   - if sqlglot cannot parse it, reject (fail closed).
   Rejection returns `정책 차단: <reason>` to the model and is logged; it does not count as an execution.
2. **Resource limits**, sent as query settings when `settings_mode` allows (otherwise rely on the account
   profile and say so in the run manifest): `max_execution_time` (default 10 s), `max_result_rows` (default 10 000,
   `result_overflow_mode=break` is NOT allowed — overflow is an error), `max_rows_to_read`/`max_bytes_to_read`
   configurable, `readonly=2` is not sent (account must enforce). Client timeout = max_execution_time + 5 s.
3. **Output to the model**: column names + types and the first `preview_rows` rows (default 20), values truncated to
   200 chars, total ≤ 4 000 chars, plus `총 N행` (or `N행 이상` if limited). Errors return the ClickHouse error
   category and first line of the message.
4. **Budget**: `max_sql_calls` per item (default 5). After the budget, the tool returns "실행 횟수 한도에 도달했습니다.
   최종 SQL을 제출하세요." Calls still count toward `max_steps`.

The tool is available to both llm_only and llm_mcp systems when the option is on (llm_only becomes a tool loop
with just this tool). Gold SQL is never sent; the tool never touches the grader account.

## C. Run spec, manifest, labelling

- New run option in the 새 실행 screen: checkbox "실행 허용 트랙 (문제 풀이 AI가 SELECT 실행 가능)", plus the three
  numbers (max_sql_calls, preview_rows, max_execution_time). Disabled with an explanation when the solver account
  is not configured.
- `run.json`/manifest: `track: "no_exec" | "exec"` and the exec limits (no secrets). Old runs = `no_exec`.
- Trace: each `run_sql` call stored like other tool calls (sql, status, row count, elapsed ms, truncated preview).
- Run list, run view, reports and ledger show a "실행 허용" badge for exec runs.
- Compare view: if selected runs mix tracks, show a warning "실행 허용 트랙과 미허용 트랙이 섞여 있습니다. 순위 비교로
  쓰지 마세요." Paired stats (ticket 24) still show.
- Efficiency metrics: add mean `run_sql` calls per item and policy-block count.
- Leakage scan (ticket 24) also scans `run_sql` results.

## Tests (fakes only)

- Policy table test: ≥ 30 statements (allowed and blocked, incl. `WITH x AS (DELETE…)`-style tricks, comments hiding
  keywords, `SELECT * FROM url(...)`, multi-statement with `;`, `SETTINGS readonly=0`, lowercase/mixed case,
  unparsable → blocked).
- Tool loop with a fake executor: budget enforced, host restriction, preview truncation, error passthrough.
- Settings round-trip with password masking; grader never receives solver credentials.
- Integration test (`@pytest.mark.integration`): with docker ClickHouse readonly user, `ALTER TABLE … DELETE` is
  refused by the server even if the policy is bypassed.

## Done when

`.venv/bin/pytest -q` passes. Screenshots in `docs/specs/exec-track/`: solver-account settings, new-run checkbox,
run view with the badge and a trace showing a run_sql call and a policy block.
