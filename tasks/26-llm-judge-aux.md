# 26 — Optional LLM judge as an auxiliary metric (official EX unchanged)

Default **off**. EX stays the official score. The judge only looks at items that were executed successfully on both
sides but whose results differ (`ex == False` and the mismatch is a result mismatch, not an error, timeout, no_sql,
policy block or gold error). It proposes "semantically correct anyway" candidates; a human confirms.

## A. Configuration

- Settings → new section "LLM 판정 (보조)": judge model (pick from the model registry), `preview_rows` (default 10),
  `max_items` per run (default 200), on/off default for new runs.
- Only models marked as internal-gateway may be chosen: add a boolean `internal` to model registry entries (default
  false, editable in the model settings). The picker lists only `internal: true` models and explains why
  ("결과 데이터 일부가 판정 모델로 전달됩니다").
- Warn (not block) when the judge model equals the run's solver model.

## B. Judge call

New `nl2sql_bench/scoring/judge.py`:
- Input per item: question, reference date variable if any, gold SQL, predicted SQL, the mismatch reason the
  comparator already produced, and for each side column names/types + first `preview_rows` rows + total row count.
  Values truncated to 200 chars.
- Fixed prompt template stored in code with a version string (`judge_prompt_version`); temperature 0.
- Required output: JSON `{"verdict": "equivalent" | "different" | "unclear", "reason": "<한국어 한두 문장>"}`.
  Parse failures → `unclear` with `reason = "판정 응답 파싱 실패"`. One retry on transport error only.
- Results stored in `judge.jsonl` in the run dir: id, verdict, reason, judge model, prompt version, latency, tokens.
- Runs after evaluation, as a separate step: run view button "LLM 판정 실행" (and auto when the run option is on),
  CLI `nlb judge RUN_DIR [--model ID] [--limit N]`. Re-running replaces judge.jsonl. Cancelable like other jobs.

## C. Human review

- Run view: new filter "LLM 판정: 같은 답" and per-item panel showing verdict + reason with two buttons
  "정답 인정" / "오답 유지". Decisions stored in `review.jsonl` in the run dir (id, decision, timestamp, judge
  verdict at the time). Reviewer can change a decision.
- No change to `ex` in results.

## D. Metrics and reports

- `EX` (official, unchanged)
- `EX (LLM 판정 반영)`: counts as correct the items with verdict `equivalent`. Labelled 보조.
- `EX (검토 반영)`: counts as correct the items a human marked 정답 인정. Labelled 보조.
- Judge–human agreement over reviewed items: count and % agreement, shown when ≥ 1 review.
- Show these in the run view metric area beneath the official score (smaller, muted, with the 보조 label), in
  report.md/html, and in the ledger CSV as extra columns. Leaderboard / compare ranking keeps using official EX;
  compare view may show the 보조 columns, clearly labelled.
- Judge cost: tokens and call count in the efficiency block.

## Tests (fakes only)

- Item selection: only result mismatches are judged; errors/no_sql/gold errors/blocked are skipped.
- Fake LLM returning valid JSON, invalid JSON, and fenced JSON; parse rules.
- Metric arithmetic for the three EX numbers and agreement.
- Model picker rejects non-internal models at the API level.

## Done when

`.venv/bin/pytest -q` passes. Screenshots in `docs/specs/llm-judge/`: settings section, run view with 보조 metrics,
an item with the judge verdict and review buttons.
