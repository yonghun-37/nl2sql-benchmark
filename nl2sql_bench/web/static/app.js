const $ = (id) => document.getElementById(id);
const main = $("main");
const history = $("history");
const detail = $("detail");
const narrow = matchMedia("(max-width: 1024px)");
const active = (status) => status === "queued" || status === "running";
const canCompare = (run) => run.metrics !== null && run.metrics !== undefined;
const number = new Intl.NumberFormat("ko-KR", {maximumFractionDigits: 0});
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
  timeout: "시간 초과", no_sql: "SQL 미제출", generation: "SQL 생성 오류",
};
const markPaths = {
  correct: "M15 4.5C20.5 4.4 22 9.5 20.4 14.6C19.1 19.4 13.5 21.3 8.9 19.9C4.7 18.7 3 14.6 4.5 10.6C6 6.3 10.7 4.1 15 4.5Z",
  wrong: "M6 19.5L18.8 4.3",
  error: "M8 8l8 8m0-8l-8 8",
  missing: "M8 12h8",
  generated: "M12 5a7 7 0 0 0 0 14z",
};

let runs = [];
let runSignature;
let selected = new Set();
let routeController;
let updateResume = () => {};
let currentDetail;
let liveRun;

function element(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined && text !== null) node.textContent = text;
  return node;
}

function svgElement(tag, attributes) {
  const node = document.createElementNS(svgNS, tag);
  for (const [name, value] of Object.entries(attributes)) node.setAttribute(name, value);
  return node;
}

function option(value, label) {
  return new Option(label, value);
}

function showMessage(node, message) {
  if (node.textContent !== (message || "")) node.textContent = message || "";
  node.hidden = !message;
}

function count(value) {
  return Number.isFinite(value) ? number.format(value) : "—";
}

function indexScore(value) {
  return Number.isFinite(value) ? score.format(value) : "—";
}

function percentage(value) {
  return Number.isFinite(value) ? `${score.format(value * 100)}%` : "—";
}

