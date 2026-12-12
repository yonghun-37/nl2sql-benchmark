# 24 — Paired run comparison, MCP leakage scan, stable item IDs, serve bootstrap

Source: `docs/research/nl2sql-eval-feature-survey.md` (§1 통계 MUST, §4.2–4.3, §5 첫 항목, §1 문항 ID MUST).
Keep it small. No new dependencies. UI copy in Korean, matching existing screens and DESIGN.md tokens.

## A. `nlb serve` always starts

Today `_serve` in `nl2sql_bench/cli.py` refuses to start without `--config` when settings have no dataset path or
no ClickHouse profile. This is a chicken-and-egg problem: those values are set in the web UI.

- Remove both refusals. `nlb serve` with no `--config` and an empty `.nlb/settings.json` must start.
- Every endpoint that needs the dataset already raises `DatasetUnavailable`; make sure it maps to a clear 4xx JSON
  error (not 500) and that `/api/setup`, run list, settings, prompts and golden-path screens still load.
- In the UI, when the dataset path or ClickHouse profile is missing, show one notice at the top of the main view:
  "골든셋 경로가 설정되지 않았습니다 → 설정" / "ClickHouse 연결 정보가 없습니다 → 설정", linking to the settings
  section. Disable "실행 시작" while the dataset path is missing (tooltip explains why).
- Test: `create_app(None, tmp_runs, settings_path=empty)` → `/api/setup` returns 200 with a `missing` list.

## B. Paired comparison between two runs

New module `nl2sql_bench/scoring/paired.py` (pure functions, no I/O):

```python
@dataclass
class PairedResult:
    n: int                 # items scored in both runs (is_scored on both sides), aligned by question_key
    both: int; a_only: int; b_only: int; neither: int
    ex_a: float; ex_b: float
    delta: float           # (a_only - b_only) / n, A minus B
    mcnemar_p: float | None  # exact two-sided binomial test on a_only vs b_only; None if a_only+b_only == 0
    ci_low: float | None; ci_high: float | None  # paired bootstrap 95% CI of delta
    a_only_ids: list[str]; b_only_ids: list[str]
    excluded: int          # aligned items not scored on at least one side (gold error etc.)
    by_difficulty: dict[str, "PairedResult-like dict without id lists"]
```

- Exact McNemar: `p = min(1, 2 * sum_{k=0..min(b,c)} C(b+c,k) / 2^(b+c))`. Use `math.comb`; no scipy.
- Bootstrap: 10 000 resamples of aligned items with replacement, `random.Random(seed)` with fixed default seed 0,
  2.5/97.5 percentiles. If n == 0, all stats None. Must run under ~1 s for n=1000 (plain Python with
  precomputed per-item diff in {-1,0,1} is fine).
- Unit tests: the research example (n=300, b=21, c=9) gives delta 0.040 and p ≈ 0.043 (abs tol 0.001);
  b=c=0 → p None; bootstrap is deterministic with the seed; CI contains delta.

Wiring:
- `compare_runs` (web/runs.py): when exactly 2 runs are compared, add `paired` (the dict form). With >2 runs, add
  `paired_vs_first`: one entry per other run, against the first selected run as baseline.
- Compare view: a "짝 비교" block above the matrix: `A만 정답 b · B만 정답 c · 둘 다 · 둘 다 오답`, `ΔEX +4.0%p
  (95% 구간 +0.8 ~ +7.2)`, `McNemar p = 0.043`, `n`, and excluded count. Add a matrix filter "A만 정답 / B만 정답"
  that shows just the flip items. When `n < 30` or `b + c < 10`, show a muted note "표본이 작아 차이를 단정하기
  어렵습니다".
- CLI: `nlb compare RUN_A RUN_B [--seed N] [--json]` prints the same numbers and the two flip ID lists.
- Markdown export of the compare (if the compare view already has copy/export) includes the paired block.

## C. Gold leakage scan over stored MCP tool responses

The solver must not see gold SQL through the catalog (saved queries, lineage, descriptions).

New `nl2sql_bench/leakage.py`:
- `normalize_sql(s)`: lowercase, strip comments, collapse all whitespace to one space, drop trailing `;`, remove
  backtick/double-quote identifier quoting.
- `scan_run(run_dir, items) -> list[LeakHit]`: read every `traces/*.json`, take the text of every tool-result
  message (role `tool`), normalize it, and check whether the normalized gold SQL of **any** golden item (not only the
  item being solved) occurs as a substring. Ignore gold SQL whose normalized length < 40 (too generic). `LeakHit` =
  `{trace_item_id, gold_item_id, tool_name, snippet}` where snippet is ≤ 160 chars around the match.
- Note in output whether traces were truncated (`trace.max_chars`), since truncation can hide hits.

Wiring:
- Run it automatically at the end of evaluation; store `leakage: {checked_traces, hits, truncated_traces}` in the run
  summary, and the hit list in `leakage.json` in the run dir. Runs without MCP: `checked_traces = 0`, no warning.
- Run view: if hits > 0, a warning banner (grader colour token, same style as existing warnings): "MCP 응답에서
  골든셋 정답 SQL이 발견됐습니다 (문항 N개). 점수가 부풀려졌을 수 있습니다." with an expandable list.
- `report.md` / `report.html`: one line under the run metadata with the same information.
- CLI: `nlb leak-scan RUN_DIR [--config ...]` for existing runs.
- Unit tests with a fake trace containing a tool response that embeds a gold SQL with different whitespace/case,
  a short gold SQL that must be ignored, and a non-tool message containing gold SQL that must be ignored.

## D. Stable item IDs

IDs that fall back to line numbers (`q0001`, dataset.py) shift when a line is inserted or deleted, which breaks
cross-run comparison.

- `dataset_summary` / `/api/settings/dataset` preview / `nlb dataset show`: report how many items have no explicit
  `id` field. If > 0, show a warning "ID가 없는 문항 N개: 줄 번호로 ID를 만들고 있어 줄을 추가·삭제하면 다른 실행과
  비교가 어긋납니다." with a button "ID 고정".
- "ID 고정" (and CLI `nlb dataset pin-ids`): rewrite the JSONL so each line without an id gets the id it currently
  has (`q{line:04d}`), using the existing golden editor write path (backup + audit log + atomic write + conflict check
  by hash). Lines are otherwise byte-preserved where possible (re-serialize only lines that change). Must be idempotent.
- Compare view: when two runs share an id but `question_key` differs (question text or host changed), they are
  already kept apart; add a count "ID는 같지만 문항이 바뀐 항목 N개" to the existing question-set mismatch notice.
- Tests: pin-ids on a file with mixed explicit/implicit ids; second run is a no-op; backup and audit entry written.

## Out of scope

Repeat runs, tag slices, cost per answer, per-item scoring rules. Do not change EX scoring.

## Done when

- `.venv/bin/pytest -q` passes.
- Screenshots in `docs/specs/paired-compare/`: compare view with paired block (synthetic runs), run view with a
  leakage banner, settings golden section with the missing-ID warning, and the main view started with empty settings.
