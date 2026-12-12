import {$, button, count, element, errorText, get, option, post, request, showMessage} from "./ui.js";
import {settingsView} from "./settings-view.js";
import {promptsView} from "./prompts-view.js";
import {goldenView} from "./golden-view.js";
import {leakageBadge, promptLabel, renderPromptDiff} from "./prompt-diff.js";
import {newView} from "./new-view.js";

const main = $("main");
const history = $("history");
const detail = $("detail");
const narrow = matchMedia("(max-width: 1024px)");
const active = (status) => status === "queued" || status === "running";
const canCompare = (run) => run.metrics !== null && run.metrics !== undefined;
const canDelete = (run) => !active(run.job_status);
const score = new Intl.NumberFormat("ko-KR", {minimumFractionDigits: 1, maximumFractionDigits: 1});
const runTime = new Intl.DateTimeFormat("ko-KR", {
  month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit", hourCycle: "h23",
});
const runStartTime = new Intl.DateTimeFormat("ko-KR", {
  month: "long", day: "numeric", hour: "2-digit", minute: "2-digit", hourCycle: "h23",
});
const svgNS = "http://www.w3.org/2000/svg";
const pageSize = 40;
const statusNames = {
  queued: "대기 중", running: "진행 중", done: "완료", failed: "실패",
  cancelled: "취소됨", interrupted: "중단됨",
};
const markNames = {
  pending: "대기", generated: "생성됨·채점 대기", correct: "정답", wrong: "오답",
  error: "오류", missing: "미제출",
};
const reasons = {
  values: "값 불일치", row_count: "행 수 불일치", column_count: "열 수 불일치",
  order: "행 순서 불일치", pred_error: "예측 SQL 실행 오류", gold_error: "정답 SQL 실행 오류",
  gold_missing: "스냅샷 정답 없음", timeout: "시간 초과", no_sql: "SQL 미제출", generation: "SQL 생성 오류",
};
const markPaths = {
  correct: "M15 4.5C20.5 4.4 22 9.5 20.4 14.6C19.1 19.4 13.5 21.3 8.9 19.9C4.7 18.7 3 14.6 4.5 10.6C6 6.3 10.7 4.1 15 4.5Z",
  wrong: "M6 19.5L18.8 4.3",
  error: "M8 8l8 8m0-8l-8 8",
  missing: "M8 12h8",
  generated: "M12 5a7 7 0 0 0 0 14z",
};
const themeChoices = [
  {value: "system", label: "시스템", icon: "M4 4h16a2 2 0 0 1 2 2v10a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2ZM7 22h10m-5-4v4"},
  {value: "light", label: "라이트", icon: "M16 12a4 4 0 1 1-8 0 4 4 0 0 1 8 0ZM12 2v2m0 16v2M2 12h2m16 0h2M5 5l1.5 1.5m11 11L19 19M5 19l1.5-1.5m11-11L19 5"},
  {value: "dark", label: "다크", icon: "M20.8 14.8A9 9 0 0 1 9.2 3.2 9 9 0 1 0 20.8 14.8Z"},
];

let runs = [];
let runSignature;
let runListVersion = 0;
let selected = new Set();
let deletingRuns = false;
let routeController;
let currentDetail;
let openRunID;
let liveRun;
let routeGuard;
let lastRoute = location.hash;

function enableThemeToggle() {
  const root = document.documentElement;
  const button = $("theme-toggle");
  const icon = button.querySelector("path");
  let index = Math.max(0, themeChoices.findIndex(({value}) => value === root.dataset.theme));
  const sync = () => {
    const {value, label, icon: path} = themeChoices[index];
    root.dataset.theme = value;
    button.title = `테마 · ${label}`;
    button.setAttribute("aria-label", button.title);
    icon.setAttribute("d", path);
  };
  button.addEventListener("click", () => {
    index = (index + 1) % themeChoices.length;
    sync();
    try { localStorage.setItem("nlb-theme", root.dataset.theme); } catch {}
  });
  sync();
}

function svgElement(tag, attributes) {
  const node = document.createElementNS(svgNS, tag);
  for (const [name, value] of Object.entries(attributes)) node.setAttribute(name, value);
  return node;
}

function indexScore(value) {
  return Number.isFinite(value) ? score.format(value) : "–";
}

function percentage(value) {
  return Number.isFinite(value) ? `${score.format(value * 100)}%` : "–";
}

function runURL(id) {
  return `/api/runs/${encodeURIComponent(id)}`;
}

function execBadge() {
  return element("span", "track-badge", "실행 허용");
}

function runHash(id) {
  return `#/run/${encodeURIComponent(id)}`;
}

function compareHash(ids) {
  return ids.length ? `#/compare?runs=${ids.map(encodeURIComponent).join(",")}` : "#/compare";
}

function resultsURL(path, ids, params = {}) {
  return `/api/${path}?${new URLSearchParams({runs: ids.join(","), ...params})}`;
}

function useTemplate(id) {
  main.replaceChildren($(id).content.cloneNode(true));
}

function showPageMessage(title, message, failed = false) {
  const heading = element("h1", "", title);
  const header = element("header", "page-heading");
  header.append(heading);
  const body = element("p", failed ? "message error" : "muted", message);
  body.setAttribute("role", failed ? "alert" : "status");
  main.replaceChildren(header, body);
}

async function refreshSetupNotices(signal) {
  try {
    const {missing} = await get("/api/setup?status_only=true", signal);
    if (signal.aborted) return;
    const notices = $("setup-notices");
    const messages = [
      ["dataset_path", "골든셋 경로가 설정되지 않았습니다", "dataset"],
      ["clickhouse", "ClickHouse 연결 정보가 없습니다", "clickhouse"],
    ];
    notices.replaceChildren(...messages.filter(([key]) => missing.includes(key)).map(([, text, section]) => {
      const line = element("p", "", `${text} → `);
      const link = element("a", "", "설정");
      link.href = `#/settings?section=${section}`;
      link.setAttribute("aria-label", `${section === "dataset" ? "골든셋" : "ClickHouse"} 설정`);
      line.append(link);
      return line;
    }));
    notices.hidden = !notices.childElementCount;
  } catch {
    // Each view reports its own loading error.
  }
}

function progressLabel(job, progress) {
  if (job.job_status !== "running") return statusNames[job.job_status] || job.job_status;
  if (progress?.phase === "judge" || (job.phase === "judge" && !progress)) {
    return progress?.total ? `LLM 판정 ${count(progress.done)}/${count(progress.total)}` : "LLM 판정 중";
  }
  if (!progress?.total) return "진행 중 0%";
  const phase = progress.phase === "evaluate" ? "채점 중" : "생성 중";
  return `${phase} ${Math.round(100 * progress.done / progress.total)}%`;
}

function selectedRunIDs(eligible) {
  const available = new Set(runs.filter(eligible).map((run) => run.run_id));
  return [...selected].filter((id) => available.has(id));
}

function renderHistoryActions() {
  $("compare-selected").disabled = !selectedRunIDs(canCompare).length;
  const remove = $("delete-selected");
  const total = selectedRunIDs(canDelete).length;
  remove.disabled = deletingRuns || !total;
  remove.textContent = total ? `선택한 실행 삭제 (${count(total)})` : "선택한 실행 삭제";
  remove.title = selected.size && !total ? "진행 중인 실행은 삭제할 수 없습니다" : "";
}

function renderHistory() {
  const list = $("run-list");
  const focused = document.activeElement;
  const focusRun = focused.closest("li")?.dataset.run;
  const items = document.createDocumentFragment();
  let restoreFocus;
  for (const run of runs) {
    const item = element("li");
    item.dataset.run = run.run_id;
    const name = run.system || run.run_id;
    const check = element("input");
    check.type = "checkbox";
    check.checked = selected.has(run.run_id);
    check.setAttribute("aria-label", `${name} (${run.run_id}) 실행 선택`);
    check.addEventListener("change", () => {
      if (check.checked) selected.add(run.run_id);
      else selected.delete(run.run_id);
      renderHistoryActions();
    });
    const label = element("label");
    label.append(check);
    const link = element("a");
    link.href = runHash(run.run_id);
    if (location.hash === link.hash) link.setAttribute("aria-current", "page");
    const meta = element("span", "run-meta muted");
    if (Number.isFinite(run.metrics?.benchmark_index)) {
      meta.append(element("span", "num", indexScore(run.metrics.benchmark_index)), " · ");
    }
    const status = liveRun?.id === run.run_id ? liveRun.text : progressLabel(run, run.progress);
    meta.append(element("span", "run-progress", status));
    if (run.track === "exec") meta.append(" ", execBadge());
    link.append(element("span", "run-name", name), meta);
    const timestamp = run.started_at || run.queued_at;
    if (Number.isFinite(Date.parse(timestamp))) {
      const time = element("time", "muted", runTime.format(new Date(timestamp)));
      time.dateTime = timestamp;
      link.append(time);
    }
    if (run.system && run.run_id !== run.system) link.title = run.run_id;
    item.append(label, link);
    items.append(item);
    if (focusRun === run.run_id) restoreFocus = focused.matches("input") ? check : link;
  }
  list.replaceChildren(items);
  restoreFocus?.focus({preventScroll: true});
  renderHistoryActions();
}

