# Ticket 19 — ClickHouse failure diagnostics and doctor command

On the company PC almost every item fails with "ClickHouse execution failed (code N)", so scoring
is effectively blocked. The executor throws away the server message, labels every failure
`pred_error`, and gives no hint. Likely real causes, in rough order:

1. **Read-only account (code 164 READONLY).** With a profile that has `readonly=1`, the server
   refuses every query that sets settings. We send `readonly`, `max_execution_time`,
   `max_result_rows`, `result_overflow_mode`, `timeout_overflow_mode` and `wait_end_of_query` on
   every query, so everything fails, gold included.
2. **Wrong port/protocol.** clickhouse-connect speaks HTTP (8123, or 8443 with TLS), not native
   9000/9440. Using 9000 gives connection/protocol errors.
3. **HTTP proxy.** clickhouse-connect reads `HTTP_PROXY`/`HTTPS_PROXY`/`NO_PROXY` from the env, so an
   internal IP can go through the company proxy.
4. **Default database.** Golden SQL with unqualified table names fails with UNKNOWN_TABLE (60) when
   the profile's `database` is not the one the SQL assumes, or with UNKNOWN_DATABASE (81).
5. Auth (516 AUTHENTICATION_FAILED, 192 UNKNOWN_USER), or the host column in the JSONL is not what we
   connect to (e.g. hostname vs IP, a port inside the field).

Update DESIGN.md (executor, outputs) and README troubleshooting (Korean, with the code table below).

## A. Keep the real error
- In `ExecResult`, keep `error` as a short category plus the scrubbed server message:
  `"<category>: <ClickHouse message>"`, masked with the config's secret pattern and capped at
  500 chars. Add `error_code: int | None` and `error_name: str | None` (from
  `clickhouse_connect...Error.code/.name`) and `error_category`.
- Categories: `connect` (refused/DNS/unreachable/proxy), `tls`, `auth`, `readonly_settings`
  (code 164 or a message about readonly while setting a setting), `unknown_table`/`unknown_database`
  (60/81), `unknown_column` (47), `syntax` (62), `timeout`, `too_many_rows`, `memory` (241),
  `guard` (our SQL guard), `other`.
