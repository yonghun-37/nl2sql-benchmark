import {$, button, count, element, get, option, post, request, showMessage} from "./ui.js";
import {snapshotDate} from "./gold-view.js";

const endpoint = "/api/golden";
const pageSize = 40;
const badges = {
  snapshot_missing: "스냅샷 없음", zero_rows: "결과 0행", nondeterministic: "불안정",
  volatile_sql: "now() 사용", all_wrong: "모든 모델 오답", changed: "수정됨",
};
const warnings = {
  zero_rows: "결과 0행", nondeterministic: "반복 실행 결과가 다릅니다.",
  volatile_sql: "now() 등 실행 시점에 따라 달라지는 함수를 사용합니다.", many_rows: "결과가 10,000행을 초과합니다.",
};
const outcomes = {
  correct: ["○", "정답"], wrong: ["╱", "오답"], error: ["×", "오류"],
  unsubmitted: ["–", "미제출"], pending: ["–", "채점 결과 없음"],
};
const keywords = new Set((
  "SELECT DISTINCT WITH AS FROM FINAL PREWHERE WHERE GROUP BY HAVING ORDER ASC DESC LIMIT OFFSET " +
  "JOIN INNER LEFT RIGHT FULL OUTER CROSS ANY ALL SEMI ANTI ASOF USING ON UNION INTERSECT EXCEPT " +
  "AND OR NOT IN IS NULL LIKE ILIKE BETWEEN CASE WHEN THEN ELSE END OVER PARTITION WINDOW " +
  "ROWS RANGE UNBOUNDED PRECEDING FOLLOWING CURRENT ROW NULLS FIRST LAST ARRAY SETTINGS FORMAT " +
  "TRUE FALSE TOTALS ROLLUP CUBE ASCENDING DESCENDING QUALIFY"
).split(" "));
const tokens = /(?<comment>--[^\n]*|\/\/[^\n]*|#[! ][^\n]*|\/\*[\s\S]*?(?:\*\/|$))|(?<string>'(?:''|\\[\s\S]|[^'\\])*(?:'|$)|"(?:""|\\[\s\S]|[^"\\])*(?:"|$)|`(?:``|\\[\s\S]|[^`\\])*(?:`|$))|(?<number>\b(?:0x[\da-f]+|0b[01]+|\d+(?:\.\d+)?(?:e[+-]?\d+)?)\b)|(?<word>[a-z_][\w$]*)|\s+|[^]/gi;

function highlight(sql, target) {
  const fragment = document.createDocumentFragment();
  for (const match of sql.matchAll(tokens)) {
    const [text] = match;
    const {comment, string, number, word} = match.groups;
    const kind = comment ? "comment" : string ? "string" : number ? "number" :
      word && keywords.has(word.toUpperCase()) ? "keyword" :
      word && sql.slice(match.index + word.length).trimStart().startsWith("(") ? "function" : "";
    fragment.append(kind ? element("span", `sql-${kind}`, text) : text);
  }
  // A trailing empty line needs the same line box as in the textarea.
  fragment.append("\n");
  target.replaceChildren(fragment);
}

function resultTable(preview) {
  const wrap = element("div", "table-scroll");
  wrap.tabIndex = 0;
  wrap.setAttribute("role", "region");
  wrap.setAttribute("aria-label", "결과 미리보기");
  const table = element("table", "golden-result-table");
  wrap.append(table);
  const header = table.createTHead().insertRow();
  preview.columns.forEach((column, index) => {
    const cell = element("th", "", column);
    cell.scope = "col";
    if (preview.column_types[index]) cell.append(element("span", "muted num", preview.column_types[index]));
    header.append(cell);
  });
  const body = table.createTBody();
  for (const values of preview.rows) {
    const row = body.insertRow();
    for (const value of values) row.insertCell().textContent = value ?? "NULL";
  }
  return wrap;
}

export async function goldenView(signal, setGuard) {
  let state = await get(endpoint, signal);
  if (signal.aborted) return;
  $("main").replaceChildren($("golden-view").content.cloneNode(true));

  const search = $("golden-search");
  const difficulty = $("golden-filter-difficulty");
  const host = $("golden-filter-host");
  const list = $("golden-items");
  const form = $("golden-form");
  const inputs = {
    id: $("golden-id"), question: $("golden-question"), difficulty: $("golden-difficulty"),
    db_host: $("golden-host"), gold_sql: $("golden-sql"),
  };
  const {gold_sql: sql} = inputs;
  const mirror = $("golden-highlight");
  const lines = $("golden-lines");
  const dialog = $("golden-confirm");
  const session = sessionStorage.getItem("nlb-golden-session") || crypto.randomUUID();
  sessionStorage.setItem("nlb-golden-session", session);
  const fields = () => Object.fromEntries(Object.entries(inputs).map(([name, input]) => [name, input.value]));
  const discard = () => !dirty() || window.confirm("저장하지 않은 골든셋 변경사항을 버리시겠습니까?");
  const status = (message) => showMessage($("golden-status"), message);
  const failure = (error) => showMessage($("golden-error"), error?.message);
  const itemUrl = (id, extra = {}) => `${endpoint}?${new URLSearchParams({qid: id, ...extra})}`;
  const sort = (values) => [...new Set(values)].sort((a, b) => a.localeCompare(b, "ko"));

  let selected;
  let baseline;
  let trial;
  let editedNew = false;
  let working = false;
  let visible = [];
  let page = 0;
  let cursor = -1;
  let saveAction;
  let source;

  function dirty() {
    return editedNew || Boolean(baseline && Object.entries(fields()).some(([key, value]) => value !== baseline[key]));
  }

  function controls() {
    const readonly = working || state.readonly;
    $("golden-add").disabled = readonly;
    $("golden-reload").disabled = working;
    $("golden-refresh").disabled = readonly || Boolean(source) || dirty();
    $("golden-delete").disabled = readonly;
    $("golden-save").disabled = readonly || !dirty();
    $("golden-format").disabled = readonly || !sql.value.trim();
    $("golden-run").disabled = working || !sql.value.trim() || !inputs.db_host.value.trim();
    inputs.difficulty.disabled = readonly;
    for (const input of [inputs.id, inputs.question, inputs.db_host, sql]) input.readOnly = readonly;
  }

  function syncScroll() {
    mirror.scrollTop = lines.scrollTop = sql.scrollTop;
    mirror.scrollLeft = sql.scrollLeft;
  }

  function drawCode() {
    highlight(sql.value, mirror);
    lines.textContent = sql.value.split("\n").map((_, index) => index + 1).join("\n") + "\n";
    syncScroll();
  }

  function drawResult() {
    const target = $("golden-result-body");
    target.replaceChildren();
    const result = trial || selected?.result;
    if (!result) {
      target.append(element("p", "muted", "저장된 스냅샷 결과가 없습니다."));
      return;
    }
    const parts = [result.snapshot_id ? `스냅샷 ${result.snapshot_id}` : "실행 미리보기"];
    if (result.ok) parts.push(`${count(result.row_count)}행`);
    parts.push(`${count(result.ms)} ms`, snapshotDate(result.executed_at));
    target.append(element("p", "muted golden-result-meta", parts.join(" · ")));
    if (!trial && (selected.changed || sql.value !== baseline.gold_sql || inputs.db_host.value !== baseline.db_host)) {
      target.append(element("p", "hint", "수정되기 전의 스냅샷 결과입니다."));
    }
    const order = result.has_order_by === undefined ? "" :
      `최상위 ORDER BY ${result.has_order_by ? "있음" : "없음"} · `;
    target.append(element("p", "hint", order + (result.order_sensitive ? "채점 시 행 순서 비교" : "채점 시 행 순서 무시")));
    if (result.error) target.append(element("p", "error", result.error));
    for (const warning of result.warnings) {
      if (warnings[warning]) target.append(element("p", "hint golden-warning", warnings[warning]));
    }
    if (result.preview?.columns.length) target.append(resultTable(result.preview));
  }

  function drawHistory(target, rows) {
    target.replaceChildren();
    if (!rows.length) target.append(element("p", "muted empty", "이 문항의 평가 기록이 없습니다."));
    for (const row of rows) {
      const item = element("details", "golden-history-row");
      const heading = element("summary");
      const [mark, label] = outcomes[row.outcome] || outcomes.pending;
      const symbol = element("span", "golden-mark num", mark);
      symbol.setAttribute("aria-label", label);
      symbol.title = label;
      heading.append(symbol, element("span", "", row.system || row.run_id),
        element("span", "muted num", row.date ? snapshotDate(row.date) : "—"));
      if (row.different_gold) heading.append(element("span", "ledger-difference", "골든셋 다름"));
      const link = element("a", "muted", "실행 보기");
      link.href = `#/run/${encodeURIComponent(row.run_id)}`;
      item.append(heading, element("pre", "num", row.pred_sql || "제출된 SQL이 없습니다."), link);
      target.append(item);
    }
  }

  function drawList() {
    const term = search.value.trim().toLocaleLowerCase();
    visible = state.items.filter((item) =>
      (!difficulty.value || difficulty.value === item.difficulty) && (!host.value || host.value === item.db_host) &&
      (!term || [item.id, item.question, item.gold_sql].some((text) => text.toLocaleLowerCase().includes(term))));
    const pages = Math.max(1, Math.ceil(visible.length / pageSize));
    page = Math.min(page, pages - 1);
    list.replaceChildren();
    for (const [offset, item] of visible.slice(page * pageSize, (page + 1) * pageSize).entries()) {
      const index = page * pageSize + offset;
      const row = element("li");
      const entry = button(null, "golden-entry");
      entry.dataset.id = item.id;
      entry.setAttribute("aria-pressed", String(selected?.id === item.id));
      const id = element("span", "num golden-id", item.id);
      id.title = item.id;
      const itemHost = element("span", "num", item.db_host);
      itemHost.title = item.db_host;
      const question = element("span", "", item.question);
      question.title = item.question;
      entry.append(id, element("span", "", item.difficulty), itemHost, question);
      if (item.badges.length) {
        const group = element("span", "golden-badges");
        for (const badge of item.badges) group.append(element("span", "prompt-badge", badges[badge]));
        entry.append(group);
      }
      entry.addEventListener("focus", () => { cursor = index; });
      entry.addEventListener("click", () => {
        if (selected?.id !== item.id && !working && discard()) void act(() => open(item.id, true));
      });
      row.append(entry);
      list.append(row);
    }
    $("golden-count").textContent = `${count(visible.length)} / ${count(state.items.length)}`;
    $("golden-empty").hidden = Boolean(visible.length);
    $("golden-prev").disabled = page === 0;
    $("golden-next").disabled = page + 1 === pages;
    $("golden-pages").hidden = pages === 1;
    $("golden-page").textContent = `${count(page + 1)} / ${count(pages)}`;
    drawDirty();
  }

  function drawDirty() {
    const changed = dirty();
    $("golden-tab-dirty").hidden = !changed;
    $("golden-add").textContent = editedNew ? "문항 추가 ●" : "문항 추가";
    const entry = list.querySelector('[aria-pressed="true"] .golden-id');
    const marker = entry?.querySelector(".golden-dirty");
    if (marker && !changed) marker.remove();
    if (entry && !marker && changed) {
      const dot = element("span", "golden-dirty", "●");
      dot.setAttribute("aria-label", "저장하지 않은 변경사항");
      entry.append(dot);
    }
    controls();
  }

  function fill(item, isNew = false) {
    selected = item;
    editedNew = isNew;
    trial = undefined;
    baseline = undefined;
    form.hidden = !item;
    $("golden-select-note").hidden = Boolean(item);
    $("golden-result").hidden = !item;
    $("golden-history").hidden = !item || isNew;
    if (item) {
      $("golden-item-title").textContent = isNew ? "새 문항" : item.id;
      $("golden-new-id").hidden = !isNew;
      $("golden-delete").hidden = isNew;
      const choices = new Set(state.difficulties);
      if (item.difficulty) choices.add(item.difficulty);
      inputs.difficulty.replaceChildren(...Array.from(choices, (name) => option(name, name)));
      for (const [name, input] of Object.entries(inputs)) input.value = item[name];
      baseline = fields();
      const extra = $("golden-extra");
      const details = Object.entries(item.extra);
      extra.hidden = !details.length;
      extra.querySelector("dl").replaceChildren(...details.flatMap(([key, value]) => [
        element("dt", "num", key), element("dd", "num", typeof value === "string" ? value : JSON.stringify(value)),
      ]));
      drawCode();
      drawResult();
    }
    drawList();
  }

  async function open(id, focus = false) {
    const item = await get(itemUrl(id), signal);
    if (signal.aborted) return;
    if (item.revision !== state.revision) throw new Error("파일이 다른 곳에서 바뀌었습니다. 다시 불러오세요.");
    fill(item);
    if (focus) list.querySelector('[aria-pressed="true"]')?.focus({preventScroll: true});
    const target = $("golden-history-body");
    target.textContent = "평가 기록을 불러오는 중입니다.";
    get(itemUrl(id, {include_history: true}), signal).then((rows) => {
      if (!signal.aborted && selected === item) drawHistory(target, rows);
    }).catch((error) => {
      if (!signal.aborted && selected === item) target.textContent = error.message;
    });
  }

  function filterOptions(input, options, first) {
    const value = input.value;
    input.replaceChildren(option("", first), ...options.map((name) => option(name, name)));
    input.value = options.includes(value) ? value : "";
  }

  function drawState() {
    filterOptions(difficulty, sort([...state.difficulties, ...state.items.map((item) => item.difficulty)]), "모든 난이도");
    filterOptions(host, sort(state.items.map((item) => item.db_host)), "모든 호스트");
    const errors = $("golden-errors");
    errors.replaceChildren();
    errors.hidden = !state.readonly;
    if (state.readonly) {
      const problems = element("ul");
      for (const error of state.errors) problems.append(element("li", "", error));
      errors.append(element("p", "", "골든셋을 읽기 전용으로 열었습니다. 파일을 수정한 뒤 다시 불러오세요."), problems);
    }
    $("golden-refresh-notice").hidden = !state.refresh_needed;
    drawList();
  }

  async function reload(id) {
    const latest = await get(endpoint, signal);
    if (signal.aborted) return;
    state = latest;
    drawState();
    if (state.items.some((item) => item.id === id)) await open(id);
    else if (state.items.length) await open(state.items[0].id);
    else fill(undefined);
  }

  async function act(action) {
    if (working) return;
    working = true;
    controls();
    failure();
    status();
    try {
      await action();
    } catch (error) {
      if (!signal.aborted) failure(error);
    } finally {
      working = false;
      if (!signal.aborted) controls();
    }
  }

  function confirm(title, message, verb, action) {
    $("golden-confirm-title").textContent = title;
    $("golden-confirm-message").textContent = message;
    $("golden-confirm-action").textContent = verb;
    dialog.returnValue = "";
    saveAction = action;
    dialog.showModal();
  }

  function watch(job) {
    source = new EventSource(`/api/gold/events/${encodeURIComponent(job.job_id)}`);
    controls();
    status("정답 스냅샷 갱신 중…");
    const progress = ({done, total}) => status(`정답 스냅샷 갱신 중 · ${count(done)}/${count(total)}문항`);
    const consume = async ({data}) => {
      const record = JSON.parse(data);
      if (["queued", "running"].includes(record.job_status)) {
        if (record.progress?.length) progress(record.progress.at(-1));
        return;
      }
      source?.close();
      source = undefined;
      controls();
      if (record.job_status === "done") {
        try {
          if (!dirty() && !working) await act(() => reload(selected?.id));
          else if (!signal.aborted) {
            const latest = await get(endpoint, signal);
            if (!signal.aborted && latest.revision === state.revision) {
              state = latest;
              drawState();
            }
          }
          if (!signal.aborted) status("정답 스냅샷을 갱신했습니다.");
        } catch (error) {
          if (!signal.aborted) failure(error);
        }
      } else {
        status();
        failure(new Error(record.error || "스냅샷 갱신이 중단됐습니다."));
      }
    };
    for (const kind of ["snapshot", "status"]) source.addEventListener(kind, consume);
    source.addEventListener("progress", ({data}) => progress(JSON.parse(data)));
    source.addEventListener("error", () => {
      source?.close();
      source = undefined;
      controls();
      status();
      failure(new Error("스냅샷 작업 상태를 연결할 수 없습니다. 다시 불러오세요."));
    });
  }

  setGuard(() => !working && discard());
  window.addEventListener("beforeunload", (event) => {
    if (dirty()) {
      event.preventDefault();
      event.returnValue = "";
    }
  }, {signal});
  signal.addEventListener("abort", () => {
    source?.close();
    $("golden-tab-dirty").hidden = true;
  }, {once: true});

  document.addEventListener("keydown", (event) => {
    if (event.key === "/" && !event.ctrlKey && !event.metaKey && !event.altKey &&
        !event.target.closest?.("input, textarea, select, [contenteditable]") && !dialog.open) {
      event.preventDefault();
      search.focus();
    }
  }, {signal});
  const move = (event) => {
    if (!["ArrowDown", "ArrowUp", "Enter"].includes(event.key) || !visible.length) return;
    if (event.key === "Enter" && event.currentTarget === list) return;
    event.preventDefault();
    const step = event.key === "ArrowDown" ? 1 : -1;
    const next = event.key === "Enter" ? Math.max(0, cursor) : Math.max(0, Math.min(visible.length - 1, cursor + step));
    if (event.key === "Enter") {
      if (visible[next].id !== selected?.id && !working && discard()) void act(() => open(visible[next].id));
    } else {
      const nextPage = Math.floor(next / pageSize);
      if (page !== nextPage) {
        page = nextPage;
        drawList();
      }
      list.children[next % pageSize]?.firstElementChild.focus();
    }
  };
  search.addEventListener("keydown", move);
  list.addEventListener("keydown", move);
  for (const control of [search, difficulty, host]) control.addEventListener("input", () => {
    cursor = -1;
    page = 0;
    drawList();
  });
  for (const [id, step] of [["golden-prev", -1], ["golden-next", 1]]) {
    $(id).addEventListener("click", () => {
      page += step;
      cursor = page * pageSize;
      drawList();
      list.firstElementChild?.firstElementChild.focus();
    });
  }

  form.addEventListener("input", (event) => {
    trial = undefined;
    if (event.target === sql) drawCode();
    drawResult();
    drawDirty();
  });
  sql.addEventListener("scroll", syncScroll);
  sql.addEventListener("keydown", (event) => {
    if (event.key === "Tab" && !event.shiftKey && !sql.readOnly) {
      event.preventDefault();
      sql.setRangeText("  ", sql.selectionStart, sql.selectionEnd, "end");
      sql.dispatchEvent(new Event("input", {bubbles: true}));
    }
  });
  $("golden-reload").addEventListener("click", () => {
    if (discard()) void act(async () => {
      await reload(selected?.id);
      if (state.job && !source) watch(state.job);
    });
  });
  $("golden-add").addEventListener("click", () => {
    if (!discard()) return;
    failure();
    fill({id: "", question: "", difficulty: state.difficulties[0] || "", db_host: "", gold_sql: "", extra: {}}, true);
    inputs.id.focus();
  });
  $("golden-format").addEventListener("click", () => void act(async () => {
    const formatted = await post(`${endpoint}/format`, signal, {gold_sql: sql.value});
    if (signal.aborted || sql.value === formatted.gold_sql) return;
    sql.value = formatted.gold_sql;
    sql.dispatchEvent(new Event("input", {bubbles: true}));
  }));
  $("golden-run").addEventListener("click", () => void act(async () => {
    status("읽기 전용으로 두 번 실행하는 중…");
    try {
      trial = await post(`${endpoint}/run-sql`, signal, {gold_sql: sql.value, db_host: inputs.db_host.value});
      if (!signal.aborted) drawResult();
    } finally {
      if (!signal.aborted) status();
    }
  }));
  $("golden-refresh").addEventListener("click", () => void act(async () => {
    const job = await post(`${endpoint}/refresh`, signal, {revision: state.revision});
    if (!signal.aborted) watch(job);
  }));
  dialog.addEventListener("close", () => {
    if (dialog.returnValue === "confirm") void act(saveAction);
    saveAction = undefined;
  });

  form.addEventListener("submit", (event) => {
    event.preventDefault();
    if (!dirty() || working || state.readonly) return;
    const pending = fields();
    const save = async () => {
      const body = editedNew ? pending : Object.fromEntries(
        Object.entries(pending).filter(([key, value]) => baseline[key] !== value));
      const response = await request(editedNew ? endpoint : itemUrl(selected.id), {
        method: editedNew ? "POST" : "PUT", signal,
        json: {...body, session, revision: editedNew ? state.revision : selected.revision},
      });
      const saved = await response.json();
      if (signal.aborted) return;
      selected = {...selected, ...pending, id: saved.id, revision: saved.revision};
      editedNew = false;
      baseline = pending;
      drawDirty();
      await reload(saved.id);
      status("골든셋을 저장했습니다.");
    };
    if (trial?.ok) void act(save);
    else confirm("문항 저장", "실행 확인 안 됨. 현재 수정 내용으로 골든셋을 저장하시겠습니까?", "확인하고 저장", save);
  });
  $("golden-delete").addEventListener("click", () => confirm(
    "문항 삭제", `${selected.id} 문항을 골든셋에서 삭제하시겠습니까?`, "삭제", async () => {
      await request(itemUrl(selected.id, {revision: selected.revision, session}), {method: "DELETE", signal});
      if (signal.aborted) return;
      fill(undefined);
      await reload();
      if (!signal.aborted) status("문항을 삭제했습니다.");
    },
  ));

  drawState();
  if (state.items.length) await act(() => open(state.items[0].id));
  if (!signal.aborted && state.job) watch(state.job);
}