async function refreshRuns() {
  const version = runListVersion;
  try {
    const updated = await get("/api/runs");
    if (version !== runListVersion) return;
    const signature = JSON.stringify(updated);
    if (signature !== runSignature) {
      runSignature = signature;
      runs = updated;
      const available = new Set(runs.map((run) => run.run_id));
      selected = new Set([...selected].filter((id) => available.has(id)));
      renderHistory();
    }
    showMessage($("history-message"), runs.length ? "" : "아직 실행 기록이 없습니다. 왼쪽 위에서 첫 평가를 시작하세요.");
  } catch (error) {
    if (version === runListVersion) showMessage($("history-message"), errorText(error, "서버가 실행 중인지 확인하세요."));
  }
}

function removeRunsFromHistory(deleted) {
  runListVersion += 1;
  runSignature = undefined;
  runs = runs.filter((run) => !deleted.has(run.run_id));
  for (const id of deleted) selected.delete(id);
  renderHistory();
}

function openNextRun() {
  location.replace(runs.length ? runHash(runs[0].run_id) : "#/ledger");
}

function reasonFor(cell) {
  if (cell?.mismatch_reason) return cell.mismatch_reason;
  if (cell?.status === "no_sql") return "no_sql";
  if (cell?.status === "timeout") return "timeout";
  if (cell?.status === "error") return "generation";
  return null;
}

function markFor(cell, fallback = "missing") {
  if (!cell) return fallback;
  const reason = reasonFor(cell);
  if (reason === "no_sql") return "missing";
  if (["gold_error", "gold_missing", "pred_error", "timeout", "generation"].includes(reason)) return "error";
  if (cell.ex === true) return "correct";
  if (cell.ex === false) return "wrong";
  if (cell.status === "ok" && fallback === "pending") return "generated";
  return fallback;
}

function glyph(mark, draw = false) {
  const node = element("span", draw ? "glyph draw" : "glyph");
  node.dataset.mark = mark;
  node.setAttribute("aria-hidden", "true");
  if (markPaths[mark]) {
    const svg = svgElement("svg", {viewBox: "0 0 24 24"});
    svg.append(svgElement("path", {d: markPaths[mark], pathLength: "1"}));
    node.append(svg);
  }
  return node;
}

function renderLegend(node, marks) {
  for (const mark of marks) {
    const item = element("li");
    item.append(glyph(mark), markNames[mark]);
    node.append(item);
  }
}

function verdict(mark, reason) {
  return [markNames[mark], reasons[reason] || reason].filter(Boolean).join(", ");
}

function setBubble(button, id, mark, reason, runLabel, draw) {
  button.replaceChildren(glyph(mark, draw));
  const label = [id, verdict(mark, reason), runLabel].filter(Boolean).join(" ");
  button.setAttribute("aria-label", label);
  button.title = label;
}

function bubble(id, mark, reason, open, runLabel) {
  const button = element("button", "bubble");
  button.type = "button";
  button.tabIndex = -1;
  setBubble(button, id, mark, reason, runLabel, false);
  button.addEventListener("click", () => open(button));
  return button;
}

function keyboardGrid(grid, rows) {
  const first = grid.querySelector(".bubble:not([hidden])");
  if (!first) return () => {};
  let current = first;
  current.tabIndex = 0;
  function select(button) {
    current.tabIndex = -1;
    button.tabIndex = 0;
    current = button;
  }
  function focus(event) {
    if (event.target.matches(".bubble")) select(event.target);
  }
  function keydown(event) {
    if (!event.target.matches(".bubble")
        || !["ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown", "Home", "End"].includes(event.key)) return;
    event.preventDefault();
    const matrix = rows();
    const row = matrix.findIndex((buttons) => buttons.includes(event.target));
    const column = matrix[row].indexOf(event.target);
    const above = matrix[row - 1];
    const below = matrix[row + 1];
    const next = {
      ArrowLeft: matrix[row][column - 1], ArrowRight: matrix[row][column + 1],
      ArrowUp: above?.[Math.min(column, above.length - 1)], ArrowDown: below?.[Math.min(column, below.length - 1)],
      Home: matrix[row][0], End: matrix[row].at(-1),
    }[event.key];
    next?.focus();
  }
  grid.addEventListener("focusin", focus);
  grid.addEventListener("keydown", keydown);
  return () => {
    current.tabIndex = -1;
    grid.removeEventListener("focusin", focus);
    grid.removeEventListener("keydown", keydown);
  };
}

function wrappedRows(grid) {
  const rows = new Map();
  for (const button of grid.querySelectorAll(".bubble:not([hidden])")) {
    const top = button.offsetTop;
    if (!rows.has(top)) rows.set(top, []);
    rows.get(top).push(button);
  }
  return [...rows.values()];
}

