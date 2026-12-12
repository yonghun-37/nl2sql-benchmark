import {
  $, button, checkLabel, count, element, errorText, get, option, post, settingsURL,
  showMessage, toolChoices, verify, verifyError,
} from "./ui.js";
import {snapshotDate} from "./gold-view.js";
import {questionPicker} from "./question-picker.js";

function modelPicker(connections, saved, signal, onChange) {
  const input = $("model-search");
  const list = $("model-options");
  const results = $("model-results");
  const warning = $("model-warning");
  const refresh = $("refresh-models");
  const errors = $("model-errors");
  let groups = [];
  let chosen = saved;
  let selection;
  let options = [];
  let cursor = -1;
  let query = "";

  function markOption(index) {
    options[cursor]?.node.removeAttribute("data-active");
    cursor = index;
    const node = options[cursor]?.node;
    if (node) {
      node.dataset.active = "";
      input.setAttribute("aria-activedescendant", node.id);
      node.scrollIntoView({block: "nearest"});
    } else input.removeAttribute("aria-activedescendant");
  }

  function close() {
    markOption(-1);
    list.hidden = true;
    input.setAttribute("aria-expanded", "false");
    showMessage(results);
    input.value = selection?.name ?? chosen?.model_id ?? "";
    query = "";
  }

  function resolveChoice() {
    const group = groups.find(({id}) => id === chosen?.connection_id);
    const model = group?.models.find(({id}) => id === chosen?.model_id);
    selection = model ? {connection_id: group.id, model_id: model.id, name: model.name} : null;
    const connection = connections.find(({id}) => id === chosen?.connection_id);
    let message = "";
    if (chosen && !selection) {
      if (!connection?.enabled) message = `저장된 모델 연결 ‘${connection?.name ?? chosen.connection_id}’을 사용할 수 없습니다. 사용할 모델을 다시 선택하세요.`;
      else if (group?.error) message = `저장된 모델 ‘${chosen.model_id}’을 확인할 수 없습니다. 연결을 확인한 뒤 새로고침하세요.`;
      else message = `현재 모델 목록에 ‘${chosen.model_id}’이 없습니다. 사용할 모델을 다시 선택하세요.`;
    }
    showMessage(warning, message);
    input.setAttribute("aria-invalid", String(!!message));
    onChange(selection);
  }

  function choose(item) {
    chosen = {connection_id: item.connection, model_id: item.model.id};
    resolveChoice();
    close();
  }

  function open() {
    markOption(-1);
    options = [];
    const term = query.trim().toLocaleLowerCase();
    const fragment = document.createDocumentFragment();
    for (const group of groups) {
      const groupMatches = group.name.toLocaleLowerCase().includes(term);
      const matches = group.models.filter((model) =>
        groupMatches || model.name.toLocaleLowerCase().includes(term));
      if (!matches.length) continue;
      const wrapper = element("li", "model-group");
      wrapper.setAttribute("role", "presentation");
      const label = element("span", "muted", group.name);
      label.id = `model-group-${options.length}`;
      label.setAttribute("aria-hidden", "true");
      const choices = element("ul", "plain-list");
      choices.setAttribute("role", "group");
      choices.setAttribute("aria-labelledby", label.id);
      for (const model of matches) {
        const node = element("li", "model-option", model.name);
        node.id = `model-option-${options.length}`;
        node.setAttribute("role", "option");
        node.setAttribute("aria-selected", String(selection?.connection_id === group.id && selection?.model_id === model.id));
        const item = {node, connection: group.id, model};
        node.addEventListener("mousedown", (event) => event.preventDefault());
        node.addEventListener("click", () => choose(item));
        options.push(item);
        choices.append(node);
      }
      wrapper.append(label, choices);
      fragment.append(wrapper);
    }
    list.replaceChildren(fragment);
    list.hidden = !options.length;
    input.setAttribute("aria-expanded", String(!list.hidden));
    showMessage(results, options.length ? `검색 결과 ${count(options.length)}개` : "검색 조건에 맞는 모델이 없습니다.");
  }

  input.addEventListener("focus", () => { input.select(); open(); });
  input.addEventListener("click", () => { if (list.hidden) open(); });
  input.addEventListener("blur", close);
  input.addEventListener("input", () => { query = input.value; open(); });
  input.addEventListener("keydown", (event) => {
    if (event.isComposing) return;
    if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.preventDefault();
      if (list.hidden) open();
      if (!options.length) return;
      const last = options.length - 1;
      const next = event.key === "ArrowDown" ? Math.min(last, cursor + 1) :
        cursor < 0 ? last : Math.max(0, cursor - 1);
      markOption(next);
    } else if (event.key === "Enter") {
      event.preventDefault();
      if (cursor >= 0 && !list.hidden) choose(options[cursor]);
      else if (list.hidden) open();
    } else if (event.key === "Escape" && (!list.hidden || query)) {
      event.preventDefault();
      close();
    }
  });

  async function load(force = false) {
    if (refresh.disabled) return;
    refresh.disabled = true;
    input.disabled = true;
    showMessage(results, "모델 목록을 확인하는 중입니다.");
    try {
      const payload = await get(force ? "/api/models?refresh=1" : "/api/models", signal);
      if (signal.aborted) return;
      groups = payload.connections;
      errors.replaceChildren(...groups.filter(({error}) => error)
        .map(({name, error}) => element("li", "", `${name} · ${verifyError(error)}`)));
      errors.hidden = !errors.children.length;
      resolveChoice();
      close();
      if (!groups.some(({models}) => models.length)) {
        showMessage(results, "선택할 수 있는 모델이 없습니다. 설정에서 연결과 모델 ID 필터를 확인하세요.");
      }
    } catch (error) {
      if (!signal.aborted) showMessage(results, errorText(error, "모델 목록을 새로고침하세요."));
    } finally {
      refresh.disabled = false;
      input.disabled = false;
    }
  }

  if (!connections.some(({enabled}) => enabled)) {
    const empty = $("no-connections");
    if (connections.length) {
      empty.firstElementChild.textContent = "사용 중인 모델 연결이 없습니다. 설정에서 연결을 켜세요.";
      empty.querySelector("a").textContent = "설정 열기";
      empty.querySelector("a").href = "#/settings";
    }
    empty.hidden = false;
    input.closest(".model-picker").hidden = !saved;
    input.disabled = refresh.disabled = true;
    resolveChoice();
    close();
  } else {
    close();
    refresh.addEventListener("click", () => void load(true));
    void load();
  }
}

