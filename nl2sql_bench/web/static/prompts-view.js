import {$, button, count, element, errorText, get, option, post, request, showMessage} from "./ui.js";
import {leakageBadge, renderPromptDiff} from "./prompt-diff.js";

export const promptURL = (path) => `/api/prompts?${new URLSearchParams({path})}`;
const kindNames = {llm_only: "LLM 단독", llm_mcp: "LLM + MCP", any: "모든 유형"};

export async function promptsView(signal, setGuard) {
  let entries = await get("/api/prompts?include_archived=true", signal);
  if (signal.aborted) return;
  $("main").replaceChildren($("prompts-view").content.cloneNode(true));

  const form = $("prompt-editor");
  const controls = Object.fromEntries(["name", "kind", "description", "text", "note"]
    .map((key) => [key, $(`library-${key}`)]));
  const versionPicker = $("library-version");
  const save = $("library-save");
  const duplicate = $("library-copy");
  const archive = $("library-archive");
  const purge = $("library-purge");
  const previous = $("library-previous");
  const diff = $("library-diff");
  const status = $("library-status");
  const issues = $("library-issues");
  const text = controls.text;
  const mirror = $("library-highlight");
  const gutter = $("library-lines");
  let selected;
  let version;
  let baseline;
  let loadRequest;
  let lintRequest;
  let lintTimer;
  let lintErrors = false;
  let saving = false;
  const draft = () => Object.fromEntries(Object.entries(controls).map(([key, input]) => [key, input.value]));
  const dirty = () => baseline !== undefined && JSON.stringify(draft()) !== baseline;
  const canLeave = () => !dirty() || window.confirm("저장하지 않은 프롬프트 변경사항을 버리시겠습니까?");
  setGuard(canLeave);
  window.addEventListener("beforeunload", (event) => {
    if (dirty()) {
      event.preventDefault();
      event.returnValue = "";
    }
  }, {signal});
  signal.addEventListener("abort", () => clearTimeout(lintTimer), {once: true});

  function drawList() {
    for (const [id, match] of [
      ["library-builtin", (entry) => entry.builtin],
      ["library-custom", (entry) => !entry.builtin && !entry.archived],
      ["library-archived", (entry) => entry.archived],
    ]) {
      const list = $(id);
      const group = entries.filter(match);
      list.replaceChildren();
      if (!group.length && id === "library-custom") list.append(element("li", "muted", "저장된 프롬프트가 없습니다."));
      if (id === "library-archived") $("library-archive-group").hidden = !group.length;
      for (const entry of group) {
        const row = element("li");
        const select = button(entry.name, "prompt-entry");
        select.setAttribute("aria-pressed", String(selected?.path === entry.path));
        const meta = [kindNames[entry.kind], entry.latest_version ? `v${entry.latest_version}` : "", `실행 ${count(entry.run_count)}회`];
        select.append(element("span", "muted", meta.filter(Boolean).join(" · ")));
        if (entry.leakage_suspected) select.append(leakageBadge());
        select.addEventListener("click", () => {
          if (!saving && canLeave()) void open(entry);
        });
        row.append(select);
        list.append(row);
      }
    }
  }

  function syncScroll() {
    mirror.scrollLeft = text.scrollLeft;
    mirror.scrollTop = text.scrollTop;
    gutter.scrollTop = text.scrollTop;
  }

  function highlight() {
    const value = text.value;
    mirror.replaceChildren(...value.split(/(\{(?:db_host|reference_date|question|schema)\})/g)
      .map((part, index) => index % 2 ? element("mark", "", part) : document.createTextNode(part)), "\n");
    gutter.textContent = value.split("\n").map((_, index) => index + 1).join("\n") + "\n";
    syncScroll();
    const chars = Array.from(value).length;
    $("library-count").textContent = `${count(chars)}자 · 약 ${count(Math.round(chars / 3.5))}토큰`;
  }

  function showIssues(list) {
    issues.replaceChildren(...list.map(({message, severity}) =>
      element("li", `lint-${severity}`, message)));
    if (!list.length) issues.append(element("li", "muted", "검사 결과 이상 없음"));
    lintErrors = list.some(({severity}) => severity === "error");
    save.disabled = saving || lintErrors || !dirty();
  }

  function scheduleLint() {
    clearTimeout(lintTimer);
    lintRequest?.abort();
    lintRequest = new AbortController();
    const lintSignal = AbortSignal.any([signal, lintRequest.signal]);
    lintTimer = setTimeout(async () => {
      const {text, kind} = draft();
      try {
        const result = await post("/api/prompts/lint", lintSignal, {text, kind});
        if (lintSignal.aborted) return;
        $("library-preview-context").textContent = [
          result.db_host && `DB 호스트 ${result.db_host}`,
          result.reference_date && `데이터 기준일 ${result.reference_date}`,
        ].filter(Boolean).join(" · ");
        $("library-preview").textContent = result.preview;
        showIssues(result.issues);
      } catch (error) {
        if (!lintSignal.aborted) showIssues([{message: errorText(error, "골든셋 설정을 확인하세요."), severity: "warning"}]);
      }
    }, 230);
  }

  async function open(entry, requested = entry?.latest_version, copy = null) {
    loadRequest?.abort();
    loadRequest = new AbortController();
    const openSignal = AbortSignal.any([signal, loadRequest.signal]);
    showMessage(status);
    form.disabled = true;
    let payload = copy;
    try {
      if (entry) {
        payload = await get(promptURL(requested ? `${entry.path}@${requested}` : entry.path), openSignal);
      }
      if (openSignal.aborted) return;
      selected = entry;
      version = requested;
      const readOnly = !!(entry?.builtin || entry?.archived || (entry && version !== entry.latest_version));
      const versionInfo = entry?.versions?.find((item) => item.version === version);
      controls.name.value = payload?.name ?? "";
      controls.kind.value = payload?.kind ?? "any";
      controls.description.value = entry?.description ?? copy?.description ?? "";
      controls.text.value = payload?.text ?? "";
      controls.note.value = readOnly ? versionInfo?.note ?? "" : "";
      for (const control of Object.values(controls)) {
        control.readOnly = readOnly;
        control.disabled = control === controls.kind && readOnly;
      }
      $("library-editor-heading").textContent = entry?.name ?? "새 프롬프트";
      $("library-editor-meta").textContent = entry?.builtin ? "기본 · 읽기 전용" :
        entry?.archived ? "보관됨 · 읽기 전용" : "";
      $("library-version-field").hidden = !entry?.versions?.length;
      versionPicker.replaceChildren(...(entry?.versions ?? []).slice().reverse().map((item) =>
        option(item.version, `v${item.version}${item.version === entry.latest_version ? " · 최신" : ""}`)));
      versionPicker.value = version ?? "";
      previous.hidden = !version || version < 2;
      diff.hidden = true;
      previous.setAttribute("aria-expanded", "false");
      duplicate.hidden = !entry?.builtin;
      archive.hidden = !entry || entry.builtin || entry.archived;
      purge.hidden = !entry?.archived || entry.run_count > 0;
      save.hidden = readOnly;
      baseline = JSON.stringify(copy ? {...draft(), name: "", text: ""} : draft());
      lintErrors = false;
      save.disabled = !dirty();
      highlight();
      drawList();
      scheduleLint();
    } catch (error) {
      if (!openSignal.aborted) showMessage(status, errorText(error, "프롬프트를 다시 선택하세요."));
    } finally {
      if (!openSignal.aborted) form.disabled = false;
    }
  }

  controls.text.addEventListener("scroll", syncScroll);
  form.addEventListener("input", () => {
    highlight();
    lintErrors = false;
    save.disabled = !dirty();
    scheduleLint();
  });
  $("library-new").addEventListener("click", () => {
    if (!saving && canLeave()) void open().then(() => controls.name.focus());
  });
  duplicate.addEventListener("click", () => {
    void open(null, undefined, {...draft(), name: `${controls.name.value} 복제본`}).then(() => controls.name.select());
  });
  versionPicker.addEventListener("change", () => {
    if (canLeave()) void open(selected, Number(versionPicker.value));
    else versionPicker.value = version;
  });
  previous.addEventListener("click", async () => {
    if (!diff.hidden) {
      diff.hidden = true;
      previous.setAttribute("aria-expanded", "false");
      return;
    }
    previous.disabled = true;
    const current = selected;
    const number = version;
    try {
      const prior = await get(promptURL(`${current.path}@${number - 1}`), signal);
      if (selected === current && version === number && !signal.aborted) {
        renderPromptDiff(diff, prior.text, text.value, `v${number - 1}`, dirty() ? "편집 중" : `v${number}`);
        previous.setAttribute("aria-expanded", "true");
      }
    } catch (error) {
      if (!signal.aborted) showMessage(status, errorText(error, "이전 버전을 확인하세요."));
    } finally {
      previous.disabled = false;
    }
  });

  async function mutate(method, path, body) {
    saving = form.disabled = save.disabled = true;
    showMessage(status);
    try {
      const response = await request(path, {signal, method, json: body});
      const saved = body ? await response.json() : null;
      baseline = JSON.stringify(draft());
      entries = await get("/api/prompts?include_archived=true", signal);
      if (signal.aborted) return;
      await open(entries.find((entry) => entry.id === (saved?.id ?? selected?.id)));
      showMessage(status, body ? `저장했습니다. (v${saved.latest_version})` : "프롬프트 목록을 업데이트했습니다.");
    } catch (error) {
      if (!signal.aborted) showMessage(status, errorText(error, "프롬프트와 저장 상태를 확인하세요."));
    } finally {
      saving = form.disabled = false;
      save.disabled = lintErrors || !dirty();
    }
  }

  $("library-form").addEventListener("submit", (event) => {
    event.preventDefault();
    if (save.disabled || save.hidden) return;
    const base = "/api/prompts";
    if (selected) void mutate("PUT", `${base}/${encodeURIComponent(selected.id)}`, draft());
    else void mutate("POST", base, draft());
  });
  archive.addEventListener("click", () => {
    if (canLeave() && window.confirm(`‘${selected.name}’ 프롬프트를 보관하시겠습니까?`)) {
      void mutate("DELETE", `/api/prompts/${encodeURIComponent(selected.id)}`);
    }
  });
  purge.addEventListener("click", () => {
    if (window.confirm(`‘${selected.name}’ 프롬프트의 모든 버전을 영구 삭제하시겠습니까?`)) {
      void mutate("DELETE", `/api/prompts/${encodeURIComponent(selected.id)}/purge?confirm=true`);
    }
  });
  await open(entries.find((entry) => !entry.builtin && !entry.archived) ?? entries.find((entry) => entry.builtin));
}