async function runView(id, signal) {
  showPageMessage("실행 기록", "답안지를 불러오는 중입니다.");
  const endpoint = runURL(id);
  const payload = await get(`${endpoint}?sheet=true`, signal);
  if (signal.aborted) return;
  useTemplate("run-view");
  let {job} = payload;
  let {has_predictions: hasPredictions} = payload.sheet;
  const title = $("run-title");
  const status = $("run-status");
  const start = $("run-start");
  const time = start.querySelector("time");
  const sheet = $("run-sheet");
  const countsLine = $("run-counts");
  const action = $("run-action");
  const judgeAction = $("start-judge");
  const judgeFilter = $("judge-filter");
  let judgeAvailable = false;
  const remove = $("delete-run");
  const connection = $("connection");
  const message = $("run-error");
  const label = job.system || id;
  title.textContent = label;
  if (job.track === "exec") title.append(" ", execBadge());
  $("run-model").textContent = payload.model ? ` · ${payload.model}` : "";
  showMessage($("run-id"), label === id ? "" : id);
  if (payload.run_meta?.spec) {
    $("rerun").href = `#/new?${new URLSearchParams({rerun: id})}`;
    $("rerun-actions").hidden = false;
  }
  const promptDetails = $("run-prompt");
  const prompt = payload.run_meta?.prompt;
  if (prompt) {
    const name = $("run-prompt-label");
    name.textContent = promptLabel(prompt);
    if (payload.run_meta.prompt_leakage_suspected) name.append(" ", leakageBadge());
    promptDetails.hidden = false;
    promptDetails.addEventListener("toggle", async () => {
      if (!promptDetails.open || promptDetails.dataset.loaded) return;
      const content = $("run-prompt-text");
      content.textContent = "프롬프트를 불러오는 중입니다.";
      try {
        const {text} = await get(`${endpoint}/prompt`, signal);
        content.textContent = text;
        promptDetails.dataset.loaded = "true";
      } catch (error) {
        if (!signal.aborted) content.textContent = errorText(error, "실행의 프롬프트 파일을 확인하세요.");
      }
    });
  }
  $("run-report").href = `${endpoint}/report.html`;
  $("copy-summary").addEventListener("click", async () => {
    const control = $("copy-summary");
    const message = $("copy-status");
    control.disabled = true;
    try {
      const markdown = await (await request(`${endpoint}/report.md`, {signal})).text();
      if (signal.aborted) return;
      await navigator.clipboard.writeText(markdown);
      showMessage(message, "요약을 복사했습니다.");
    } catch {
      if (!signal.aborted) showMessage(message, "요약을 복사할 수 없습니다. 브라우저의 클립보드 권한을 확인하세요.");
    } finally {
      control.disabled = false;
    }
  });

  function showEvaluation({summary, reports, job, judge, run_meta: runMeta, leakage_hits: hits = []}) {
    const metrics = summary?.metrics?.overall;
    const node = $("run-metrics");
    node.hidden = !metrics;
    if (metrics) {
      const meta = summary.meta;
      const systemType = meta?.system_type ?? meta?.system_config?.type ?? runMeta?.system_config?.type ??
        meta?.config?.systems?.find((system) => system.name === meta.system)?.type;
      const toolsAvailable = job.track === "exec" || systemType !== "llm_only";
      const stepsMean = metrics.llm_calls?.mean ?? metrics.llm_calls_mean;
      node.replaceChildren(...[
        ["Benchmark Index", indexScore(metrics.benchmark_index), "score"],
        ["공식 EX", percentage(metrics.ex)],
        ["R-VES", indexScore(metrics.r_ves)],
        ["LLM 단계 평균", indexScore(stepsMean)],
        ["도구 호출 평균", indexScore(toolsAvailable ? metrics.tool_calls_mean : null)],
        ["최대 단계 도달률", percentage(toolsAvailable ? metrics.max_steps_hit_rate : null)],
        ...(job.track === "exec" ? [
          ["run_sql 호출 평균", indexScore(metrics.run_sql_calls_mean)],
          ["run_sql 정책 차단", count(metrics.run_sql_policy_blocks)],
        ] : []),
      ].map(([label, value, className]) => {
        const stat = element("div");
        stat.append(element("dt", "", label), element("dd", className ? `num ${className}` : "num", value));
        return stat;
      }));
    }
    judgeAvailable = !!judge?.available;
    judgeAction.hidden = !summary;
    $("judge-settings-link").hidden = !summary || judgeAvailable;
    showMessage($("run-judge-warning"), judge?.warning);
    const auxiliary = $("run-judge-metrics");
    const judged = judge?.metrics;
    auxiliary.hidden = !judged;
    $("judge-filter-label").hidden = !judged;
    if (!judged) judgeFilter.checked = false;
    if (judged) {
      const stats = [
        ["EX (LLM 판정 반영) · 보조", percentage(judged.ex_judge)],
        ["EX (검토 반영) · 보조", percentage(judged.ex_review)],
        ...(judged.reviewed_count ? [["판정·검토 일치 · 보조",
          `${count(judged.judge_agreement_count)}/${count(judged.reviewed_count)} (${percentage(judged.judge_agreement)})`]] : []),
        ["판정 비용", `${count(judged.judge_calls)}회 · ${count(judged.judge_tokens)}토큰`],
      ];
      auxiliary.replaceChildren(...stats.map(([label, value]) => {
        const stat = element("div");
        stat.append(element("dt", "", label), element("dd", "num", value));
        return stat;
      }));
    }
    $("run-report").hidden = !reports?.html;
    $("copy-summary").hidden = !reports?.markdown;
    const reportWarning = reports?.html && reports?.markdown ? null : summary?.report_warning ?? job.report_warning;
    const ledgerWarning = summary?.ledger_warning ?? job.ledger_warning;
    showMessage($("report-warning"), [reportWarning, ledgerWarning, runMeta?.solver_limits_notice].filter(Boolean).join(" "));
    const leakage = summary?.leakage;
    const affected = new Set(hits.map((hit) => hit.trace_item_id)).size;
    const hitCount = affected ? `문항 ${count(affected)}개` : `일치 ${count(leakage?.hits)}건`;
    showMessage($("run-leakage-warning"), leakage?.hits ?
      `${job.track === "exec" ? "도구" : "MCP"} 응답에서 골든셋 정답 SQL이 발견됐습니다 (${hitCount}). 점수가 부풀려졌을 수 있습니다.` : "");
    showMessage($("run-truncated-traces"), leakage?.truncated_traces ?
      `잘린 트레이스 ${count(leakage.truncated_traces)}개에 기록되지 않은 SQL이 있을 수 있습니다.` : "");
    $("run-leakage-list").replaceChildren(...hits.map((hit) => {
      const item = element("li", "", `${hit.trace_item_id} · ${hit.tool_name} → 정답 ${hit.gold_item_id}`);
      item.append(element("code", "", hit.snippet));
      return item;
    }));
    $("run-leakage-details").hidden = !hits.length;
    $("run-leakage").hidden = !(leakage?.hits || leakage?.truncated_traces);
  }

  showEvaluation(payload);
  renderLegend($("run-legend"), ["correct", "wrong", "error", "missing", "generated", "pending"]);

  const groups = new Map(payload.sheet.difficulty_order.map((name) => [name, []]));
  const entries = new Map();
  const totals = {correct: 0, wrong: 0, error: 0, missing: 0, graded: 0};
  let progress;
  let cancelling = false;
  let source;

  function updateItem(question, cell, graded, animate = false) {
    const entry = entries.get(question);
    if (!entry) return;
    const mark = markFor(cell, graded ? "missing" : "pending");
    const reason = reasonFor(cell);
    if (entry.graded) totals.graded--;
    if (entry.mark in totals) totals[entry.mark]--;
    if (graded) totals.graded++;
    if (mark in totals) totals[mark]++;
    if (entry.mark !== mark || entry.reason !== reason) {
      setBubble(entry.button, question, mark, reason, "", animate && (mark === "correct" || mark === "wrong"));
    }
    Object.assign(entry, {
      mark, reason, graded, gold: cell.gold_error_category, pred: cell.pred_error_category,
      judge: cell.judge_verdict,
    });
  }

  for (const item of payload.sheet.items) {
    const difficulty = item.difficulty || "기타";
    if (!groups.has(difficulty)) groups.set(difficulty, []);
    groups.get(difficulty).push(item);
  }
  for (const [difficulty, items] of groups) {
    const band = element("section", "sheet-band");
    const heading = element("h3", "", difficulty);
    heading.append(element("span", "num muted", count(items.length)));
    const strip = element("div", "bubble-strip");
    for (const item of items) {
      const question = item.id;
      const button = bubble(question, "pending", null,
        (trigger) => showDetail(id, question, label, trigger, () => entries.get(question), true));
      entries.set(question, {button, difficulty, mark: "pending", graded: false});
      if (Object.hasOwn(item, "ex")) updateItem(question, item, true);
      strip.append(button);
    }
    band.append(heading, strip);
    sheet.append(band);
  }
  if (!entries.size) sheet.append(element("p", "empty", "선택된 문항이 없습니다. 새 평가에서 실행 조건을 확인하세요."));
  let releaseKeyboard = keyboardGrid(sheet, () => wrappedRows(sheet));
  let failureFilter = null;

  function renderExecutionErrors(summary) {
    const parent = $("run-execution-errors");
    const rows = [];
    const totals = {gold: 0, pred: 0};
    for (const [side, label] of [["gold", "정답 실행 실패"], ["pred", "예측 실행 실패"]]) {
      const categories = new Map(Object.entries(summary?.error_breakdown?.[side] ?? {}));
      if (!summary?.error_breakdown) {
        for (const entry of entries.values()) {
          const category = entry[side];
          if (category) categories.set(category, (categories.get(category) ?? 0) + 1);
        }
      }
      totals[side] = [...categories.values()].reduce((total, n) => total + n, 0);
      if (!totals[side]) continue;
      const row = element("div", "actions");
      row.append(element("strong", "", `${label} ${count(totals[side])}`));
      for (const [category, total] of categories) {
        const filter = button(`${category} ${count(total)}`);
        filter.setAttribute("aria-label", `${label} ${category} ${count(total)}문항`);
        filter.setAttribute("aria-pressed", String(failureFilter?.side === side && failureFilter?.category === category));
        filter.addEventListener("click", () => {
          failureFilter = failureFilter?.side === side && failureFilter?.category === category ? null : {side, category};
          applyFailureFilter(summary);
          const filters = [...parent.querySelectorAll("button")];
          (filters.find((control) => control.getAttribute("aria-label") === filter.getAttribute("aria-label"))
            ?? filters[0])?.focus();
        });
        row.append(filter);
      }
      rows.push(row);
    }
    const executedGold = entries.size - (summary?.metrics?.overall?.gold_missing ?? 0);
    if (totals.gold * 2 > executedGold) {
      const warning = element("p", "notice", "채점 환경 문제일 가능성이 큽니다 → ");
      const check = element("a", "", "ClickHouse 점검");
      check.href = "#/settings?check=clickhouse";
      warning.append(check);
      rows.unshift(warning);
    }
    if (failureFilter) {
      const clear = button("필터 초기화");
      clear.addEventListener("click", () => {
        failureFilter = null;
        applyFailureFilter(summary);
        parent.querySelector("button")?.focus();
      });
      const label = element("p", "muted", `표시 ${count([...entries.values()].filter(({button}) => !button.hidden).length)}문항`);
      label.setAttribute("role", "status");
      const actions = element("div", "actions");
      actions.append(label, clear);
      rows.push(actions);
    }
    parent.replaceChildren(...rows);
    parent.hidden = !rows.length;
  }

  function applyFailureFilter(summary) {
    for (const entry of entries.values()) {
      entry.button.hidden = (!!failureFilter && entry[failureFilter.side] !== failureFilter.category)
        || (judgeFilter.checked && entry.judge !== "equivalent");
    }
    for (const band of sheet.querySelectorAll(".sheet-band")) {
      band.hidden = !band.querySelector(".bubble:not([hidden])");
    }
    releaseKeyboard();
    releaseKeyboard = keyboardGrid(sheet, () => wrappedRows(sheet));
    showMessage($("judge-filter-empty"), judgeFilter.checked && !sheet.querySelector(".bubble:not([hidden])")
      ? "필터에 해당하는 문항이 없습니다." : "");
    renderExecutionErrors(summary);
  }

  let displayedSummary = payload.summary;
  judgeFilter.addEventListener("change", () => applyFailureFilter(displayedSummary));
  renderExecutionErrors(displayedSummary);

  function renderRun() {
    const isActive = active(job.job_status);
    const statusText = cancelling && isActive ? "취소 요청됨" : progressLabel(job, progress);
    if (status.textContent !== statusText) status.textContent = statusText;
    const timestamp = job.started_at || "";
    if (time.dateTime !== timestamp) {
      const date = new Date(timestamp);
      time.dateTime = timestamp;
      start.hidden = !Number.isFinite(date.getTime());
      time.textContent = start.hidden ? "" : runStartTime.format(date);
    }
    liveRun = {id, text: statusText};
    const railStatus = $("run-list").querySelector(`[data-run="${CSS.escape(id)}"] .run-progress`);
    if (railStatus && railStatus.textContent !== statusText) railStatus.textContent = statusText;
    status.dataset.state = job.job_status;
    action.hidden = !isActive && !hasPredictions;
    action.textContent = isActive ? "취소" : "다시 채점";
    action.disabled = cancelling && isActive;
    remove.disabled = isActive;
    judgeAction.disabled = isActive || !judgeAvailable;
    if (job.error) showMessage(message, errorText(job.error, "실행 설정을 확인한 뒤 새 평가에서 다시 시작하세요."));
    countsLine.replaceChildren(
      element("strong", "num", `${count(totals.graded)}/${count(entries.size)}`),
      ...[["정답", totals.correct], ["오답", totals.wrong],
        ["오류", totals.error], ["미제출", totals.missing]].map(([name, total]) => {
        const text = element("span");
        text.append(`${name} `, element("span", "num", count(total)));
        return text;
      }),
    );
  }

  function applyProgress(event, animate) {
    progress = event;
    if (event.phase !== "judge") updateItem(event.id, event, event.phase === "evaluate", animate);
  }

  async function settle(record) {
    const wasActive = active(job.job_status);
    job = record;
    source.close();
    showMessage(connection);
    renderRun();
    if (!wasActive) return;
    void refreshRuns();
    try {
      const fresh = await get(`${endpoint}?sheet=true`, signal);
      if (signal.aborted) return;
      hasPredictions = fresh.sheet.has_predictions;
      showEvaluation(fresh);
      displayedSummary = fresh.summary;
      if (fresh.summary) {
        const scopeChanged = fresh.sheet.items.length !== entries.size || fresh.sheet.items.some(
          (item) => entries.get(item.id)?.difficulty !== (item.difficulty || "기타"),
        );
        const orderChanged = JSON.stringify(fresh.sheet.difficulty_order) !==
          JSON.stringify(payload.sheet.difficulty_order);
        if (scopeChanged || orderChanged) {
          main.focus({preventScroll: true});
          void showRoute();
          return;
        }
        for (const item of fresh.sheet.items) updateItem(item.id, item, true);
        applyFailureFilter(fresh.summary);
      }
      renderRun();
      if (currentDetail?.runID === id) void loadDetail(currentDetail);
    } catch (error) {
      if (!signal.aborted) showMessage(message, errorText(error, "페이지를 새로고침해 실행 결과를 확인하세요."));
    }
  }

  action.addEventListener("click", async () => {
    if (active(job.job_status)) {
      cancelling = true;
      renderRun();
      try {
        await post(`${endpoint}/cancel`, signal);
      } catch (error) {
        cancelling = false;
        if (!signal.aborted && active(job.job_status)) {
          renderRun();
          showMessage(message, errorText(error, "실행 상태를 확인한 뒤 다시 시도하세요."));
        }
      }
      return;
    }
    action.disabled = true;
    try {
      await post(`${endpoint}/evaluate`, signal);
      if (!signal.aborted) {
        main.focus({preventScroll: true});
        void showRoute();
        void refreshRuns();
      }
    } catch (error) {
      if (!signal.aborted) {
        action.disabled = false;
        showMessage(message, errorText(error, "저장된 예측 파일을 확인한 뒤 다시 시도하세요."));
      }
    }
  });

  judgeAction.addEventListener("click", async () => {
    judgeAction.disabled = true;
    showMessage(message);
    try {
      await post(`${endpoint}/judge`, signal);
      if (!signal.aborted) {
        main.focus({preventScroll: true});
        void showRoute();
        void refreshRuns();
      }
    } catch (error) {
      if (!signal.aborted) {
        renderRun();
        showMessage(message, errorText(error, "판정 모델 설정을 확인하세요."));
      }
    }
  });

  document.addEventListener("nlb:review-saved", async ({detail: reviewedRun}) => {
    if (reviewedRun !== id) return;
    try {
      const fresh = await get(endpoint, signal);
      if (!signal.aborted) showEvaluation(fresh);
    } catch (error) {
      if (!signal.aborted) showMessage(message, errorText(error, "페이지를 새로고침해 보조 지표를 확인하세요."));
    }
  }, {signal});

  remove.addEventListener("click", async () => {
    if (!window.confirm(`‘${label}’ 실행 기록을 삭제할까요? runs/.trash로 옮겨집니다.`)) return;
    remove.disabled = true;
    action.disabled = true;
    try {
      await request(endpoint, {method: "DELETE", signal});
      removeRunsFromHistory(new Set([id]));
      void refreshRuns();
      if (!signal.aborted) openNextRun();
    } catch (error) {
      if (!signal.aborted) {
        renderRun();
        showMessage(message, errorText(error, "실행 상태를 확인한 뒤 다시 시도하세요."));
      }
    }
  });

  renderRun();
  if (job.job_status === "done") return;
  source = new EventSource(`${endpoint}/events`);
  signal.addEventListener("abort", () => source.close(), {once: true});
  source.addEventListener("snapshot", ({data}) => {
    const snapshot = JSON.parse(data);
    if (!payload.summary || (active(payload.job.job_status) && payload.job.phase !== "judge")) {
      for (const prediction of snapshot.predictions) updateItem(prediction.id, prediction, false);
      for (const previous of snapshot.progress) applyProgress(previous, false);
    } else {
      progress = snapshot.progress.at(-1);
    }
    if (active(snapshot.job_status)) {
      showMessage(connection);
      job = snapshot;
      renderRun();
    } else {
      void settle(snapshot);
    }
  });
  source.addEventListener("status", ({data}) => {
    const record = JSON.parse(data);
    if (active(record.job_status)) {
      job = record;
      renderRun();
    } else {
      void settle(record);
    }
  });
  source.addEventListener("progress", ({data}) => {
    applyProgress(JSON.parse(data), true);
    renderRun();
  });
  source.addEventListener("error", () => {
    showMessage(connection, source.readyState === EventSource.CLOSED
      ? "진행 정보를 받을 수 없습니다. 페이지를 새로고침하세요."
      : "진행 정보 연결이 끊겼습니다. 다시 연결하고 있습니다.");
  });
}