function mcpPicker(servers, saved, signal, onChange) {
  const root = $("evaluation-mcp");
  const remaining = new Map((saved ?? []).map((entry) => [entry.server_id, entry.tools]));
  const entries = [];

  function notify() {
    const selected = entries.filter(({chosen}) => chosen);
    showMessage($("mcp-mode"), selected.length ? "" : "MCP 없이 (LLM 단독)");
    onChange(selected.map(({server, tools}) => ({server_id: server.id, tools: [...tools]})),
      selected.some(({valid}) => !valid));
  }

  for (const server of servers.filter(({enabled}) => enabled)) {
    const original = remaining.get(server.id);
    remaining.delete(server.id);
    const state = {server, chosen: !!original, tools: new Set(original ?? server.default_tools), valid: false};
    entries.push(state);
    const row = element("div", "evaluation-server");
    const {label, input} = checkLabel(server.name, state.chosen);
    const expansion = element("details", "disclosure evaluation-tools");
    const summary = element("summary", "", "도구 선택");
    const result = element("p", "inline-result");
    result.setAttribute("role", "status");
    const tools = element("div");
    const retry = button("새로고침");
    retry.hidden = true;
    expansion.append(summary, result, tools, retry);
    row.append(label, expansion);
    root.append(row);
    let catalog;
    let loading = false;

    function updateValidity() {
      const allowed = new Set(catalog?.tools.filter(({blocked}) => !blocked).map(({name}) => name));
      const missing = [...state.tools].filter((name) => !allowed.has(name));
      state.valid = !!catalog && !catalog.error && !loading && !missing.length;
      summary.textContent = `도구 선택 · 허가 ${count(state.tools.size - (catalog ? missing.length : 0))}개`;
      result.classList.toggle("error", !!catalog?.error || (!loading && !!missing.length));
      showMessage(result, loading ? "도구 목록을 확인하는 중입니다." : catalog?.error ??
        (catalog && missing.length ? `사용할 수 없는 도구가 있습니다. ${missing.join(", ")}. 도구 선택을 확인하세요.` : ""));
      notify();
    }

    function renderTools() {
      tools.replaceChildren();
      if (!catalog || catalog.error) return;
      tools.append(toolChoices(catalog.tools, state.tools, (name, checked) => {
        if (checked) state.tools.add(name);
        else state.tools.delete(name);
        updateValidity();
      }, (name) => {
        state.tools.delete(name);
        renderTools();
        updateValidity();
        summary.focus();
      }));
    }

    async function load() {
      if (loading) return;
      loading = true;
      retry.disabled = true;
      updateValidity();
      try {
        const verified = await verify("mcp", server.id, signal);
        catalog = {...verified, error: verified.error ? verifyError(verified.error) : null};
      } catch (error) {
        if (!signal.aborted) catalog = {error: verifyError(error), tools: []};
      } finally {
        if (!signal.aborted) {
          loading = false;
          retry.hidden = retry.disabled = false;
          renderTools();
          updateValidity();
        }
      }
    }

    expansion.addEventListener("toggle", () => {
      if (expansion.open && !catalog) void load();
    });
    input.addEventListener("change", () => {
      state.chosen = input.checked;
      if (state.chosen) {
        expansion.open = true;
        if (!catalog || catalog.error) void load();
      }
      updateValidity();
    });
    retry.addEventListener("click", () => void load());
    if (state.chosen) expansion.open = true;
    updateValidity();
  }

  for (const [id, tools] of remaining) {
    const server = servers.find((entry) => entry.id === id);
    const name = server?.name ?? id;
    const state = {server: {id}, chosen: true, tools: new Set(tools), valid: false};
    entries.push(state);
    const row = element("div", "notice error missing-server");
    const discard = button("서버 선택 해제");
    row.append(element("p", "", `저장된 MCP 서버 ‘${name}’를 사용할 수 없습니다. 서버를 켜거나 선택을 해제하세요.`), discard);
    discard.addEventListener("click", () => {
      state.chosen = false;
      row.remove();
      notify();
      $("permissions-heading").focus();
    });
    root.append(row);
  }
  if (!servers.some(({enabled}) => enabled) && !remaining.size) {
    const link = element("a", "", "설정에서 MCP 서버 관리");
    link.href = "#/settings";
    root.append(link);
  }
  notify();
}

