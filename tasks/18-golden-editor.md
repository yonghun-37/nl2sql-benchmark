# Ticket 18 — Golden set browser and editor (web)

The user wants to see the registered golden dataset (JSONL on the company PC) in an editor-like
screen, and fix items there. The dataset is the ground truth for every score, so editing must be
safe and traceable. Update DESIGN.md §12/§13 and README.

## Screen: a new top tab "골든셋"

Layout: two panes, like a code editor. The visual language stays the same (answer-sheet tokens,
no cards/shadows, works in light and dark from ticket 15).

**Left: item list**
- Columns: id, difficulty, db_host, question (one line, ellipsis).
- Search box (id/question/SQL substring), difficulty and db_host filters, count "N / total".
- Badges from the active gold snapshot and from runs, with text, not colour only:
  "스냅샷 없음", "결과 0행", "불안정", "now() 사용", "모든 모델 오답" (wrong in every run that scored it),
  and "수정됨" (changed since the snapshot).
- Keyboard: ↑/↓ moves, Enter opens, `/` focuses search.

**Right: item detail**
- Question (textarea), difficulty (select from the configured difficulties), db_host (text), and
  any extra fields from the JSONL shown read-only as key/value.
- Gold SQL in a code editor area: monospace (IBM Plex Mono), line numbers, and SQL syntax
  highlighting (keywords, strings, numbers, comments, functions) done with a small hand-written
  tokenizer. No external libraries, no CDN. Use a transparent textarea over a highlighted `<pre>`
  so editing stays native. Tab inserts 2 spaces. A "정렬" button formats with sqlglot
  (`dialect="clickhouse"`) through the backend.
- "결과" panel: the snapshot result preview (columns + up to 20 rows) with row count, executed time
  and snapshot id. If no snapshot exists, show "실행해 보기".
- "실행해 보기" runs the edited SQL through the existing readonly executor + guard (single
  SELECT/WITH, readonly=1, limits) and shows the preview, row count, time, and an order-sensitivity
  note (ORDER BY present or not). It also runs the nondeterminism double-execution check and the
  volatile-function lint from the snapshot code, and shows their warnings.
- "이 문항 기록": per run that scored this item: system, date, ○/╱/×/–, predicted SQL (collapsed).

## Editing and saving

- Edit fields in place. A dirty marker (●) appears on the item and the tab. Leaving with unsaved
  changes asks for confirmation.
- "저장" validates and then writes the JSONL:
  - The SQL must pass the guard and parse with sqlglot (ClickHouse dialect). Execution is
    encouraged but not required. If it was not executed after the last edit, the save dialog says
    "실행 확인 안 됨" and asks again.
  - Write back using the **original field names** from `field_map`, keep unknown fields, key order
    and other lines byte-for-byte unchanged. Keep the file's encoding and newline style.
  - Before the first write of a session, copy the file to `<file>.bak-<YYYYMMDD-HHMMSS>`. Keep the
    last 10 backups.
  - Atomic write (temp file + rename) with the file lock from `pipeline/locking.py`. If the file
    changed on disk since it was loaded (mtime + hash), refuse with "파일이 다른 곳에서 바뀌었습니다.
    다시 불러오세요."
  - Append an audit line to `.nlb/golden-edits.jsonl`: time, dataset path, item id, changed field
    names, old and new dataset hash, and old/new SQL for the SQL field. These are the user's own
    golden data on their own PC, kept beside the settings, outside the repo.
- Add item and delete item: add creates a new id (user-entered, must be unique). Delete asks for
  confirmation and is recorded in the audit log.
- After a save, the dataset hash changes. Show a banner: "골든셋이 바뀌었습니다. 정답 스냅샷을 다시
  만들어야 이 문항이 스냅샷으로 채점됩니다" with a button that runs the existing snapshot job for the
  changed items only, if the snapshot code supports partial refresh. If it does not, add
  `refresh(ids)` that re-executes only those ids and writes a new snapshot version.
- Runs record the dataset hash already. The compare view and the 기록 tab (ticket 17) flag runs with
  a different dataset hash. Do not rescore old runs automatically.

## Backend
- `GET /api/golden` (items with badges, paged or all; a few thousand items must stay fast),
  `GET /api/golden/{id}`, `PUT /api/golden/{id}`, `POST /api/golden` (add), `DELETE /api/golden/{id}`,
  `POST /api/golden/run-sql`, `POST /api/golden/format`, `GET /api/golden/{id}/history`.
- POSTs/PUTs/DELETEs keep the existing `X-NLB: 1` + localhost Host checks.
- The dataset path comes from the configured `dataset.path`. The editor never edits any other file.
- `field_map` errors (e.g. a field missing) show which line and field, and the editor opens
  read-only for that file until fixed.

## Tests (fakes only, temp files)
- Save preserves other lines byte-for-byte, unknown fields, original field names and key order.
- Backup creation and rotation; atomic write; refusal when the file changed on disk.
- Guard/parse validation errors; add with a duplicate id → error; delete with audit.
- The audit log never contains settings secrets.
- run-sql uses the readonly executor fake and returns warnings.
- The highlighter tokenizer is JS, so keep its logic small. A Python test can at least check that the
  static file is served. Verify the highlighting visually with screenshots.

Screenshots (sample data only) in light and dark go in `docs/specs/golden-editor/`: the list with
badges, an item with highlighted SQL and its result preview, the dirty state, and the save dialog.
Final message per AGENTS.md.
