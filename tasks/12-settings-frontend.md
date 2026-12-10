# 12 — Frontend: settings screens + new evaluation flow

Scope: DESIGN.md §13.3–13.5 UI, using ticket 11 APIs. Keep the §12.3 visual language (answer-sheet direction, tokens, fonts, no cards/shadows/gradients, no all-caps, sentence-case Korean copy, actions named by what they do).

- Navigation: add **설정** tab (#/settings) with two sections: "OpenAI 호환 연결", "MCP 서버". List rows with name, URL, enabled toggle, status from last verify (✓ 모델 23개 / 오류 메시지). Add/edit in an inline form (not modal). Secret fields show "저장됨" placeholder; empty keeps existing; hint "${ENV_NAME}으로 환경변수를 참조할 수 있습니다". **연결 확인** button with inline result. MCP server rows expand to tool list with checkboxes for default tools; blocked tools disabled with reason text.
- New evaluation (#/new) as 4 numbered steps (it is a sequence) per §13.4: model picker (searchable, grouped by connection, keyboard operable combobox with aria), params (advanced collapsed), prompt select + preview; MCP servers with expandable tool checkboxes and explicit "MCP 없이 (LLM 단독)" state; question step per §13.5 (preset list as radio rows with name + description + count, quick-select buttons, difficulty/host filter chips, live resolved summary "선택 N문항 · easy a / medium b / hard c" + first 10 preview, "프리셋으로 저장"); confirm step with editable run name and summary → **평가 시작**.
- Empty states: no connection → "모델 연결이 없습니다. 설정에서 OpenAI 호환 연결을 추가하세요." with link button "연결 추가".
- Run view: **이 설정으로 다시 실행** → #/new prefilled from `/api/runs/{id}/spec`, with warnings for missing connection/tools.
- Compare view: from the matrix, select questions (checkbox column) → **이 문항으로 새 평가**; show question-set mismatch warning banner text (no colored box — use a `--grader` left rule).
- Screenshots (1440 and 390) of #/settings (with a verified connection and an expanded MCP server), #/new (all 4 steps filled), saved to docs/specs/web-settings/. Tests: static has no external URLs; existing web tests pass.