function tableAt(container, className, headers, label) {
  const table = element("table", className);
  table.setAttribute("aria-label", label);
  const head = table.createTHead().insertRow();
  for (const header of headers) {
    const th = element("th", "", header);
    th.scope = "col";
    head.append(th);
  }
  container.replaceChildren(table);
  container.tabIndex = 0;
  container.setAttribute("role", "region");
  container.setAttribute("aria-label", label);
  return table.createTBody();
}

function rowTitle(row, title) {
  const th = element("th", "", title);
  th.scope = "row";
  row.append(th);
  return th;
}

function renderLeaderboard(leaders) {
  const body = tableAt($("leaderboard"), "leaderboard",
    ["시스템", "Benchmark Index", "EX · 95% CI", "R-VES", "도구 호출 평균", "최대 단계 도달률",
      "유효 SQL", "p50 지연", "평균 토큰", "프롬프트"], "리더보드");
  for (const run of leaders) {
    const row = body.insertRow();
    const name = run.system || run.run_id;
    const system = rowTitle(row, name);
    if (run.track === "exec") system.append(execBadge());
    if (run.run_id !== name) system.append(element("span", "muted", run.run_id));
    if (run.different_gold) system.append(element("span", "ledger-difference", "골든셋 다름"));
    const metrics = run.overall;
    row.insertCell().append(element("span", "score num", indexScore(metrics.benchmark_index)));
    const ex = row.insertCell();
    ex.append(element("span", "num", percentage(metrics.ex)));
    if (metrics.ex_ci_95) ex.append(element("span", "num muted", metrics.ex_ci_95.map(percentage).join("–")));
    row.insertCell().append(element("span", "num", indexScore(metrics.r_ves)));
    row.insertCell().append(element("span", "num", indexScore(metrics.tool_calls_mean)));
    row.insertCell().append(element("span", "num", percentage(metrics.max_steps_hit_rate)));
    row.insertCell().append(element("span", "num", percentage(metrics.valid_sql_rate)));
    const latency = metrics.latency_ms?.p50;
    row.insertCell().append(element("span", "num", Number.isFinite(latency) ? `${count(latency)} ms` : "—"));
    row.insertCell().append(element("span", "num", count(metrics.total_tokens?.mean)));
    const hash = row.insertCell();
    hash.className = "prompt-hash";
    hash.textContent = promptLabel(run.prompt) || (run.prompt_hash ? run.prompt_hash.slice(0, 10) : "—");
    if (run.prompt_leakage_suspected) hash.append(leakageBadge());
    if (run.prompt_hash) hash.title = run.prompt_hash;
  }
}

