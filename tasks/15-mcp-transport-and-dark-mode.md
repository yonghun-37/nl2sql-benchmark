# Ticket 15 — MCP transport/diagnostics + dark mode

Context: on the company PC, connecting to `http://<openmetadata_ip>:<port>/mcp` failed in the
settings screen. We only support Streamable HTTP and the error says only `ConnectError` or
`HTTP 404`, which does not help. OpenMetadata's MCP server is at `{OM_URL}/mcp` (default port 8585,
plus any sub-path such as `/openmetadata/mcp`). OpenMetadata 2.x uses Streamable HTTP. 1.x docs
describe SSE. Auth is a `Authorization: Bearer <JWT>` header (a personal access token or a bot JWT).
The MCP Server application must be installed in OpenMetadata (Settings → Applications).

Two parts. Do both. Update DESIGN.md §13 (MCP) and §12.3 (visual) and README to match.

## Part A — MCP transport and connection diagnostics

### A1. Transport option
- Add `transport: str = "auto"` to `MCPConfig` with the values `auto | streamable_http | sse`.
  Accept it in YAML `mcp:` and in the settings `mcp_servers[]` entry. Validate it: an unknown value
  is a `ConfigError`.
- `streamable_http` uses the current path. `sse` uses `mcp.client.sse.sse_client(url, headers=..., timeout=...)`
  from the installed `mcp` SDK, with the same Bearer header.
- `auto`: try Streamable HTTP first. If the failure is HTTP 404, 405, 406 or 400, or the server
  returns `text/event-stream` on GET or similar, try SSE at the same URL. If that also fails and the
  URL does not already end in `/sse`, try `<url>/sse`. The first one that completes `initialize()`
  wins. Do not retry on 401/403, connection errors, timeouts or TLS errors: those will not be fixed
  by another transport.
- Record which transport and final URL succeeded. Show them in the verify result, e.g.
  "연결됨 · Streamable HTTP" or "연결됨 · SSE (…/mcp/sse)". Save it to the run's `run_meta.json`
  under the MCP server entry (never the token).

### A2. Proxy
- Company PCs often set `HTTP_PROXY`/`HTTPS_PROXY`, and an internal IP then goes through the proxy
  and fails. httpx uses env proxies by default (`trust_env=True`).
- Add `use_env_proxy: bool = True` to the MCP config/settings entry. When it is false, build the
  httpx client with `trust_env=False`. This applies to both transports. For SSE, use the SDK's
  `httpx_client_factory` hook if it exists in the installed version; check its signature, do not guess.
- Apply the same option to the LLM connection (`openai_compat`) as `use_env_proxy` on the
  connection entry, passing an `httpx.AsyncClient(trust_env=False)` to the OpenAI client when it is off.
- Settings UI: a checkbox "시스템 프록시 사용 (HTTP_PROXY)" under each connection and MCP server, on by default.

### A3. Diagnostics
Replace the bare `type(exc).__name__` reasons with a short Korean reason plus a hint. Create one
function, e.g. `diagnose(exc, url) -> str`, in `mcp_client.py`, used by web verify, `nlb mcp-tools`
and runs. Unwrap exception groups and causes to find the real error. Cases:

| Cause | Message (example) |
|---|---|
| `ConnectError` / refused | 서버에 연결할 수 없습니다 (host:port). IP·포트와 방화벽을 확인하세요. OpenMetadata 기본 포트는 8585입니다. |
| `ConnectError` while a proxy env var applies to this URL (and NO_PROXY does not exclude it) | …프록시(HTTP_PROXY)를 거치고 있습니다. '시스템 프록시 사용'을 끄거나 NO_PROXY에 추가해 보세요. |
| Timeout | 응답 시간 초과 |
| TLS/SSL error | TLS 인증서 오류 (https 주소/사내 인증서 확인) |
| HTTP 401/403 | 인증 실패 (HTTP 401). 토큰이 만료됐거나 권한이 없습니다. OpenMetadata 프로필 → Access Token 에서 새로 발급하세요. |
| HTTP 404 on every tried transport | 경로를 찾을 수 없습니다 (HTTP 404). 주소가 `http://host:8585/mcp` 형태인지, OpenMetadata에 MCP 서버 앱이 설치되어 있는지 확인하세요. |
| HTTP 405/406 | 이 주소는 MCP 전송 방식이 맞지 않습니다 (HTTP 405). 전송 방식을 SSE로 바꿔 보세요. |
| HTML response (e.g. login page/UI) | MCP가 아닌 웹 페이지가 응답했습니다. 경로에 `/mcp`가 빠졌을 수 있습니다. |
| anything else | `<ExceptionType>: <message, secrets masked, max 200 chars>` |

