# Ticket 22 — Delete selected runs from the sidebar

The sidebar run list already has checkboxes and a "선택한 실행 비교" button. Add deletion there.
Keep it simple and reuse `DELETE /api/runs/{run_id}` from ticket 21. No new backend route.

## Do
- Under "선택한 실행 비교", add a "선택한 실행 삭제" button. Use the same secondary button style, with
  the grader-red text treatment the existing destructive buttons use.
- It is disabled when nothing is checked. When N ≥ 1 runs are checked, it is enabled and reads
  "선택한 실행 삭제 (N)". Checked runs that are queued or running don't count. If only those are
  checked, the button stays disabled, and its title explains "진행 중인 실행은 삭제할 수 없습니다".
- On click, one native `confirm()`: "실행 기록 N개를 삭제할까요? runs/.trash로 옮겨집니다." Then call
  DELETE for each run sequentially. Afterwards refresh the list, clear the selection, and if the
  currently open run was deleted, navigate as ticket 21 does.
- If some deletions fail (e.g. 409), keep those runs, and show one short inline message under the
  buttons: "N개 삭제, M개 실패 (진행 중)". Use no extra dialogs.
- The existing compare button behaviour is unchanged.

## Tests
- The existing web tests still pass. Add a backend test only if any backend change was needed.
  Verify the UI in Chromium with demo runs (light and dark screenshot of the sidebar with 2 checked)
  in `docs/specs/delete-runs/`.

Final message per AGENTS.md.