function renderBars(data, leaders) {
  const chart = $("difficulty-chart");
  if (!data.difficulties.length) {
    chart.append(element("p", "empty", "집계할 문항이 없습니다."));
    return;
  }
  for (const difficulty of data.difficulties) {
    const group = element("div", "chart-group");
    const rows = element("div");
    group.append(element("h3", "", difficulty), rows);
    for (const run of leaders) {
      const value = data.by_difficulty[run.run_id]?.[difficulty];
      const svg = svgElement("svg", {
        viewBox: "0 0 100 7", preserveAspectRatio: "none", "aria-hidden": "true",
      });
      svg.append(svgElement("rect", {class: "bar-track", width: 100, height: 7}));
      if (Number.isFinite(value)) {
        svg.append(svgElement("rect", {class: "bar-value", width: value * 100, height: 7}));
      }
      const row = element("div", "bar-row");
      row.append(element("span", "", run.label), svg, element("span", "num", percentage(value)));
      rows.append(row);
    }
    chart.append(group);
  }
}

function renderMismatches(data, leaders) {
  const container = $("mismatches");
  const labels = new Set(leaders.flatMap((run) => Object.keys(data.mismatch_reasons[run.run_id] || {})));
  if (!labels.size) {
    container.append(element("p", "empty", "기록된 오류나 오답 사유가 없습니다."));
    return;
  }
  const body = tableAt(container, "mismatch-table", ["판정 사유", ...leaders.map((run) => run.label)], "오류 유형별 문항 수");
  for (const reason of [...labels].sort()) {
    const row = body.insertRow();
    rowTitle(row, reasons[reason] || reason);
    for (const run of leaders) {
      row.insertCell().append(element("span", "num", count(data.mismatch_reasons[run.run_id]?.[reason] ?? 0)));
    }
  }
}

function renderMatrix(data, leaders, pairs) {
  const grid = $("matrix");
  const difficulty = $("matrix-difficulty");
  const host = $("matrix-host");
  const judgment = $("matrix-judgment");
  const winner = $("matrix-run");
  const previous = $("previous-page");
  const next = $("next-page");
  const position = $("page-position");
  const headers = ["선택", "문항", ...leaders.map((run) => run.label)];
  const questions = new Set();
  const evaluate = $("evaluate-questions");
  const cellFor = (row, run) => Object.hasOwn(row.cells, run.run_id) ? row.cells[run.run_id] : undefined;
  const flipFilters = new Map();
  pairs.forEach(({a, b}, index) => {
    const suffix = pairs.length > 1 ? ` · B ${b.label}` : "";
    for (const [side, correct, wrong] of [["A", a, b], ["B", b, a]]) {
      const value = `flip-${index}-${side}`;
      judgment.add(option(value, `${side}만 정답${suffix}`));
      flipFilters.set(value, {correct, wrong});
    }
  });
  let page = 0;
  let filtered = data.matrix;
  let removeKeys = () => {};
  difficulty.replaceChildren(option("", "전체"), ...data.difficulties.map((name) => option(name, name)));
  const hosts = [...new Set(data.matrix.map((row) => row.db_host).filter(Boolean))].sort();
  host.replaceChildren(option("", "전체"), ...hosts.map((name) => option(name, name)));
  winner.replaceChildren(option("", "어느 실행이든"), ...leaders.map((run) => option(run.run_id, run.label)));
  renderLegend($("matrix-legend"), ["correct", "wrong", "error", "missing"]);

  function selectQuestion(id, checked) {
    if (checked) questions.add(id);
    else questions.delete(id);
    for (const control of grid.querySelectorAll("input[data-question]")) {
      if (control.dataset.question !== id) continue;
      control.checked = checked;
      control.closest("tr").classList.toggle("question-checked", checked);
    }
    evaluate.disabled = !questions.size;
    $("matrix-selected-count").textContent = `선택 ${count(questions.size)}문항`;
  }

  evaluate.addEventListener("click", () => {
    if (!questions.size) return;
    window.history.pushState({matrixIDs: [...questions]}, "", "#/new");
    openRoute();
  });

  function renderPage() {
    removeKeys();
    const start = page * pageSize;
    const visible = filtered.slice(start, start + pageSize);
    if (!visible.length) {
      grid.removeAttribute("tabindex");
      grid.replaceChildren(element("p", "empty", "조건에 맞는 문항이 없습니다. 필터를 바꿔 보세요."));
    } else {
      const body = tableAt(grid, "matrix-table", headers, "채점 답안지 매트릭스");
      const columns = grid.querySelectorAll("thead th");
      columns[0].className = "selection-column";
      columns[1].className = "question-column";
      columns.forEach((column, i) => {
        if (i > 1) {
          column.className = "run-column";
          column.title = leaders[i - 2].run_id;
        }
      });
      const keys = visible.map((item) => {
        const row = body.insertRow();
        const checked = questions.has(item.id);
        const checkCell = row.insertCell();
        const label = element("label");
        const check = element("input");
        check.type = "checkbox";
        check.dataset.question = item.id;
        check.checked = checked;
        check.setAttribute("aria-label", `${item.id} ${item.question} 문항 선택`);
        check.addEventListener("change", () => selectQuestion(item.id, check.checked));
        row.classList.toggle("question-checked", checked);
        label.append(check);
        checkCell.className = "selection-column";
        checkCell.append(label);
        const title = rowTitle(row, item.id);
        title.firstChild.replaceWith(element("span", "question-id", item.id));
        title.append(element("span", "muted", ` · ${item.difficulty ?? "난이도 미지정"}`),
          element("span", "question-preview", item.question));
        return leaders.map((run) => {
          const cell = cellFor(item, run);
          const mark = markFor(cell);
          const reason = reasonFor(cell);
          const button = bubble(item.id, mark, reason, (trigger) => {
            if (cell) void showDetail(run.run_id, item.id, run.label, trigger, () => ({mark, reason}));
            else showMissingDetail(item, run, trigger);
          }, run.label);
          row.insertCell().append(button);
          return button;
        });
      });
      removeKeys = keyboardGrid(grid, () => keys);
    }
    const text = visible.length ? `${count(start + 1)}–${count(start + visible.length)} / ${count(filtered.length)}문항` : "0문항";
    position.replaceChildren(element("span", "num", text));
    const focused = document.activeElement;
    previous.disabled = page === 0;
    next.disabled = start + pageSize >= filtered.length;
    if (focused === previous && previous.disabled && !next.disabled) next.focus();
    if (focused === next && next.disabled && !previous.disabled) previous.focus();
  }

  function filter() {
    $("matrix-run-field").hidden = judgment.value !== "one";
    const flip = flipFilters.get(judgment.value);
    filtered = data.matrix.filter((row) => {
      if (difficulty.value && row.difficulty !== difficulty.value) return false;
      if (host.value && row.db_host !== host.value) return false;
      if (flip) return cellFor(row, flip.correct)?.ex === true && cellFor(row, flip.wrong)?.ex === false;
      if (judgment.value === "wrong") {
        return leaders.every((run) => markFor(cellFor(row, run)) === "wrong");
      }
      if (judgment.value === "one") {
        const winners = leaders.filter((run) => markFor(cellFor(row, run)) === "correct");
        return winners.length === 1 && (!winner.value || winners[0].run_id === winner.value);
      }
      return true;
    });
    page = 0;
    renderPage();
  }

  for (const select of [difficulty, host, judgment, winner]) select.addEventListener("change", filter);
  previous.addEventListener("click", () => { page--; renderPage(); });
  next.addEventListener("click", () => { page++; renderPage(); });
  filter();
}

