# Ticket 21 — Delete runs (keep it simple)

The user wants to delete runs from the web UI. Keep it minimal. No new settings, no undo UI, no
bulk-delete framework.

## Do
- `DELETE /api/runs/{run_id}` (same `X-NLB: 1` and localhost checks as other mutations, same path-safe
  run_id resolution as the existing run routes).
  - 409 if the run has an active or queued job.
  - Otherwise move `runs/<id>/` to `runs/.trash/<id>-<YYYYMMDD-HHMMSS>/` (a rename, so it is instant and
    recoverable by hand). Nothing else is touched.
- Run listing, compare and the 기록 (ledger) view skip runs whose directory no longer exists, and they
  ignore `runs/.trash`. Do not rewrite `ledger.jsonl`.
- UI: a "삭제" button in the run view header, next to 보고서/요약 복사. A native `confirm()`:
  "‘<run name>’ 실행 기록을 삭제할까요? runs/.trash로 옮겨집니다." On success, remove it from the
  sidebar and go to the runs list or the next run. Disable it while the run is active.
- README: one line saying deleted runs go to `runs/.trash/` and can be restored by moving the folder
  back, or removed for good by deleting that folder.

## Tests
- Delete moves the dir, and the list no longer shows it. An active job → 409. Traversal → 404.
  A missing header → 403. The ledger view skips deleted runs.

Final message per AGENTS.md.

## Also (small review fix from ticket 18)
The SQL highlighter in `app.css` (`.sql-keyword/.sql-string/.sql-number/.sql-function`) uses literal
`light-dark()` colours, including green for strings. Both break the design rules: colours must go
through tokens, and there is no green. Replace them with tokens defined in both themes:
`--sql-keyword` (ink-based, bold weight 600 instead of a hue), `--sql-string` (the grader red at
reduced strength, e.g. `color-mix(in srgb, var(--grader) 75%, var(--ink))`), `--sql-number` and
`--sql-function` (a muted ink tone), and comments in `--muted`. Keep ≥ 4.5:1 contrast on `--paper` in
both themes and state the ratios in the final message.