function promptPicker(prompts, defaults, saved, signal, onChange) {
  const select = $("prompt");
  const version = $("new-prompt-version");
  const warning = $("prompt-warning");
  const preview = $("prompt-content");
  const badge = $("new-prompt-leakage");
  const byPath = new Map(prompts.map((entry) => [entry.path, entry]));
  const identity = (ref) => ref?.replace(/@[0-9]+$/, "") ?? "";
  let kind;
  let chosen = saved;
  let automatic = !saved;
  let loading;

  function availableVersions(entry) {
    return (entry.versions ?? []).filter((item) => [kind, "any"].includes(item.kind ?? entry.kind));
  }

  function value() {
    if (!select.value || (version.required && !version.value)) return "";
    return version.value ? `${select.value}@${version.value}` : select.value;
  }

  async function loadPreview() {
    loading?.abort();
    badge.hidden = true;
    const path = value();
    if (!path) {
      preview.textContent = "프롬프트를 선택하세요.";
      return;
    }
    const entry = byPath.get(select.value);
    const chosenVersion = entry.versions?.find((item) => String(item.version) === version.value);
    const savedLeakage = !!(chosenVersion?.leakage_suspected ?? entry.leakage_suspected);
    badge.hidden = !savedLeakage;
    loading = new AbortController();
    const requestSignal = AbortSignal.any([signal, loading.signal]);
    preview.textContent = "프롬프트를 불러오는 중입니다.";
    try {
      const payload = await get(`/api/prompts?${new URLSearchParams({path})}`, requestSignal);
      if (!requestSignal.aborted) {
        preview.textContent = payload.preview;
        badge.hidden = !(savedLeakage || payload.leakage_suspected);
      }
    } catch (error) {
      if (!requestSignal.aborted) preview.textContent = errorText(error, "프롬프트를 확인하세요.");
    }
  }

  function updateVersions(ref) {
    const entry = byPath.get(select.value);
    const latestAllowed = entry && [kind, "any"].includes(entry.kind);
    const versions = entry ? availableVersions(entry) : [];
    $("new-prompt-version-field").hidden = !versions.length;
    version.required = versions.length > 0 && !latestAllowed;
    version.replaceChildren(
      ...(versions.length ? [option("", latestAllowed ? `최신 (v${entry.latest_version})` : "호환 버전 선택")] : []),
      ...versions.slice().reverse().map((item) => option(item.version, `v${item.version}`)),
    );
    const pin = ref?.match(/@([0-9]+)$/)?.[1];
    if (pin && versions.some((item) => String(item.version) === pin)) version.value = pin;
    const invalidPin = pin && !versions.some((item) => String(item.version) === pin);
    if (invalidPin) {
      select.value = "";
      $("new-prompt-version-field").hidden = true;
      version.required = false;
    }
    void loadPreview();
  }

  select.addEventListener("change", () => {
    automatic = false;
    showMessage(warning);
    updateVersions();
    chosen = value();
    onChange();
  });
  version.addEventListener("change", () => {
    automatic = false;
    chosen = value();
    void loadPreview();
    onChange();
  });
  return {
    value,
    update(withMCP) {
      const nextKind = withMCP ? "llm_mcp" : "llm_only";
      if (kind === nextKind) return;
      kind = nextKind;
      const ref = automatic ? defaults[`prompt_${kind}`] : chosen;
      select.replaceChildren(option("", "프롬프트 선택"));
      for (const [builtin, label] of [[true, "기본"], [false, "내 프롬프트"]]) {
        const group = element("optgroup");
        group.label = label;
        for (const entry of prompts) {
          if (entry.builtin !== builtin || (entry.archived && entry.path !== identity(saved))) continue;
          if (![kind, "any"].includes(entry.kind) && !availableVersions(entry).length) continue;
          group.append(option(entry.path, entry.archived ? `${entry.name} (보관됨)` : entry.name));
        }
        if (group.children.length) select.append(group);
      }
      select.value = identity(ref);
      updateVersions(ref);
      showMessage(warning, select.value ? "" : "이 유형에서 사용할 프롬프트를 선택하세요.");
    },
  };
}