function pairedLines(result) {
  const points = (value) => `${value >= 0 ? "+" : ""}${score.format(value * 100)}`;
  const delta = result.delta == null ? "—" :
    `${points(result.delta)}%p (95% 구간 ${points(result.ci_low)} ~ ${points(result.ci_high)})`;
  const p = result.mcnemar_p;
  return [
    `A만 정답 ${count(result.a_only)} · B만 정답 ${count(result.b_only)} · 둘 다 정답 ${count(result.both)} · 둘 다 오답 ${count(result.neither)}`,
    `ΔEX ${delta} · McNemar p = ${p == null ? "—" : p < 0.001 ? p.toExponential(2) : p.toFixed(3)}`,
    `n = ${count(result.n)} · 제외 ${count(result.excluded)}문항`,
    ...(result.n < 30 || result.a_only + result.b_only < 10 ? ["표본이 작아 차이를 단정하기 어렵습니다"] : []),
  ];
}

function renderPaired(pairs, leaders, warnings) {
  if (!pairs.length) return;
  const results = pairs.map(({a, b, result}) => ({label: `A ${a.label} · B ${b.label}`, lines: pairedLines(result)}));
  $("paired-results").replaceChildren(...results.map(({label, lines}) => {
    const node = element("div", "paired-result");
    node.append(element("h3", "", label), ...lines.map((line, index) =>
      element("p", index >= 2 ? "muted" : "", line)));
    return node;
  }));
  $("paired-comparison").hidden = false;
  const exportButton = $("export-paired-markdown");
  exportButton.hidden = false;
  exportButton.addEventListener("click", () => {
    const markdownText = (value) => String(value).replace(/[\r\n]+/g, " ")
      .replace(/[\\`*_{}\[\]()<>#|]/g, "\\$&");
    const output = [
      "# 결과 비교", ...warnings, "## 리더보드",
      leaders.map((run) => `- ${markdownText(run.label)} · Benchmark Index ${indexScore(run.overall.benchmark_index)} · EX ${percentage(run.overall.ex)}`).join("\n"),
      "## 짝 비교",
      ...results.map(({label, lines}) => `### ${markdownText(label)}\n\n${lines.map((line) => `- ${line}`).join("\n")}`),
    ].join("\n\n") + "\n";
    const url = URL.createObjectURL(new Blob([output], {type: "text/markdown;charset=utf-8"}));
    const link = element("a");
    link.href = url;
    link.download = "comparison.md";
    link.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  });
}

async function download(ids, format, signal, button) {
  button.disabled = true;
  showMessage($("export-error"));
  try {
    const include_previews = $("export-previews").checked;
    const response = await request(resultsURL("export", ids, {format, include_previews}), {signal});
    const blob = await response.blob();
    if (signal.aborted) return;
    const url = URL.createObjectURL(blob);
    const link = element("a");
    link.href = url;
    link.download = format === "csv" ? "benchmark.zip" : "benchmark.xlsx";
    link.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  } catch (error) {
    if (!signal.aborted) showMessage($("export-error"), errorText(error, "선택한 실행의 채점 결과를 확인하세요."));
  } finally {
    button.disabled = false;
  }
}

async function compareView(ids, signal) {
  if (ids.length) showPageMessage("결과 비교", "채점 결과를 불러오는 중입니다.");
  const data = ids.length ? await get(resultsURL("compare", ids), signal) : null;
  if (signal.aborted) return;
  if (!data?.leaderboard.length) {
    showPageMessage("결과 비교", "실행 기록에서 채점이 끝난 실행을 선택한 뒤 ‘선택한 실행 비교’를 누르세요.");
    return;
  }
  useTemplate("compare-view");
  const systemCounts = new Map();
  for (const {system} of data.leaderboard) systemCounts.set(system, (systemCounts.get(system) ?? 0) + 1);
  const leaders = data.leaderboard
    .map((run) => ({...run, label: systemCounts.get(run.system) > 1 ? run.label : run.system || run.run_id}))
    .sort((a, b) => (b.overall.benchmark_index ?? -1) - (a.overall.benchmark_index ?? -1));
  $("compare-count").append("실행 ", element("span", "num", count(leaders.length)), "개 비교");
  const warnings = [];
  if (data.track_warning) warnings.push(data.track_warning);
  if (data.question_set_mismatch?.mismatch) {
    warnings.push(`실행마다 문항 세트가 다릅니다. 공통 문항은 ${count(data.question_set_mismatch.common_count)}개입니다.`);
  }
  if (data.question_set_mismatch?.changed_id_count) {
    warnings.push(`ID는 같지만 문항이 바뀐 항목 ${count(data.question_set_mismatch.changed_id_count)}개`);
  }
  if (data.snapshot_mismatch) warnings.push("실행마다 사용한 정답 스냅샷이 다릅니다.");
  if (data.dataset_mismatch) warnings.push("실행마다 사용한 골든셋이 다릅니다.");
  if (leaders.some((run) => run.different_gold)) warnings.push("현재 골든셋과 다른 데이터로 채점한 실행이 있습니다.");
  showMessage($("compare-warning"), warnings.join(" "));
  const comparedIDs = data.leaderboard.map(({run_id}) => run_id);
  for (const format of ["xlsx", "csv"]) {
    const button = $(`export-${format}`);
    button.addEventListener("click", () => void download(comparedIDs, format, signal, button));
  }
  renderLeaderboard(leaders);
  const [left, right] = leaders;
  const differentPrompts = leaders.length === 2 && left.prompt && right.prompt &&
    (left.prompt.sha256 !== right.prompt.sha256 || left.prompt.ref !== right.prompt.ref);
  if (differentPrompts) {
    const trigger = $("compare-prompts");
    const target = $("compare-prompt-diff");
    trigger.hidden = false;
    trigger.addEventListener("click", async () => {
      if (!target.hidden) {
        target.hidden = true;
        trigger.setAttribute("aria-expanded", "false");
        return;
      }
      trigger.disabled = true;
      try {
        const [before, after] = await Promise.all([left, right].map(({run_id}) => get(`${runURL(run_id)}/prompt`, signal)));
        if (signal.aborted) return;
        renderPromptDiff(target, before.text, after.text,
          `${left.label} · ${promptLabel(left.prompt)}`, `${right.label} · ${promptLabel(right.prompt)}`);
      } catch (error) {
        if (!signal.aborted) showMessage(target, errorText(error, "실행의 프롬프트 파일을 확인하세요."));
      } finally {
        trigger.disabled = false;
        trigger.setAttribute("aria-expanded", String(!target.hidden));
      }
    });
  }
  const byID = new Map(leaders.map((run) => [run.run_id, run]));
  const baseline = byID.get(comparedIDs[0]);
  const pairs = data.paired ? [{a: baseline, b: byID.get(comparedIDs[1]), result: data.paired}] :
    (data.paired_vs_first ?? []).map((result) => ({a: baseline, b: byID.get(result.run_id), result}));
  renderBars(data, leaders);
  renderPaired(pairs, leaders, warnings);
  renderMatrix(data, leaders, pairs);
  renderMismatches(data, leaders);
}

async function ledgerView(signal) {
  showPageMessage("기록", "평가 기록을 불러오는 중입니다.");
  const runs = await get("/api/ledger", signal);
  if (signal.aborted) return;
  useTemplate("ledger-view");
  if (!runs.length) {
    $("ledger-empty").hidden = false;
    return;
  }
  const body = tableAt($("ledger"), "ledger-table",
    ["실행", "평가 완료", "문항", "Benchmark Index", "EX", "R-VES", "도구 호출 평균", "정답 기준"], "평가 기록");
  for (const run of runs) {
    const row = body.insertRow();
    const link = element("a", "ledger-link", run.system || run.run_id);
    link.href = runHash(run.run_dir || run.run_id);
    const title = rowTitle(row, "");
    title.append(link);
    if (run.track === "exec") title.append(execBadge());
    if (run.system && run.system !== run.run_id) title.append(element("span", "muted", run.run_id));
    if (run.prompt_name) title.append(element("span", "muted", run.prompt_name));
    if (run.prompt_leakage_suspected) title.append(leakageBadge());
    const finish = new Date(run.finished_at);
    const date = element("time", "num", Number.isFinite(finish.getTime()) ? runTime.format(finish) : "–");
    if (run.finished_at) date.dateTime = run.finished_at;
    row.insertCell().append(date);
    for (const value of [
      count(run.items), indexScore(run.benchmark_index), percentage(run.ex),
      indexScore(run.r_ves), indexScore(run.tool_calls_mean),
    ]) row.insertCell().append(element("span", "num", value));
    const difference = [run.different_gold && "골든셋 다름", run.different_snapshot && "스냅샷 다름"].filter(Boolean).join(" · ");
    row.insertCell().append(element("span", difference ? "ledger-difference" : "", difference || "–"));
    row.addEventListener("click", (event) => {
      if (!event.target.closest("a") && !window.getSelection().toString()) link.click();
    });
  }
  $("ledger").hidden = false;
}

function changedTokens(left, right) {
  const tokens = (sql) => sql.match(/'(?:''|[^'])*'|"(?:""|[^"])*"|\s+|[\p{L}\p{N}_]+|[^\s]/gu) || [];
  const a = tokens(left);
  const b = tokens(right);
  const aCommon = new Set();
  const bCommon = new Set();
  let start = 0;
  while (start < a.length && start < b.length && a[start] === b[start]) {
    aCommon.add(start);
    bCommon.add(start++);
  }
  let aEnd = a.length;
  let bEnd = b.length;
  while (aEnd > start && bEnd > start && a[aEnd - 1] === b[bEnd - 1]) {
    aCommon.add(--aEnd);
    bCommon.add(--bEnd);
  }
  const width = bEnd - start + 1;
  const height = aEnd - start + 1;
  // Keep the diff responsive even when a run contains very large generated SQL.
  if (width * height <= 200_000) {
    const lcs = new Uint16Array(width * height);
    for (let i = height - 2; i >= 0; i--) {
      for (let j = width - 2; j >= 0; j--) {
        const k = i * width + j;
        lcs[k] = a[start + i] === b[start + j]
          ? 1 + lcs[k + width + 1] : Math.max(lcs[k + width], lcs[k + 1]);
      }
    }
    let i = 0;
    let j = 0;
    while (i < height - 1 && j < width - 1) {
      const k = i * width + j;
      if (a[start + i] === b[start + j]) {
        aCommon.add(start + i++);
        bCommon.add(start + j++);
      } else if (lcs[k + width] >= lcs[k + 1]) {
        i++;
      } else {
        j++;
      }
    }
  }
  return [[a, aCommon], [b, bCommon]];
}

