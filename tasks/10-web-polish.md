# 10 — Web UI polish (from design review of 09)

Reviewed screenshots of #/new, #/run/<id>, #/compare at 1440 and 390. Fix:
1. Answer-sheet matrix (compare view): alternating rows use full `--rule-soft` fill, which is too loud and competes with the red marks. Use no zebra fill; separate rows with a 1px `--rule` line at ~50% opacity. Keep `--rule-soft` only for the hovered/selected row (selected row also gets a 2px `--grader` left edge). Same for the difficulty rows in the run view.
2. Error vs no-SQL must look different (legend currently shows the same icon for 오류 and 미제출). Error: grey dashed circle with ×. No SQL: grey dashed empty circle with a short horizontal dash. Same in the run view legend (currently "오류·미제출" merged — split it).
3. Run view bubbles are the signature element but render small (~24px). Make them 32px with 10px gaps, marks drawn at 1.75px stroke; keep the keyboard focus ring outside the bubble.
4. Latency cells: show integers with thousands separators ("4,092 ms"), no decimals. Tokens: integers too.
5. Mobile (≤480px) leaderboard: the header row has a large empty gap above the column labels. Fix the header height; keep horizontal scroll but make the system column sticky.
6. Run view: the status at top right ("완료") is a lone pink bar + word. Put the status inline under the title with the run's model and start time, e.g. "완료 · gpt-x · 12월 10일 09:03 시작".

Re-take the 6 screenshots in docs/specs/web-ui/ after the fixes. Run the full test suite.