export async function newView({signal, rerun, matrixIDs, getRuns, onStarted}) {
  $("main").replaceChildren($("new-view").content.cloneNode(true));
  const fields = $("run-fields");
  const form = $("run-form");
  const runName = $("run-name");
  const start = $("start-run");
  const message = $("form-error");
  let datasetBlocked = false;

  function blockForDataset(error) {
    if (!error.settingsUrl) return false;
    datasetBlocked = fields.hidden = fields.disabled = true;
    showMessage($("setup-summary"));
    $("dataset-run-message").textContent = error.message;
    $("dataset-run-settings").href = error.settingsUrl;
    $("dataset-run-error").hidden = false;
    $("dataset-run-settings").focus();
    return true;
  }

  const setup = await get("/api/setup", signal).catch((error) => {
    if (signal.aborted || blockForDataset(error)) return null;
    throw error;
  });
  if (!setup || signal.aborted) return;
  if (setup.missing.includes("dataset_path")) {
    fields.hidden = true;
    const actions = start.parentElement;
    actions.title = "골든셋 경로를 설정하면 평가를 시작할 수 있습니다.";
    start.title = actions.title;
    start.setAttribute("aria-describedby", "setup-notices");
    form.append(actions);
    showMessage($("setup-summary"));
    return;
  }
  const data = await Promise.all([
    get(settingsURL("connections"), signal), get(settingsURL("mcp"), signal),
    get("/api/settings/defaults", signal), get("/api/prompts?include_archived=true", signal), get("/api/questions/presets", signal),
    rerun ? get(`/api/runs/${encodeURIComponent(rerun)}/spec?include_scoring=true`, signal) : null,
    get("/api/gold", signal).catch(() => null),
    get("/api/settings/solver-clickhouse", signal).catch(() => null),
    get("/api/settings/judge", signal),
  ]).catch((error) => {
    if (signal.aborted || blockForDataset(error)) return null;
    throw error;
  });
  if (!data || signal.aborted) return;
  const [connections, servers, defaults, prompts, presets, saved, initialGold, solverConfig, judge] = data;
  $("setup-summary").textContent = `골든셋 ${count(setup.dataset.total)}문항`;
  if (rerun) showMessage($("rerun-context"), `실행 ‘${rerun}’의 저장된 평가 설정을 불러왔습니다.`);

  const temperature = $("temperature");
  const maxTokens = $("max-tokens");
  const seed = $("seed");
  const maxSteps = $("max-steps");
  const timeout = $("item-timeout");
  const ves = $("ves-enabled");
  const judgeEnabled = $("judge-enabled");
  judgeEnabled.disabled = !judge.available;
  judgeEnabled.checked = judge.available && judge.enabled;
  judgeEnabled.addEventListener("change", updateSummary);
  const exec = $("exec-enabled");
  const limits = $("exec-limits");
  const solverHosts = new Set(Object.entries(solverConfig?.hosts ?? {})
    .filter(([, profile]) => profile.configured).map(([host]) => host));
  const allowsExec = Object.keys(setup.dataset.by_db_host).some((host) => solverHosts.has(host));
  const execInputs = {
    max_sql_calls: $("exec-max-calls"), preview_rows: $("exec-preview-rows"), max_execution_time: $("exec-max-time"),
  };
  exec.disabled = !allowsExec;
  exec.checked = allowsExec && saved?.track === "exec";
  for (const [key, input] of Object.entries(execInputs)) {
    input.value = saved?.exec_limits?.[key] ?? solverConfig?.limits?.[key] ?? "";
  }
  exec.addEventListener("change", updateSummary);
  ves.checked = saved?.ves_enabled ?? setup.ves.enabled;
  $("ves-hint").textContent = `정답 문항마다 정답·예측 SQL을 ${count(setup.ves.repeats)}번씩 더 실행합니다`;
  temperature.value = (saved ? saved.model.params.temperature : defaults.temperature) ?? "";
  maxTokens.value = (saved ? saved.model.params.max_tokens : defaults.max_tokens) ?? "";
  seed.value = saved?.model.params.seed ?? "";
  maxSteps.value = saved?.max_steps ?? defaults.max_steps;
  timeout.value = saved?.item_timeout_s ?? defaults.item_timeout_s;
  const checkTimeout = () => timeout.setCustomValidity(timeout.valueAsNumber <= 0 ? "0보다 큰 제한 시간을 입력하세요." : "");
  timeout.addEventListener("input", checkTimeout);
  checkTimeout();

  let gold = initialGold;
  let covered = new Set(gold?.covered_ids ?? []);
  let model;
  let mcp = [];
  let mcpInvalid = false;
  let questions;
  let questionText = "문항을 선택하세요.";
  let clickhouseWarnings = {};
  let selectedHosts = [];
  let unknownQuestions = false;
  let customName = false;
  let submitting = false;

  function goldBasis() {
    if (!gold) return "정답 기준을 확인할 수 없습니다. 설정에서 정답 스냅샷 상태를 확인하세요.";
    if (gold.gold_source === "live") return "정답 기준 · 정답 쿼리를 매번 실행합니다.";
    if (["queued", "running"].includes(gold.job?.job_status)) {
      return "스냅샷을 만드는 중입니다. 채점을 시작할 때 활성 스냅샷을 사용합니다.";
    }
    if (!gold.snapshot) {
      return gold.gold_source === "snapshot"
        ? "활성 스냅샷이 없습니다. 설정에서 스냅샷을 만들면 채점할 수 있습니다."
        : "정답 쿼리를 매번 실행합니다. 설정에서 스냅샷을 만들면 채점이 빨라집니다.";
    }
    const selected = questions?.ids ?? [];
    const hits = selected.filter((id) => covered.has(id)).length;
    return `정답 기준 · 스냅샷 ${snapshotDate(gold.snapshot.created_at)} (${count(hits)}/${count(selected.length)}문항)`;
  }

  function updateSummary() {
    const serversByID = new Map(servers.map((entry) => [entry.id, entry.name]));
    const serverNames = mcp.map(({server_id}) => serversByID.get(server_id) ?? server_id);
    if (!customName) runName.value = model ? [model.name, ...serverNames].join("+") : "";
    const prompt = $("prompt").selectedOptions[0];
    const promptVersion = $("new-prompt-version").selectedOptions[0]?.textContent;
    const toolCount = mcp.reduce((total, entry) => total + entry.tools.length, 0);
    $("run-spec-summary").replaceChildren(...[
      ["모델", model?.name ?? "선택하세요"],
      ["MCP 허가", mcp.length ? `${serverNames.join(", ")} · 도구 ${count(toolCount)}개` : "MCP 없이 (LLM 단독)"],
      ["문항", questionText],
      ["프롬프트", promptPickerState.value() ? [prompt.textContent, promptVersion].filter(Boolean).join(" · ") : "선택하세요"],
    ].map(([label, value]) => {
      const row = element("div");
      row.append(element("dt", "", label), element("dd", "", value));
      return row;
    }));
    $("gold-basis").textContent = goldBasis();
    const judgeHint = $("new-judge-hint");
    if (judge.available) {
      judgeHint.textContent = judgeEnabled.checked && judge.model_id === model?.model_id
        ? `판정 모델 ${judge.model_id}이(가) 풀이 모델과 같습니다.`
        : `판정 모델 ${judge.model_id}`;
    } else {
      const link = element("a", "", "설정에서 판정 모델 선택");
      link.href = "#/settings?section=judge-settings";
      judgeHint.replaceChildren(link);
    }
    showMessage($("clickhouse-account-warning"), Object.entries(clickhouseWarnings)
      .map(([host, warning]) => `${host} · ${warning}`).join("\n"));
    limits.hidden = limits.disabled = !exec.checked;
    const missingHosts = selectedHosts.filter((host) => !solverHosts.has(host));
    const blockedTrack = exec.checked && missingHosts.length > 0;
    const hint = $("exec-hint");
    hint.replaceChildren();
    if (!allowsExec || blockedTrack) {
      if (!allowsExec && saved?.track === "exec") hint.append("저장된 실행은 실행 허용 트랙입니다. ");
      const link = element("a", "", "풀이용 계정 설정");
      link.href = "#/settings?section=clickhouse";
      hint.append(link, blockedTrack ? `에서 ${missingHosts.join(", ")}의 계정을 등록하세요.` : "에서 계정을 등록하면 실행을 허용할 수 있습니다.");
    }
    hint.hidden = !hint.hasChildNodes();
    start.disabled = submitting || !model || mcpInvalid || !questions?.ids.length || unknownQuestions ||
      !promptPickerState.value() || blockedTrack;
  }

  const goldBasisLine = $("gold-basis");
  let refreshingGold = false;
  async function refreshGoldBasis() {
    if (refreshingGold || signal.aborted) return;
    refreshingGold = true;
    try {
      gold = await get("/api/gold", signal);
      covered = new Set(gold.covered_ids);
      goldBasisLine.textContent = goldBasis();
    } catch {
      // The existing summary remains available when the status refresh fails.
    } finally {
      refreshingGold = false;
    }
  }

  const observeBasis = new IntersectionObserver(([entry]) => {
    if (entry.isIntersecting) void refreshGoldBasis();
  });
  observeBasis.observe(goldBasisLine);
  signal.addEventListener("abort", () => observeBasis.disconnect(), {once: true});
  window.addEventListener("focus", refreshGoldBasis, {signal});

  fields.disabled = false;
  const promptPickerState = promptPicker(prompts, defaults, saved?.prompt, signal, updateSummary);
  mcpPicker(servers, saved?.mcp, signal, (selection, invalid) => {
    mcp = selection;
    mcpInvalid = invalid;
    promptPickerState.update(!!mcp.length);
    updateSummary();
  });
  modelPicker(connections, saved?.model, signal, (selection) => { model = selection; updateSummary(); });
  questionPicker({
    dataset: setup.dataset, presets, saved: saved?.questions, matrixIDs, getRuns, signal,
    onDatasetError: blockForDataset,
    onChange(selection, summary, unknown, warnings = {}, hosts = []) {
      questions = selection;
      questionText = summary;
      unknownQuestions = unknown;
      clickhouseWarnings = warnings;
      selectedHosts = hosts;
      updateSummary();
    },
  });
  runName.addEventListener("input", () => { customName = !!runName.value.trim(); });
  form.addEventListener("keydown", (event) => {
    if (event.key !== "Enter" || event.isComposing || event.defaultPrevented || event.target === runName ||
        !event.target.matches('input:not([type="checkbox"], [type="radio"])')) return;
    event.preventDefault();
    if (event.target.closest("#preset-editor")) $("confirm-preset").click();
  });
  form.addEventListener("invalid", (event) => {
    const details = event.target.closest("details");
    if (details) details.open = true;
  }, true);

  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (start.disabled) return;
    showMessage(message);
    const params = {
      temperature: temperature.value === "" ? null : temperature.valueAsNumber,
      max_tokens: maxTokens.value === "" ? null : maxTokens.valueAsNumber,
    };
    if (seed.value !== "") params.seed = seed.valueAsNumber;
    const spec = {
      model: {connection_id: model.connection_id, model_id: model.model_id, params},
      mcp, prompt: promptPickerState.value(), max_steps: maxSteps.valueAsNumber,
      item_timeout_s: timeout.valueAsNumber, questions,
    };
    const body = {spec, ves_enabled: ves.checked, judge_enabled: judgeEnabled.checked};
    if (exec.checked) {
      spec.track = "exec";
      spec.exec_limits = {...saved?.exec_limits, ...Object.fromEntries(
        Object.entries(execInputs).map(([key, input]) => [key, input.valueAsNumber]),
      )};
    }
    if (runName.value.trim()) body.run_name = runName.value.trim();
    fields.disabled = submitting = true;
    start.textContent = "평가 요청 중";
    try {
      const result = await post("/api/runs", signal, body);
      if (!signal.aborted) onStarted(result.run_id);
    } catch (error) {
      if (!signal.aborted && !blockForDataset(error)) {
        showMessage(message, errorText(error, "모델, 허가 도구와 문항 선택을 확인하세요."));
        message.focus();
      }
    } finally {
      submitting = false;
      fields.disabled = datasetBlocked;
      start.textContent = "평가 시작";
      if (!signal.aborted) updateSummary();
    }
  });
}