function sqlColumn(title, source, execution, tokens, common) {
  const section = element("section");
  const rows = element("p", "muted");
  rows.append("결과 행 ", element("span", "num", count(execution?.rows)));
  const sql = element("pre");
  if (!source) {
    sql.textContent = "—";
  } else {
    for (const [i, token] of tokens.entries()) {
      if (common.has(i) || !token.trim()) sql.append(token);
      else sql.append(element("mark", "", token));
    }
  }
  section.append(element("h3", "", title), rows, sql);
  if (execution?.error_category) {
    const code = execution.error_code == null ? "" : ` · 코드 ${execution.error_code}`;
    const name = execution.error_name ? ` · ${execution.error_name}` : "";
    section.append(element("p", "error", `${execution.error_category}${code}${name}`));
  }
  if (execution?.error) section.append(element("p", "error", execution.error));
  return section;
}

function previewTable(title, preview) {
  const section = element("section");
  section.append(element("h4", "", title));
  if (!preview?.rows?.length || !preview.columns?.length) {
    section.append(element("p", "muted", preview ? "결과 행이 없습니다." : "미리보기가 없습니다."));
    return section;
  }
  const scroll = element("div", "table-scroll preview-scroll");
  scroll.tabIndex = 0;
  scroll.setAttribute("role", "region");
  scroll.setAttribute("aria-label", title);
  const table = element("table");
  const heading = table.createTHead().insertRow();
  preview.columns.forEach((name, index) => {
    const cell = element("th", "", name);
    cell.scope = "col";
    if (preview.column_types?.[index]) cell.append(element("small", "muted", preview.column_types[index]));
    heading.append(cell);
  });
  const body = table.createTBody();
  for (const [rowIndex, values] of preview.rows.entries()) {
    const row = body.insertRow();
    for (const [columnIndex, value] of values.entries()) {
      const cell = row.insertCell();
      const different = preview.differences?.[rowIndex]?.[columnIndex] === true;
      cell.append(element("span", different ? "preview-difference" : "", value ?? "NULL"));
      if (different) cell.append(element("span", "sr-only", " (값 불일치)"));
    }
  }
  scroll.append(table);
  section.append(scroll);
  return section;
}

function judgePanel(item, view) {
  const section = element("section", "judge-panel");
  const heading = element("h3", "", "LLM 판정 (보조)");
  const labels = {equivalent: "같은 답", different: "다른 답", unclear: "판단 보류"};
  const label = labels[item.judge.verdict];
  const summary = element("p", "detail-verdict", item.judge.historical ? `검토 당시 판정 · ${label}` : label);
  const reason = element("p", "", item.judge.reason);
  const actions = element("div", "actions");
  const status = element("p", "inline-result");
  status.setAttribute("role", "status");
  const decisions = [["accept", "정답 인정"], ["keep_incorrect", "오답 유지"]];
  const buttons = decisions.map(([, title]) => button(title));
  function selected(review) {
    buttons.forEach((control, index) =>
      control.setAttribute("aria-pressed", String(review?.decision === decisions[index][0])));
    const label = decisions.find(([decision]) => decision === review?.decision)?.[1];
    showMessage(status, label ? `검토 결정 · ${label}` : "");
  }
  selected(item.review);
  const {signal} = view.controller;
  buttons.forEach((control, index) => {
    control.addEventListener("click", async () => {
      buttons.forEach((control) => { control.disabled = true; });
      try {
        const response = await request(`${runURL(view.runID)}/review`, {method: "PUT", signal, json: {
          id: item.id, decision: decisions[index][0], judge_verdict: item.judge.verdict,
        }});
        const result = await response.json();
        if (signal.aborted) return;
        selected(result.review);
        if (result.report_warning) status.textContent += ` · ${result.report_warning}`;
        document.dispatchEvent(new CustomEvent("nlb:review-saved", {detail: view.runID}));
      } catch (error) {
        if (!signal.aborted) showMessage(status, errorText(error, "판정 결과를 다시 확인하세요."));
      } finally {
        buttons.forEach((control) => { control.disabled = false; });
      }
    });
    actions.append(control);
  });
  section.append(heading, summary);
  if (item.judge.reason) section.append(reason);
  section.append(actions, status);
  return section;
}

function populateDetail(item, mark, reason, view) {
  const body = $("detail-body");
  const context = [item.difficulty, item.db_host].filter(Boolean).join(" · ");
  body.replaceChildren(element("p", "muted", context), element("h3", "", item.question || "문항 상세"),
    element("p", "detail-verdict", verdict(mark, reason)));
  if (item.judge) body.append(judgePanel(item, view));
  const gold = item.gold_sql || "";
  const pred = item.pred_sql || "";
  const [left, right] = changedTokens(gold, pred);
  const sql = element("section");
  sql.className = "sql-pair";
  sql.setAttribute("aria-label", "정답 SQL과 예측 SQL 비교");
  sql.append(sqlColumn("정답 SQL", gold, item.gold_exec, ...left),
    sqlColumn("예측 SQL", pred, item.pred_exec, ...right));
  body.append(sql);
  if (item.gold_preview || item.pred_preview) {
    const results = element("section");
    results.setAttribute("aria-labelledby", "result-previews-heading");
    const heading = element("h3", "", "결과 미리보기");
    heading.id = "result-previews-heading";
    const pair = element("div", "sql-pair preview-pair");
    pair.append(previewTable("정답 결과", item.gold_preview), previewTable("예측 결과", item.pred_preview));
    results.append(heading, pair);
    body.append(results);
  }
  if (item.error) body.append(element("p", "message error", item.error));
  const tools = element("section");
  tools.append(element("h3", "", "툴 호출"));
  if (item.trace?.tool_calls?.length) {
    const list = element("ol", "tool-timeline");
    for (const call of item.trace.tool_calls) {
      const step = element("li");
      step.append(element("strong", "", call.name || "툴 이름 미기록"));
      if (call.name === "run_sql" && call.status) {
        const labels = {ok: "실행 성공", error: "실행 오류", policy_block: "정책 차단", budget: "실행 횟수 한도"};
        const facts = [
          labels[call.status],
          Number.isFinite(call.row_count) ? `${count(call.row_count)}행` : "",
          Number.isFinite(call.elapsed_ms) ? `${score.format(call.elapsed_ms)} ms` : "",
          call.preview_truncated ? "제한된 미리보기" : "",
        ].filter(Boolean);
        step.append(element("p", call.status === "policy_block" ? "error" : "muted", facts.join(" · ")));
      }
      if (call.arguments != null) step.append(element("pre", "", `인자\n${JSON.stringify(call.arguments, null, 2)}`));
      if (call.result != null) step.append(element("pre", "", `결과\n${call.result}`));
      list.append(step);
    }
    tools.append(list);
  } else {
    tools.append(element("p", "empty", "기록된 툴 호출이 없습니다."));
  }
  body.append(tools);
}

