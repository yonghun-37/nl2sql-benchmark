# Ticket 23 — Fixed golden dataset path in Settings

The user wants the program to always load the golden dataset from one specific path on their PC,
without editing YAML each time. Today the path comes only from YAML `dataset.path` (+ `field_map`).
Keep it simple.

## Do
- Settings store: a `dataset` block in `.nlb/settings.json`:
  `{path: "", field_map: {question, gold_sql, db_host, difficulty, id?}}`. Empty means "use YAML".
  The path may be absolute or contain `~` or `${VAR}`. It is resolved when used, never at save time.
- Precedence like ClickHouse (ticket 19): settings > YAML > none. Show the source next to each value
  ("설정", "YAML").
- **Always fresh:** every consumer (new run, evaluate, snapshot, golden editor, question presets,
  ch-check host list) reads the file from that path at the moment it is used. Use no in-memory copy
  across operations. If anything caches parsed items today, key the cache by (path, mtime, size) so a
  changed file is picked up.
- Settings UI: a "골든셋" section at the top of Settings:
  - Path text field with a hint "이 경로의 JSONL을 항상 사용합니다". Field-map inputs (5 small text
    fields, prefilled with the effective values).
  - "확인" button: load with the given path/field_map without saving. Show item count, difficulty
    counts, distinct db_host count, dataset hash (first 12 chars), file mtime, and the first 3 parse
    errors with line numbers, if any. Then "저장".
  - Saving a different path or hash than the active gold snapshot's shows the existing
    "골든셋 다름" warning near 정답 스냅샷.
- CLI: commands that take `--config` use the settings dataset when it is set. Add `nlb dataset show`
  to print the effective path, its source, the counts and the hash. Let `nlb serve` run without
  `--config` when settings provide the dataset and ClickHouse. If a required piece is missing, give a
  clear error saying which one and where to set it.
- Missing file or unreadable path → a clear Korean error in the UI ("골든셋 파일을 찾을 수 없습니다: <path>")
  and the new-run flow is blocked with a link to Settings. Never crash the server.
- README: the setup section shows setting the path in the UI as the primary way.

## Tests (temp files)
- Precedence, `~`/`${VAR}` resolution at use time, and a changed file picked up without a restart.
- "확인" does not persist. The missing-file error. Field-map errors with line numbers.
- `nlb dataset show` output, and `nlb serve` arg handling without `--config`.

Final message per AGENTS.md.
