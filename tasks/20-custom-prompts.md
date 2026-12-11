# Ticket 20 — Custom prompts (prompt library)

Today the system prompt is chosen in the new-run flow from repo files `prompts/*.md`. Placeholders
are replaced with `str.replace` (`{db_host}`). The user wants to define their own prompts in the web
UI. Runs must stay reproducible: a run must always show the exact prompt text it used.
Update DESIGN.md (§ systems/prompts, § web, § settings) and README.

## Storage and versioning
- User prompts live in `.nlb/prompts/<prompt_id>.json` (dir 700, files 600, atomic write, like settings):
  `{id, name, kind: "llm_only" | "llm_mcp" | "any", description, versions: [{version, text, sha256, created_at, note}]}`.
  They are outside the repo (`.nlb/` is already gitignored).
- Versions are immutable. Saving an edit appends a new version. "Delete" archives the prompt (hidden
  from pickers) but keeps the file, because old runs reference it. Only an archived prompt with no run
  references can be purged, behind a second confirmation.
- Built-in prompts from `prompts/*.md` show as read-only "기본" entries. "복제해서 편집" creates a user
  prompt from one.
- Reference format: `prompts/llm_mcp.md` (built-in, as today) or `user:<prompt_id>@<version>`. RunSpec,
  settings defaults and YAML `systems[].prompt` accept both. `user:<id>` without a version means
  "latest" at run start and is resolved to a concrete version before the run starts.

## Reproducibility
- At run start, write the exact template text to `runs/<id>/prompt.md`, and record `{ref, resolved_version,
  sha256, name}` in run_meta.json (keep the existing prompt hash field consistent with it).
- The run view and report.html (ticket 17) show the prompt name/version, with a "프롬프트 보기"
  disclosure. Compare view: when two selected runs used different prompts, show a "프롬프트 비교"
  button with a line diff (simple LCS line diff in JS, no library).

## Template variables
- Supported: `{db_host}` (as today) and `{reference_date}`. The golden data is fixed, including dates,
  so questions like "지난 달" need a fixed "today". `{reference_date}` comes from a new setting
  `defaults.reference_date` (YYYY-MM-DD, empty = not set). It is shown in Settings with the hint
  "데이터 기준일. 프롬프트에서 {reference_date}로 사용".
- Keep simple replacement, not `str.format`: literal braces in SQL examples must survive. Unknown
  `{name}` tokens are left as-is but flagged by the linter.
- `{difficulty}`, `{gold_sql}` or anything derived from the golden answer must never be offered. The
  linter rejects them on save.

## Linter (on save and in the editor, live)
Warnings unless marked as errors:
- **Error:** a forbidden variable (`{gold_sql}`, `{difficulty}`, `{answer}` …).
- **Golden leakage:** the prompt contains a golden question verbatim, or a gold SQL whose
  whitespace/case-normalized form appears in it, or a long (≥ 40 chars) normalized substring of
  one. Message: "골든셋 문항 N개가 프롬프트에 포함되어 있습니다 (id …). 평가 점수가 부풀려집니다."
  Saving still works, but the prompt gets a persistent "유출 의심" badge and runs using it carry
  `prompt_leakage_suspected: true` in run_meta and a mark in the ledger/compare. Check against the
  configured golden set at save time and at run start.
- An `llm_mcp` prompt that does not mention `submit_sql`: warn "submit_sql 호출 지시가 없습니다".
  Check how the system handles a missing submission today and say so in the warning.
- An `llm_only` prompt: warn if it does not say how to return the SQL (e.g. a ```sql block). Base
  this on what `sql_extract.py` accepts.
- An unknown `{name}`, an empty prompt, or more than 20 000 chars.
- An instruction to execute queries ("실행해", "run the query"): info only. The solver has no
  execution tool anyway.

## Web
- A new top tab "프롬프트" (or a section in Settings if the top bar gets crowded, your call; note it):
  - Left: the list, grouped 기본 / 내 프롬프트, with kind, latest version, a "유출 의심" badge, and
    the count of runs that used it.
  - Right: the editor. Name, kind and description fields. A monospace textarea with line numbers
    and the variables highlighted (overlay technique like ticket 18, or simpler). A char count and a
    rough token estimate (chars/3.5, labelled "약"). Live linter results under the editor. A
    "미리보기" pane rendering the template with a sample golden item's db_host and the reference date.
    A version selector with "이전 버전과 비교" (the same line diff). Save takes an optional
    version note.
  - Unsaved-changes guard like the other forms.
- New-run flow, model step (where the prompt is chosen today): a grouped select 기본 / 내 프롬프트,
  filtered by the selected system kind (llm_only vs llm_mcp). The version shows "최신 (vN)" and
  can be pinned to an older version. There is a preview disclosure and a leakage badge.
- Results compare/leaderboard: show "프롬프트 이름 vN" per run.

## CLI
- `nlb prompts list`, `nlb prompts show <ref>`, `nlb prompts export <ref> -o file.md`,
  `nlb prompts import file.md --name X --kind llm_mcp`, `nlb prompts lint <ref|file>`.

## Tests (fakes, temp dirs)
- Version append is immutable, and the sha256 matches. Archive vs purge with references.
- Ref resolution: built-in, `user:id`, `user:id@3`, unknown → ConfigError. `latest` is pinned at run
  start and `prompt.md` is written.
- Template rendering keeps literal braces, and `{reference_date}` with an empty setting is left as-is
  plus a lint warning.
- Linter: forbidden variables error, verbatim question leakage, normalized SQL leakage, the
  substring threshold, and the missing submit_sql warning.
- API round-trip, permissions 700/600, and that the run_meta prompt fields never include secrets.

Screenshots (sample data, light and dark) go in `docs/specs/prompts/`. Final message per AGENTS.md.