function openDetail(runID, qid, label, trigger, state, live = false) {
  currentDetail?.controller.abort();
  currentDetail?.row.classList.remove("selected-row");
  const row = trigger.closest(".sheet-band, tr");
  row.classList.add("selected-row");
  const view = {runID, qid, trigger, row, state, live, controller: new AbortController()};
  currentDetail = view;
  $("detail-title").textContent = `문항 ${qid}`;
  $("detail-context").textContent = label;
  detail.scrollTop = 0;
  if (!detail.open) detail.showModal();
  return view;
}

async function loadDetail(view) {
  const {signal} = view.controller;
  try {
    const query = new URLSearchParams({qid: view.qid});
    if (view.live) query.set("live", "true");
    const item = await get(`${runURL(view.runID)}/items?${query}`, signal);
    if (signal.aborted) return;
    const entry = view.state();
    const marked = Object.hasOwn(item, "ex");
    const mark = marked ? markFor(item) : entry.mark;
    const reason = marked ? reasonFor(item) : entry.reason;
    populateDetail(item, mark, reason, view);
  } catch (error) {
    if (!signal.aborted) {
      $("detail-body").replaceChildren(element("p", "message error",
        errorText(error, "문항과 실행 기록을 확인한 뒤 다시 열어보세요.")));
    }
  }
}

function showDetail(runID, qid, label, trigger, state, live = false) {
  $("detail-body").replaceChildren(element("p", "muted", "문항을 불러오는 중입니다."));
  return loadDetail(openDetail(runID, qid, label, trigger, state, live));
}

function showMissingDetail(item, run, trigger) {
  openDetail(run.run_id, item.id, run.label, trigger, () => ({mark: "missing"}));
  $("detail-body").replaceChildren(
    element("h3", "", item.question || item.id),
    element("p", "empty", "이 실행에는 문항 결과가 없습니다. 답안지에서 다른 실행의 결과를 확인하세요."),
  );
}

detail.addEventListener("close", () => {
  currentDetail?.controller.abort();
  currentDetail?.row.classList.remove("selected-row");
  currentDetail?.trigger.focus();
  currentDetail = null;
});

async function showRoute() {
  routeGuard = undefined;
  if (detail.open) detail.close();
  routeController?.abort();
  routeController = new AbortController();
  const {signal} = routeController;
  const refreshSetup = () => void refreshSetupNotices(signal);
  refreshSetup();
  const [path, search] = (location.hash || "#/new").split("?", 2);
  const query = new URLSearchParams(search);
  const tabs = {"#/new": ["new-tab", "새 평가"], "#/compare": ["compare-tab", "결과 비교"],
    "#/ledger": ["ledger-tab", "기록"], "#/golden": ["golden-tab", "골든셋"],
    "#/prompts": ["prompts-tab", "프롬프트"], "#/settings": ["settings-tab", "설정"]};
  const tab = tabs[path];
  const title = tab?.[1] ?? "실행 기록";
  document.title = `${title} · NL2SQL 채점`;
  for (const [id] of Object.values(tabs)) $(id).removeAttribute("aria-current");
  if (tab) $(tab[0]).setAttribute("aria-current", "page");
  liveRun = null;
  openRunID = undefined;
  if (path === "#/compare") $("compare-tab").href = location.hash;
  renderHistory();

  try {
    if (path === "#/new") {
      await newView({
        signal, rerun: query.get("rerun"), matrixIDs: window.history.state?.matrixIDs, getRuns: () => runs,
        onStarted(id) {
          location.hash = runHash(id);
          void refreshRuns();
        },
      });
    } else if (path === "#/golden") {
      showPageMessage(title, "골든셋을 불러오는 중입니다.");
      await goldenView(signal, (guard) => { routeGuard = guard; });
    } else if (path === "#/prompts") {
      showPageMessage(title, "프롬프트를 불러오는 중입니다.");
      await promptsView(signal, (guard) => { routeGuard = guard; });
    } else if (path === "#/settings") {
      showPageMessage(title, "설정을 불러오는 중입니다.");
      await settingsView(signal, query, refreshSetup);
    } else if (path.startsWith("#/run/")) {
      openRunID = decodeURIComponent(path.slice("#/run/".length));
      await runView(openRunID, signal);
    } else if (path === "#/compare") {
      const ids = query.get("runs")?.split(",").filter(Boolean) || [];
      await compareView([...new Set(ids)], signal);
    } else if (path === "#/ledger") {
      await ledgerView(signal);
    } else {
      showPageMessage("페이지를 찾을 수 없습니다", "위 작업 메뉴에서 화면을 선택하세요.", true);
    }
  } catch (error) {
    const recovery = {
      "#/new": "연결 설정과 골든셋 경로를 확인하세요.",
      "#/golden": "설정된 골든셋 파일 경로를 확인하세요.",
      "#/settings": "설정 파일에 접근할 수 있는지 확인하세요.",
    };
    if (!signal.aborted) showPageMessage(title, errorText(error, recovery[path] ?? "실행 기록과 주소를 확인하세요."), true);
  }
}

$("compare-selected").addEventListener("click", () => {
  const ids = selectedRunIDs(canCompare);
  if (ids.length) {
    location.hash = compareHash(ids);
    if (narrow.matches) history.open = false;
  }
});
$("delete-selected").addEventListener("click", async () => {
  const ids = selectedRunIDs(canDelete);
  if (deletingRuns || !ids.length) return;
  if (!window.confirm(`실행 기록 ${count(ids.length)}개를 삭제할까요? runs/.trash로 옮겨집니다.`)) return;

  const message = $("delete-selected-message");
  message.textContent = "";
  deletingRuns = true;
  renderHistoryActions();
  const deleted = new Set();
  let conflicts = 0;
  for (const id of ids) {
    try {
      await request(runURL(id), {method: "DELETE"});
      deleted.add(id);
    } catch (error) {
      if (error.status === 409) conflicts += 1;
    }
  }

  selected.clear();
  removeRunsFromHistory(deleted);
  await refreshRuns();
  deletingRuns = false;
  renderHistoryActions();
  if (deleted.has(openRunID)) openNextRun();

  const failed = ids.length - deleted.size;
  if (failed) {
    const reason = conflicts === failed ? " (진행 중)" : conflicts ? ` (진행 중 ${count(conflicts)}개)` : "";
    message.textContent = `${count(deleted.size)}개 삭제, ${count(failed)}개 실패${reason}`;
  }
});
function setHistoryLayout() {
  history.open = !narrow.matches;
}
history.addEventListener("click", (event) => {
  if (narrow.matches && event.target.closest(".run-list a")) history.open = false;
});
narrow.addEventListener("change", setHistoryLayout);
setHistoryLayout();
document.querySelector(".skip-link").addEventListener("click", (event) => {
  event.preventDefault();
  main.focus();
});
function openRoute() {
  if (routeGuard && !routeGuard()) {
    window.history.replaceState(window.history.state, "", lastRoute);
    return;
  }
  lastRoute = location.hash;
  window.scrollTo(0, 0);
  main.focus({preventScroll: true});
  void showRoute();
}
enableThemeToggle();
window.addEventListener("hashchange", openRoute);
void showRoute();
void refreshRuns();
setInterval(() => void refreshRuns(), 3000);
