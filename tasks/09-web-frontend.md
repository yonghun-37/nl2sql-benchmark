# 09 — Web frontend ("채점 답안지")

Scope: DESIGN.md §12.3, against the API from ticket 08. Follow the visual spec exactly: tokens, typography, layout wireframe, the single motion moment, copy principles, quality bar. Do not add cards/shadows/gradients, green success colors, all-caps labels, or entrance animations.

- Files: `nl2sql_bench/web/static/{index.html, app.css, app.js, fonts/}`. Vanilla ES modules, no build step, no external requests. Hash-based routing: `#/new`, `#/run/<id>`, `#/compare?runs=a,b`.
- Fonts: download IBM Plex Sans KR (400/500/600) and IBM Plex Mono (400/500) woff2 + OFL license into `fonts/`; subset is fine if size > 2MB total. Fallback stack: system Korean sans.
- Left rail: run history with status (running shows %), checkboxes to pick runs → "선택한 실행 비교". Empty state copy per §12.3.
- New run: form from `/api/setup`; validation messages inline; "평가 시작" → navigates to `#/run/<id>`.
- Run view: answer-sheet grid grouped by difficulty (config order), bubbles: pending ◌ (dashed rule), generated ◐ (rule-soft fill), correct ○ (grader red circle drawn with stroke animation), wrong ╱ (grader red slash), error/no_sql (muted grey dashed with ×). Live via EventSource; counters line; 취소 / 다시 채점 buttons depending on state. Bubble click → detail panel.
- Compare view: leaderboard (Benchmark Index large in Plex Mono), difficulty bars (inline SVG), mismatch distribution, answer-sheet matrix (rows questions, columns runs) with filters and virtual scroll/pagination, detail panel (gold vs pred SQL side by side with simple token diff highlight, reason, row counts, tool-call timeline), XLSX/CSV export buttons.
- Accessibility: keyboard navigation in grid (arrow keys), visible focus, aria-labels on bubbles, reduced motion, AA contrast, ≤1024px collapses left rail.
- Verify with headless Chromium screenshots of `#/new`, a running run (fake), and `#/compare` at 1440px and 390px wide; save them under `docs/specs/web-ui/` and mention them in Notes. Tests: static files have no http(s) asset URLs; app serves index and assets.

## Fix from review of 08 (backend, do first)
- Web evaluate currently scores one question at a time. Restore `concurrency`-bounded parallel scoring (same as CLI); for cancellation, stop submitting new items once cancel is requested and let in-flight ones finish. Keep per-item progress events. Add a test.