function runURL(id) {
  return `/api/runs/${encodeURIComponent(id)}`;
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

async function request(url, {signal, post, json} = {}) {
  const headers = post ? {"X-NLB": "1"} : {};
  if (json !== undefined) headers["Content-Type"] = "application/json";
  const response = await fetch(url, {
    method: post ? "POST" : "GET", headers, signal, body: JSON.stringify(json),
  });
  if (!response.ok) {
    const payload = await response.json().catch(() => null);
    const message = typeof payload?.detail === "string" ? payload.detail : `요청 실패 (${response.status})`;
    throw new Error(message);
  }
  return response;
}

async function get(url, signal) {
  return (await request(url, {signal})).json();
}

async function post(url, signal, json) {
  return (await request(url, {signal, post: true, json})).json();
}

function errorText(error, recovery) {
  const message = error instanceof Error ? error.message : error;
  const missing = /^Missing environment variables? ([A-Za-z_][A-Za-z0-9_]*(?:, [A-Za-z_][A-Za-z0-9_]*)*)/.exec(message);
  if (missing) return `${missing[1]} 값이 비어 있습니다. .env에 값을 넣고 서버를 다시 시작하세요.`;
  if (message === "Failed to fetch") return "서버에 연결할 수 없습니다. nlb serve를 실행한 뒤 페이지를 새로고침하세요.";
  return `${message} · ${recovery}`;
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

function progressLabel(job, progress) {
  if (job.job_status !== "running") return statusNames[job.job_status] || job.job_status;
  if (!progress?.total) return "진행 중 0%";
  const phase = progress.phase === "evaluate" ? "채점 중" : "생성 중";
  return `${phase} ${Math.round(100 * progress.done / progress.total)}%`;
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
    check.disabled = !canCompare(run);
    check.setAttribute("aria-label", `${name} (${run.run_id}) 비교 선택`);
    check.addEventListener("change", () => {
      if (check.checked) selected.add(run.run_id);
      else selected.delete(run.run_id);
      $("compare-selected").disabled = !selected.size;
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
  $("compare-selected").disabled = !selected.size;
}

async function refreshRuns() {
  try {
    const updated = await get("/api/runs");
    const signature = JSON.stringify(updated);
    if (signature !== runSignature) {
      runSignature = signature;
      runs = updated;
      const comparable = new Set(runs.filter(canCompare).map((run) => run.run_id));
      selected = new Set([...selected].filter((id) => comparable.has(id)));
      renderHistory();
      updateResume();
    }
    showMessage($("history-message"), runs.length ? "" : "아직 실행 기록이 없습니다. 왼쪽 위에서 첫 평가를 시작하세요.");
  } catch (error) {
    showMessage($("history-message"), errorText(error, "서버가 실행 중인지 확인하세요."));
  }
}

function fieldError(id, message) {
  const field = $(id);
  if (message) field.setAttribute("aria-invalid", "true");
  else field.removeAttribute("aria-invalid");
  showMessage($(`${id}-error`), message);
}

function fillCounts(dest, entries) {
  dest.replaceChildren(...entries.map(([label, value]) => {
    const row = element("div");
    row.append(element("dt", "", label), element("dd", "num", count(value)));
    return row;
  }));
}

async function newView(signal) {
  useTemplate("new-view");
  $("setup-summary").textContent = "골든셋을 불러오는 중입니다.";
  const form = $("run-form");
  const fields = $("run-fields");
  let setup;
  try {
    setup = await get("/api/setup", signal);
  } catch (error) {
    if (!signal.aborted) {
      $("setup-summary").textContent = "";
      showMessage($("form-error"), errorText(error, "설정 파일과 골든셋 경로를 확인한 뒤 새로고침하세요."));
    }
    return;
  }
  if (signal.aborted) return;
  const {systems, dataset} = setup;
  const system = $("system");
  const resume = $("resume");
  const previous = $("resume-run");
  const limit = $("limit");
  const difficulty = $("difficulty");
  const ids = $("ids");
  $("setup-summary").replaceChildren("골든셋 문항 ", element("span", "num", count(dataset.total)), "개");
  fillCounts($("dataset-difficulties"), dataset.difficulty_order.map((name) => [name, dataset.by_difficulty[name]]));
  fillCounts($("dataset-hosts"), Object.entries(dataset.by_db_host));
  main.querySelector(".dataset-section").hidden = false;
  system.replaceChildren(...systems.map(({name}) => option(name, name)));
  difficulty.replaceChildren(option("", "전체"),
    ...dataset.difficulty_order.map((name) => option(name, `${name} (${count(dataset.by_difficulty[name])})`)));
  if (!systems.length) {
    showMessage($("form-error"), "평가할 시스템이 없습니다. 설정 파일의 systems에 시스템을 추가하고 서버를 다시 시작하세요.");
    return;
  }
  fields.disabled = false;

  updateResume = () => {
    const before = previous.value;
    const choices = runs.filter((run) => run.system === system.value && !active(run.job_status));
    const values = ["", ...choices.map((run) => run.run_id)];
    if (values.join("\0") !== [...previous.options].map(({value}) => value).join("\0")) {
      previous.replaceChildren(option("", "실행 기록 선택"), ...choices.map((run) => option(run.run_id, run.run_id)));
      if (values.includes(before)) previous.value = before;
    }
    if (!choices.length) resume.checked = false;
    resume.disabled = !choices.length;
    $("resume-choice").hidden = !resume.checked;
  };

  function updateSystem() {
    const configured = systems.find(({name}) => name === system.value);
    $("system-info").textContent = configured ? `${configured.model} · ${configured.type}` : "";
    updateResume();
  }
  updateSystem();
  system.addEventListener("change", () => { fieldError("system"); updateSystem(); });
  resume.addEventListener("change", () => { updateResume(); fieldError("resume-run"); });
  previous.addEventListener("change", () => fieldError("resume-run"));
  limit.addEventListener("input", () => fieldError("limit"));
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    showMessage($("form-error"));
    const hasLimitError = limit.validity.badInput ||
      (limit.value !== "" && (!Number.isSafeInteger(limit.valueAsNumber) || limit.valueAsNumber < 0));
    const invalid = [
      ["system", system.value ? "" : "평가할 시스템을 선택하세요."],
      ["limit", hasLimitError ? "문항 수를 0 이상의 정수로 입력하세요." : ""],
      ["resume-run", resume.checked && !previous.value ? "이어서 실행할 기록을 선택하세요." : ""],
    ];
    invalid.forEach(([id, message]) => fieldError(id, message));
    const firstError = invalid.find(([, message]) => message);
    if (firstError) {
      $(firstError[0]).focus();
      return;
    }
    const body = {system: system.value};
    if (difficulty.value) body.difficulty = difficulty.value;
    if (limit.value !== "") body.limit = limit.valueAsNumber;
    const questionIDs = ids.value.split(",").map((id) => id.trim()).filter(Boolean);
    if (questionIDs.length) body.ids = [...new Set(questionIDs)];
    if (resume.checked) Object.assign(body, {resume: true, run_id: previous.value});
    fields.disabled = true;
    try {
      const result = await post("/api/runs", signal, body);
      if (signal.aborted) return;
      location.hash = runHash(result.run_id);
      void refreshRuns();
    } catch (error) {
      if (!signal.aborted) showMessage($("form-error"), errorText(error, "시스템과 실행 조건을 확인하세요."));
    } finally {
      fields.disabled = false;
    }
  });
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
  if (["gold_error", "pred_error", "timeout", "generation"].includes(reason)) return "error";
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
  const first = grid.querySelector(".bubble");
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
    grid.removeEventListener("focusin", focus);
    grid.removeEventListener("keydown", keydown);
  };
}

function wrappedRows(grid) {
  const rows = new Map();
  for (const button of grid.querySelectorAll(".bubble")) {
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
  const connection = $("connection");
  const message = $("run-error");
  const label = job.system || id;
  title.textContent = label;
  $("run-model").textContent = payload.model ? ` · ${payload.model}` : "";
  showMessage($("run-id"), label === id ? "" : id);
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
    Object.assign(entry, {mark, reason, graded});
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
  keyboardGrid(sheet, () => wrappedRows(sheet));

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
    updateItem(event.id, event, event.phase === "evaluate", animate);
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

  renderRun();
  if (job.job_status === "done") return;
  source = new EventSource(`${endpoint}/events`);
  signal.addEventListener("abort", () => source.close(), {once: true});
  source.addEventListener("snapshot", ({data}) => {
    const snapshot = JSON.parse(data);
    if (!payload.summary || active(payload.job.job_status)) {
      for (const prediction of snapshot.predictions) updateItem(prediction.id, prediction, false);
      for (const previous of snapshot.progress) applyProgress(previous, false);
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
    ["시스템", "Benchmark Index", "EX · 95% CI", "유효 SQL", "p50 지연", "평균 토큰", "프롬프트 해시"], "리더보드");
  for (const run of leaders) {
    const row = body.insertRow();
    const name = run.system || run.run_id;
    const system = rowTitle(row, name);
    if (run.run_id !== name) system.append(element("span", "muted", run.run_id));
    const metrics = run.overall;
    row.insertCell().append(element("span", "score num", indexScore(metrics.benchmark_index)));
    const ex = row.insertCell();
    ex.append(element("span", "num", percentage(metrics.ex)));
    if (metrics.ex_ci_95) ex.append(element("span", "num muted", metrics.ex_ci_95.map(percentage).join("–")));
    row.insertCell().append(element("span", "num", percentage(metrics.valid_sql_rate)));
    const latency = metrics.latency_ms?.p50;
    row.insertCell().append(element("span", "num", Number.isFinite(latency) ? `${count(latency)} ms` : "—"));
    row.insertCell().append(element("span", "num", count(metrics.total_tokens?.mean)));
    const hash = row.insertCell();
    hash.className = "prompt-hash";
    hash.textContent = run.prompt_hash ? run.prompt_hash.slice(0, 10) : "—";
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

function renderMatrix(data, leaders) {
  const grid = $("matrix");
  const difficulty = $("matrix-difficulty");
  const host = $("matrix-host");
  const judgment = $("matrix-judgment");
  const winner = $("matrix-run");
  const previous = $("previous-page");
  const next = $("next-page");
  const position = $("page-position");
  const headers = ["문항", ...leaders.map((run) => run.label)];
  const cellFor = (row, run) => Object.hasOwn(row.cells, run.run_id) ? row.cells[run.run_id] : undefined;
  let page = 0;
  let filtered = data.matrix;
  let removeKeys = () => {};
  difficulty.replaceChildren(option("", "전체"), ...data.difficulties.map((name) => option(name, name)));
  const hosts = [...new Set(data.matrix.map((row) => row.db_host).filter(Boolean))].sort();
  host.replaceChildren(option("", "전체"), ...hosts.map((name) => option(name, name)));
  winner.replaceChildren(option("", "어느 실행이든"), ...leaders.map((run) => option(run.run_id, run.label)));
  renderLegend($("matrix-legend"), ["correct", "wrong", "error", "missing"]);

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
      columns[0].className = "question-column";
      columns.forEach((column, i) => {
        if (i > 0) {
          column.className = "run-column";
          column.title = leaders[i - 1].run_id;
        }
      });
      const keys = visible.map((item) => {
        const row = body.insertRow();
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
    filtered = data.matrix.filter((row) => {
      if (difficulty.value && row.difficulty !== difficulty.value) return false;
      if (host.value && row.db_host !== host.value) return false;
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

async function download(ids, format, signal, button) {
  button.disabled = true;
  showMessage($("export-error"));
  try {
    const response = await request(resultsURL("export", ids, {format}), {signal});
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
  if (!ids.length) {
    showPageMessage("결과 비교", "실행 기록에서 채점이 끝난 실행을 선택한 뒤 ‘선택한 실행 비교’를 누르세요.");
    return;
  }
  showPageMessage("결과 비교", "채점 결과를 불러오는 중입니다.");
  const data = await get(resultsURL("compare", ids), signal);
  if (signal.aborted) return;
  useTemplate("compare-view");
  const systemCounts = new Map();
  for (const {system} of data.leaderboard) systemCounts.set(system, (systemCounts.get(system) ?? 0) + 1);
  const leaders = data.leaderboard
    .map((run) => ({...run, label: systemCounts.get(run.system) > 1 ? run.label : run.system || run.run_id}))
    .sort((a, b) => (b.overall.benchmark_index ?? -1) - (a.overall.benchmark_index ?? -1));
  $("compare-count").append("실행 ", element("span", "num", count(leaders.length)), "개 비교");
  for (const format of ["xlsx", "csv"]) {
    const button = $(`export-${format}`);
    button.addEventListener("click", () => void download(ids, format, signal, button));
  }
  renderLeaderboard(leaders);
  renderBars(data, leaders);
  renderMatrix(data, leaders);
  renderMismatches(data, leaders);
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
  if (execution?.error) section.append(element("p", "error", execution.error));
  return section;
}

function populateDetail(item, mark, reason) {
  const body = $("detail-body");
  const context = [item.difficulty, item.db_host].filter(Boolean).join(" · ");
  body.replaceChildren(element("p", "muted", context), element("h3", "", item.question || "문항 상세"),
    element("p", "detail-verdict", verdict(mark, reason)));
  const gold = item.gold_sql || "";
  const pred = item.pred_sql || "";
  const [left, right] = changedTokens(gold, pred);
  const sql = element("section");
  sql.className = "sql-pair";
  sql.setAttribute("aria-label", "정답 SQL과 예측 SQL 비교");
  sql.append(sqlColumn("정답 SQL", gold, item.gold_exec, ...left),
    sqlColumn("예측 SQL", pred, item.pred_exec, ...right));
  body.append(sql);
  if (item.error) body.append(element("p", "message error", item.error));
  const tools = element("section");
  tools.append(element("h3", "", "툴 호출"));
  if (item.trace?.tool_calls?.length) {
    const list = element("ol", "tool-timeline");
    for (const call of item.trace.tool_calls) {
      const step = element("li");
      step.append(element("strong", "", call.name || "툴 이름 미기록"));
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
    populateDetail(item, mark, reason);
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
  if (detail.open) detail.close();
  routeController?.abort();
  routeController = new AbortController();
  const {signal} = routeController;
  const [path, query] = (location.hash || "#/new").split("?", 2);
  const title = path === "#/compare" ? "결과 비교" : path.startsWith("#/run/") ? "실행 기록" : "새 평가";
  document.title = `${title} · NL2SQL 채점`;
  $("new-tab").removeAttribute("aria-current");
  $("compare-tab").removeAttribute("aria-current");
  updateResume = () => {};
  liveRun = null;
  if (path === "#/new") $("new-tab").setAttribute("aria-current", "page");
  if (path === "#/compare") {
    $("compare-tab").setAttribute("aria-current", "page");
    $("compare-tab").href = location.hash;
  }
  renderHistory();

  try {
    if (path === "#/new") {
      await newView(signal);
    } else if (path.startsWith("#/run/")) {
      await runView(decodeURIComponent(path.slice("#/run/".length)), signal);
    } else if (path === "#/compare") {
      const ids = new URLSearchParams(query).get("runs")?.split(",").filter(Boolean) || [];
      await compareView([...new Set(ids)], signal);
    } else {
      showPageMessage("페이지를 찾을 수 없습니다", "위 메뉴에서 ‘새 평가’ 또는 ‘결과 비교’를 선택하세요.", true);
    }
  } catch (error) {
    if (!signal.aborted) showPageMessage(title, errorText(error, "실행 기록과 주소를 확인하세요."), true);
  }
}

$("compare-selected").addEventListener("click", () => {
  if (selected.size) {
    location.hash = compareHash([...selected]);
    if (narrow.matches) history.open = false;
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
window.addEventListener("hashchange", () => {
  window.scrollTo(0, 0);
  main.focus({preventScroll: true});
  void showRoute();
});
void showRoute();
void refreshRuns();
setInterval(() => void refreshRuns(), 3000);
