# Ticket 16 — MCP/LLM credential hygiene

Context: the same OpenMetadata MCP server works from OpenCode (remote MCP with
`headers: {Authorization: "Bearer <jwt>"}`) but not from us. The JWT is very long (~1 KB). Our
code does not truncate it: there is no `maxlength`, JSON storage and httpx headers have no limit.
Paste mistakes are the more likely cause:
- The user pastes `Bearer eyJ…` (copied from an OpenCode/Claude config) into the token field. We then
  send `Authorization: Bearer Bearer eyJ…` and get a 401.
- The pasted value has a trailing newline/space, or a line break in the middle from a wrapped copy.
  httpx raises `LocalProtocolError`, or the server rejects it.
- The value is wrapped in quotes.

## Do
1. One `normalize_secret(value) -> str` in `settings.py`, applied on save (settings API, YAML load)
   and again right before building headers (`mcp_client.open_mcp`, `openai_compat`):
   - strip surrounding whitespace and one pair of matching surrounding quotes (`"…"`, `'…'`);
   - for MCP tokens, strip a leading `Bearer ` (case-insensitive, any spaces);
   - remove internal `\r`/`\n`/spaces only if what remains is a valid JWT/opaque token charset
     (`[A-Za-z0-9._~+/=-]`); otherwise raise `ConfigError("토큰에 공백이나 줄바꿈이 섞여 있습니다")`.
   - `${VAR}` references are normalized after resolution, not before.
2. Verify result and `nlb mcp-tools` show safe facts about the token actually sent, never its value:
   length, whether it looks like a JWT (3 dot-separated base64url parts), and if so the decoded
   payload's `exp` as a local datetime with "만료됨" when it is past, plus `sub`/`iss` if present.
   Decode without verifying the signature. Do not show other claims.
   Example: "토큰 812자 · JWT · 만료 2027-01-05 09:00 · sub=ingestion-bot".
3. Settings token field: after paste, show a hint under the field with the length and
   "앞의 'Bearer '는 자동으로 제거됩니다" when it was present. Never echo the value.
4. Import from OpenCode (optional, small): `nlb mcp-import-opencode [path]` reads an `opencode.json`
   / `opencode.jsonc` (strip `//` comments), takes each `mcp.<name>` entry with `"type": "remote"`,
   and creates a settings `mcp_servers` entry with url, token from `headers.Authorization`
   (normalized), `transport: auto`. An `{env:VAR}` value is stored as `${VAR}`. Print what was
   imported with the token masked. Do not overwrite an existing entry with the same id; report it.

## Tests (fakes only)
- normalize: `Bearer x`, `bearer   x`, `"x"`, `x\n`, `x\ny` (JWT chars → joined), `x y!` (error).
- Header built from a token saved with a `Bearer ` prefix is exactly `Bearer <token>`.
- JWT facts: expired/not expired, non-JWT token, no `exp`; the token value is absent from the output.
- OpenCode import with jsonc comments, `{env:VAR}`, and an id collision.

Update README troubleshooting and DESIGN.md §13. Final message per AGENTS.md.