- In `auto` mode, list what was tried: "Streamable HTTP: HTTP 404 · SSE: HTTP 404 · SSE(/sse): HTTP 404".
- Never include the token, and never echo response bodies beyond 200 chars after masking.
- Keep the existing English `MCPError` text for logs if useful, but the UI shows the Korean message.

### A4. CLI probe
- `nlb mcp-tools` already exists. Add `--url`, `--token-env VAR`, `--transport` and `--no-proxy` so it
  works without a config file, and print one line per attempt (transport, URL, result), then the tool
  list with hidden tools marked as before. Document it in README under troubleshooting as the first
  thing to run on the company PC.

### A5. Settings UI
- MCP server form: add a "전송 방식" select (자동 (권장) / Streamable HTTP / SSE) and the proxy
  checkbox. Placeholder for URL: `http://host:8585/mcp`. A one-line hint under the URL field:
  "OpenMetadata 주소 뒤에 /mcp. 토큰은 프로필 → Access Token에서 발급".
- The verify result shows the Korean diagnosis on failure (multi-line allowed, wrap, not truncated),
  and the transport on success.

### Tests (fakes only, no network)
- `auto` falls back from Streamable HTTP 404 to SSE, then to `/sse`; it does not fall back on 401 or ConnectError.
- `transport` validation; `use_env_proxy=False` reaches the httpx client(s) (`trust_env=False`).
- `diagnose()` table rows, including the proxy hint driven by a monkeypatched env and `NO_PROXY`,
  and that a token in the exception text is masked.
- Settings API round-trips `transport` and `use_env_proxy`, and the run_meta records the transport.

## Part B — Dark mode

- Theme setting: 시스템 / 라이트 / 다크, a small toggle in the top bar (an icon button cycling the three,
  with `aria-label` and a title showing the current one). Stored in `localStorage` (`nlb-theme`).
  Default is 시스템 (`prefers-color-scheme`).
- Avoid a flash of the wrong theme: a tiny inline script in `<head>` of `index.html` sets
  `document.documentElement.dataset.theme` before CSS paints. The CSP, if any, must still allow it
  (check `web/app.py` headers; use a hash or keep it external but blocking in `<head>`).
- All colours already go through tokens in `app.css :root`. Add `:root[data-theme="dark"]` and
  `@media (prefers-color-scheme: dark) { :root:not([data-theme="light"]) { … } }` overrides with
  `color-scheme: dark`. Do not duplicate component rules; only tokens change. If any component uses a
  literal colour, `white`, `black` or an rgba not derived from tokens, convert it to a token first.
- Dark palette, "answer sheet under a desk lamp". Keep the identity: pink rules, red-pen grader.
  - `--paper: #15171E` (desk-dark navy-black, not pure black)
  - `--ink: #E7E8EE`
  - `--muted: #9BA1B0`
  - `--rule: #7A3F3A` (dim pink rule lines)
  - `--rule-soft: #2A1E21`
  - `--grader: #FF5B6B` (red pen, must be ≥ 4.5:1 on --paper for text; check and adjust)
  - Verify the derived `color-mix` tokens still read correctly (borders visible, not glaring).
  - `.button.primary` uses `color: var(--paper)` on `--grader`. Check contrast in dark: if below 4.5:1,
    add a `--on-grader` token (light: `--paper`, dark: `#15171E` or `#FFFFFF`, whichever passes).
- Charts/marks: the ○ ╱ × – grader marks and any SVG must use `currentColor` or tokens, so they follow.
- The static HTML dashboard from `nlb report` (`report/template.html`) gets the same tokens and
  `prefers-color-scheme` support only (no toggle).
- Screenshots: take light and dark versions of the run view, compare view, settings and the new-run
  flow into `docs/specs/web-dark/`. Use the demo runs approach from earlier tickets (fake data only).

## Done when
- `.venv/bin/pytest -q` passes.
- DESIGN.md and README updated (MCP transport/proxy/troubleshooting, theme).
- Final message per AGENTS.md, including the measured contrast ratios for ink/paper, muted/paper,
  grader/paper and on-grader/grader in dark mode.