- `error_type` stays as today for scoring compatibility, but it must not be `pred_error` for a
  *gold* execution failure. Check what scoring does with gold failures today, then make gold
  failures `gold_error` and keep them out of EX (they are not the model's fault). Exclude them from
  the denominator and report the count separately as "채점 불가(정답 실행 실패)". If this is
  already the behaviour, keep it and just add a test.
- results.jsonl carries `gold_exec.error_category/code` and `pred_exec.error_category/code`.
  summary.json gets `error_breakdown: {gold: {category: n}, pred: {category: n}}`.

## B. Settings mode for read-only accounts
- `clickhouse.settings_mode: auto | send | none` (default `auto`), also settable per host profile.
  - `send`: today's behaviour.
  - `none`: send no per-query settings. Safety then relies on the account itself: before running
    anything, check `SELECT getSetting('readonly')` and require ≥ 1. If it is 0, refuse with a clear
    ConfigError ("이 계정은 쓰기 가능 계정입니다. settings_mode=none은 읽기 전용 계정에서만 허용됩니다").
    Enforce the row limit client-side (stream/fetch at most `max_result_rows + 1` rows if the driver
    allows it, else check after) and the time limit with the driver's `send_receive_timeout`.
  - `auto`: try `send`. On the first `readonly_settings` failure for a host, check
    `getSetting('readonly')`. If it is ≥ 1, switch that host to `none` for the rest of the process,
    log one warning, and retry the query once. Otherwise surface the error.
  - With `readonly=2` accounts, `send` works. Do not change that path.
- Record the effective mode per host in run_meta.json.

## C. `nlb ch-check`
`nlb ch-check --config X [--host H] [--sample N]` and a "ClickHouse 점검" button in Settings → 정답
스냅샷 area. For every distinct db_host in the golden set (or `--host`), print one block:
- resolved host, port, secure, user, database (never the password), proxy in effect or not;
- connect + `SELECT version(), currentUser(), currentDatabase(), getSetting('readonly')` → ok/fail
  with category and Korean hint;
- settings test: run `SELECT 1` with our settings → ok, or `readonly_settings` with "settings_mode
  auto가 자동으로 전환합니다";
- run the first N (default 3) gold queries for that host → ok/fail with category, code, message;
- a summary line per host.

Korean hints per category, e.g.:
| category | hint |
|---|---|
| connect | IP·포트 확인. clickhouse-connect는 HTTP 포트(8123, TLS면 8443)를 씁니다. 9000은 네이티브 포트라 안 됩니다. 프록시를 쓰고 있으면 NO_PROXY에 DB IP를 추가하세요. |
| auth | 사용자/비밀번호 확인 (CH_USER, CH_PASSWORD 환경변수 또는 hosts 프로필). |
| readonly_settings | 읽기 전용 계정이라 쿼리 설정을 바꿀 수 없습니다. settings_mode: auto(기본) 또는 none으로 두세요. |
| unknown_table / unknown_database | 기본 DB가 다릅니다. hosts 프로필의 database를 골든 SQL이 쓰는 DB로 맞추세요. |
| syntax / unknown_column | SQL 자체 문제 — 정답 SQL이면 골든셋 확인, 예측이면 모델 오답. |

## D. Web
- Run view: a failure summary strip above the answer sheet when errors exist: counts per category,
  split by 정답/예측, e.g. "정답 실행 실패 34 · readonly_settings 34". Clicking a category filters the
  sheet. If most gold executions failed, show a banner "채점 환경 문제일 가능성이 큽니다 → ClickHouse 점검".
- The item drawer shows category, code and the message.

## E. Proxy
- `clickhouse.use_env_proxy` (default true; per host profile too). When false, pass explicit
  `http_proxy=None`… check the installed clickhouse-connect API for how to disable env proxies (it reads
  env in `httputil`). Do not guess; if there is no switch, temporarily filter the env for client
  creation in a safe, thread-safe way, or document NO_PROXY instead and say so in Notes.

## Tests (fakes only)
- Category mapping from fake `clickhouse_connect` errors (codes 164, 60, 81, 47, 62, 516, 241,
  connection refused, TLS).
- The message is kept, masked and capped. The password never appears.
- auto mode: the first 164 → readonly check → switch → retry succeeds; a readonly=0 account → error, no
  switch; `none` with readonly=0 → ConfigError.
- Gold failures are excluded from EX and counted separately; error_breakdown in summary.
- ch-check output with a fake client, including the hints and no secrets.

Final message per AGENTS.md.

## F. ClickHouse connection settings in the web UI (gap found by the user)
The user never entered DB credentials. Today they come only from the YAML `clickhouse:` section
(`${CH_USER}`/`${CH_PASSWORD}`), and if that section is missing the built-in defaults are used
silently: user `default`, empty password, port 8123, database `default`. That alone fails every
query with an auth error on a real server.
- Add a "ClickHouse 연결" section to Settings, above 정답 스냅샷, stored in `.nlb/settings.json` like
  the other registries (password write-only, `${VAR}` allowed, never returned, masked in logs):
  default profile (port, user, password, database, secure, settings_mode, use_env_proxy) and
  per-host overrides (host → database/port/user/password…). Pre-fill the host list from the distinct
  `db_host` values of the golden set, showing the item count per host.
- Precedence: settings.json > YAML > built-in defaults. Show where each effective value came from
  ("설정", "YAML", "기본값").
- If the effective profile still uses the built-in defaults for user/password, warn everywhere it
  matters: on the settings section, at the new-run confirm step, and in `nlb ch-check` / `nlb run`
  ("ClickHouse 계정이 설정되지 않아 기본값(default/빈 비밀번호)으로 접속합니다").
- A "연결 확인" button per host runs the ch-check block for that host only.
- Tests: precedence, the secret never returned, the defaults warning, and the host list from the golden set.
