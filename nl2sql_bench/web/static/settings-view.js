import {
  $, button, checkLabel, count, element, errorText, field, get, option, post, request,
  settingsURL, showMessage, toolChoices, verify, verifyError,
} from "./ui.js";

import {goldSettings} from "./gold-view.js";
import {clickhouseSettings} from "./clickhouse-view.js";

const catalogs = {connections: new Map(), mcp: new Map()};
const envHint = "${ENV_NAME}으로 환경변수를 참조할 수 있습니다";

function textInput(value = "", type = "text") {
  const input = element("input");
  input.type = type;
  input.value = value;
  input.spellcheck = false;
  return input;
}

function secretInput(status) {
  const input = textInput("", "password");
  input.autocomplete = "new-password";
  if (status?.set) input.placeholder = "저장됨";
  return input;
}

function secretField(label, input, status) {
  const wrapper = field(label, input);
  wrapper.append(element("span", "hint", status?.env ? `환경변수 ${status.env} · ${envHint}` : envHint));
  return wrapper;
}

function headerEditor(headers = {}) {
  const details = element("details", "disclosure");
  const list = element("div", "header-fields");
  const add = button("헤더 추가");
  function addRow(key = "", status) {
    const row = element("div", "header-row");
    const name = textInput(key);
    const value = secretInput(status);
    const remove = button("헤더 삭제");
    row.append(field("헤더 이름", name), secretField("헤더 값", value, status), remove);
    remove.addEventListener("click", () => { row.remove(); add.focus(); });
    list.append(row);
    return name;
  }
  add.addEventListener("click", () => addRow().focus());
  for (const [name, status] of Object.entries(headers)) addRow(name, status);
  details.append(element("summary", "", "추가 헤더"), list, add);
  return {
    details,
    values() {
      const pairs = new Map();
      for (const row of list.children) {
        const [name, value] = row.querySelectorAll("input");
        const key = name.value.trim();
        if (!key && !value.value) continue;
        if (!key || pairs.has(key.toLowerCase())) {
          details.open = true;
          name.focus();
          throw new Error("헤더 이름을 입력하고 중복된 이름을 확인하세요.");
        }
        pairs.set(key.toLowerCase(), [key, value.value]);
      }
      return Object.fromEntries(pairs.values());
    },
  };
}

function editor(kind, entry, signal, begin, end, saved, closed) {
  const isConnection = kind === "connections";
  const noun = isConnection ? "연결" : "서버";
  const form = element("form", "settings-editor form-stack");
  const name = textInput(entry?.name);
  const url = textInput(isConnection ? entry?.base_url : entry?.url);
  const enabled = checkLabel("사용", entry?.enabled ?? true);
  const proxy = checkLabel("시스템 프록시 사용 (HTTP_PROXY)", entry?.use_env_proxy ?? true);
  const fields = element("div", "split-fields");
  name.required = url.required = true;
  const urlField = field(isConnection ? "Base URL" : "URL", url);
  if (!isConnection) {
    url.placeholder = "http://host:8585/mcp";
    urlField.append(element("span", "hint", "OpenMetadata 주소 뒤에 /mcp. 토큰은 프로필 → Access Token에서 발급"));
  }
  fields.append(field("이름", name), urlField);
  form.append(element("h3", "", `${noun} ${entry ? "수정" : "추가"}`), fields);
  let readFields;
  if (isConnection) {
    const secret = secretInput(entry?.api_key);
    const prefix = textInput(entry?.prefix_id);
    const internal = checkLabel("내부 게이트웨이 (LLM 판정 허용)", entry?.internal ?? false);
    const models = textInput(entry?.model_ids.join(", "));
    const modelsField = field("모델 ID 필터", models);
    modelsField.append(element("span", "hint", "쉼표로 구분하세요. 비우면 모든 모델을 표시합니다."));
    const headers = headerEditor(entry?.headers);
    const extra = element("div", "split-fields");
    extra.append(field("Prefix ID", prefix), modelsField);
    form.append(secretField("API Key", secret, entry?.api_key), extra, headers.details, internal.label);
    readFields = () => ({
      base_url: url.value.trim(), api_key: secret.value, prefix_id: prefix.value.trim(),
      model_ids: models.value.split(",").map((id) => id.trim()).filter(Boolean), headers: headers.values(),
      internal: internal.input.checked,
    });
  } else {
    const transport = element("select");
    transport.append(option("auto", "자동 (권장)"), option("streamable_http", "Streamable HTTP"), option("sse", "SSE"));
    transport.value = entry?.transport ?? "auto";
    const auth = element("select");
    auth.append(option("none", "없음"), option("bearer", "Bearer"));
    auth.value = entry?.auth ?? "none";
    const token = secretInput(entry?.token);
    const tokenField = secretField("토큰", token, entry?.token);
    const tokenHint = element("span", "hint");
    tokenHint.id = "mcp-token-hint";
    tokenHint.setAttribute("role", "status");
    tokenHint.hidden = true;
    token.setAttribute("aria-describedby", tokenHint.id);
    tokenField.append(tokenHint);
    function updateTokenHint() {
      const quoted = /^(["'])(.*)\1$/s;
      let value = token.value.trimStart();
      const outer = quoted.exec(value.trimEnd());
      if (outer) value = outer[2].trimStart();
      const bearer = /^Bearer\s+/i;
      const hasBearer = bearer.test(value);
      value = value.replace(bearer, "").trimEnd();
      if (!outer) value = (quoted.exec(value)?.[2] ?? value).trim();
      const compact = value.replace(/[ \r\n]/g, "");
      const messages = [];
      if (token.value.trim() && !/\$\{[A-Za-z_][A-Za-z0-9_]*\}/.test(value)) {
        const length = /^[A-Za-z0-9._~+/=-]+$/.test(compact) ? compact.length : value.length;
        messages.push(`토큰 ${count(length)}자`);
      }
      if (hasBearer) messages.push("앞의 'Bearer '는 자동으로 제거됩니다");
      showMessage(tokenHint, messages.join(" · "));
    }
    token.addEventListener("input", updateTokenHint);
    token.addEventListener("paste", (event) => {
      const pasted = event.clipboardData?.getData("text/plain");
      if (!pasted || !/[\r\n]/.test(pasted)) return;
      // Password inputs discard newlines on paste. Keep a separator for server validation.
      event.preventDefault();
      token.setRangeText(pasted.replace(/[\r\n]+/g, " "), token.selectionStart, token.selectionEnd, "end");
      updateTokenHint();
    });
    const syncAuth = () => { tokenField.hidden = auth.value !== "bearer"; };
    auth.addEventListener("change", syncAuth);
    syncAuth();
    const extra = element("div", "split-fields");
    extra.append(field("인증", auth), tokenField);
    form.append(field("전송 방식", transport), extra);
    readFields = () => ({
      url: url.value.trim(), transport: transport.value, auth: auth.value,
      token: auth.value === "bearer" ? token.value : "",
    });
  }
  const message = element("p", "error");
  message.setAttribute("role", "alert");
  message.hidden = true;
  const actions = element("div", "actions");
  const save = button("저장", "button primary");
  save.type = "submit";
  const cancel = button("취소");
  cancel.addEventListener("click", closed);
  actions.append(save, cancel);
  form.append(proxy.label, enabled.label, message, actions);
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (save.disabled) return;
    let json;
    try {
      json = {
        name: name.value.trim(), enabled: enabled.input.checked, use_env_proxy: proxy.input.checked, ...readFields(),
      };
      if (!json.name) throw new Error("이름을 입력하세요.");
    } catch (error) {
      showMessage(message, error.message);
      return;
    }
    if (!begin()) {
      showMessage(message, "다른 설정을 저장하는 중입니다. 잠시 후 다시 저장하세요.");
      return;
    }
    showMessage(message);
    save.disabled = cancel.disabled = true;
    try {
      const response = await request(settingsURL(kind, entry?.id), {
        method: entry ? "PUT" : "POST", json, signal,
      });
      const updated = await response.json();
      if (signal.aborted) return;
      catalogs[kind].delete(updated.id);
      saved(updated);
    } catch (error) {
      if (!signal.aborted) showMessage(message, errorText(error, "입력한 값을 확인하세요."));
    } finally {
      save.disabled = cancel.disabled = false;
      end();
    }
  });
  return {form, name};
}

function registry(kind, entries, signal, addOnOpen, onChanged) {
  const container = $(`settings-${kind}`);
  const add = $(`add-${kind}`);
  const isConnection = kind === "connections";
  let closeEditor;
  let mutating = false;

  function beginMutation() {
    if (mutating) return false;
    mutating = true;
    return true;
  }

  function endMutation() {
    mutating = false;
  }

  function showEditor(entry, target, trigger) {
    if (mutating) return;
    closeEditor?.(false);
    const finish = (focus = true) => {
      draft.form.remove();
      closeEditor = null;
      trigger.disabled = false;
      if (focus) trigger.focus();
    };
    const draft = editor(kind, entry, signal, beginMutation, endMutation, (updated) => {
      finish(false);
      if (entry) entries[entries.indexOf(entry)] = updated;
      else entries.push(updated);
      render(updated.id);
      onChanged?.();
    }, finish);
    closeEditor = finish;
    trigger.disabled = true;
    target.append(draft.form);
    draft.name.focus();
  }

  function render(focusId) {
    container.replaceChildren();
    if (!entries.length) {
      container.append(element("p", "empty", isConnection ?
        "등록된 모델 연결이 없습니다." : "등록된 MCP 서버가 없습니다."));
    }
    for (const entry of entries) {
      const path = settingsURL(kind, entry.id);
      const row = element("article", "registry-row");
      const main = element("div", "registry-main");
      const identity = element("div", "registry-identity");
      identity.append(element("h3", "", entry.name), element("p", "muted registry-url",
        isConnection ? entry.base_url : entry.url));
      const enabled = checkLabel("사용", entry.enabled);
      enabled.input.setAttribute("role", "switch");
      enabled.input.setAttribute("aria-label", `${entry.name} 사용`);
      const result = element("p", "inline-result", "");
      result.setAttribute("role", "status");
      const controls = element("div", "actions");
      const check = button("연결 확인");
      const edit = button("수정");
      const del = button("삭제");
      const expansion = element("details", "disclosure registry-expansion");
      const expansionTitle = element("summary");
      const content = element("div", "registry-catalog");
      const errorLine = element("p", "error inline-result");
      errorLine.hidden = true;
      errorLine.setAttribute("role", "alert");
      const formSlot = element("div");
      expansion.append(expansionTitle, content);
      controls.append(enabled.label, check, edit, del);
      main.append(identity, result, controls);
      row.append(main, expansion, errorLine, formSlot);
      container.append(row);

      async function patch(json, changed, completed, locked = enabled.input) {
        if (!beginMutation()) {
          showMessage(errorLine, "다른 설정을 저장하는 중입니다. 잠시 후 다시 변경하세요.");
          completed(false);
          return;
        }
        const focused = document.activeElement;
        const restoreFocus = locked.contains(focused);
        const wasDisabled = locked.disabled;
        locked.disabled = true;
        showMessage(errorLine);
        try {
          const response = await request(path, {method: "PUT", json, signal});
          const updated = await response.json();
          if (signal.aborted) return;
          Object.assign(entry, updated);
          changed?.();
          onChanged?.();
          completed(true);
        } catch (error) {
          if (!signal.aborted) {
            showMessage(errorLine, errorText(error, "설정을 다시 확인하세요."));
            completed(false);
          }
        } finally {
          locked.disabled = wasDisabled;
          endMutation();
          if (restoreFocus && document.activeElement === document.body && row.isConnected) {
            (focused.isConnected ? focused : expansionTitle).focus();
          }
        }
      }

      function renderCatalog() {
        const catalog = catalogs[kind].get(entry.id);
        check.textContent = catalog ? "새로고침" : "연결 확인";
        if (catalog?.error) {
          result.classList.add("error");
          result.textContent = verifyError(catalog.error);
        } else {
          result.classList.remove("error");
          if (!catalog) result.textContent = "확인 전";
          else if (isConnection) result.textContent = `✓ 모델 ${count(catalog.count)}개`;
          else {
            const transport = catalog.transport === "sse" ? `SSE (${new URL(catalog.url).pathname})` : "Streamable HTTP";
            result.textContent = `연결됨 · ${transport} · 도구 ${count(catalog.tools.length)}개`;
          }
        }
        if (!isConnection && catalog?.token_info) result.textContent += `\n${catalog.token_info}`;
        expansion.hidden = isConnection && (!catalog || !!catalog.error);
        expansionTitle.textContent = isConnection ? "모델 목록" : "기본 도구";
        content.replaceChildren();
        if (catalog?.error || !catalog) {
          if (!isConnection) content.append(element("p", "hint", "연결 확인 후 도구를 선택할 수 있습니다."));
        } else if (isConnection) {
          const list = element("ul", "plain-list catalog-models");
          for (const model of catalog.models) list.append(element("li", "", model.name));
          content.append(catalog.models.length ? list : element("p", "hint", "표시할 모델이 없습니다. 모델 ID 필터를 확인하세요."));
        } else {
          let list;
          const defaults = new Set(entry.default_tools);
          function saveTool(name, checked, input) {
            const updated = new Set(defaults);
            if (checked) updated.add(name);
            else updated.delete(name);
            void patch({default_tools: [...updated]}, () => {
              if (checked) defaults.add(name);
              else defaults.delete(name);
              showMessage(errorLine);
              if (!input) renderCatalog();
            }, (ok) => { if (!ok && input) input.checked = defaults.has(name); }, list);
          }
          list = toolChoices(catalog.tools, defaults, saveTool, (name) => saveTool(name, false));
          content.append(list);
        }
      }

      async function checkConnection() {
        if (check.disabled) return;
        const restoreFocus = document.activeElement === check;
        check.disabled = true;
        result.classList.remove("error");
        result.textContent = "연결 확인 중입니다.";
        try {
          const catalog = await verify(kind, entry.id, signal);
          if (!signal.aborted && row.isConnected) catalogs[kind].set(entry.id, catalog);
        } catch (error) {
          if (!signal.aborted && row.isConnected) catalogs[kind].set(entry.id, {error: verifyError(error)});
        } finally {
          check.disabled = false;
          if (!signal.aborted && row.isConnected) {
            renderCatalog();
            if (restoreFocus && document.activeElement === document.body) check.focus();
          }
        }
      }

      check.addEventListener("click", () => {
        expansion.open = true;
        void checkConnection();
      });
      expansion.addEventListener("toggle", () => {
        if (!isConnection && expansion.open && !catalogs[kind].has(entry.id)) void checkConnection();
      });
      enabled.input.addEventListener("change", () => {
        void patch({enabled: enabled.input.checked}, null, () => { enabled.input.checked = entry.enabled; });
      });
      edit.addEventListener("click", () => showEditor(entry, formSlot, edit));
      del.addEventListener("click", () => {
        const prompt = element("div", "notice delete-confirm");
        const actions = element("div", "actions");
        const confirm = button("삭제 확인");
        const cancel = button("취소");
        prompt.append(element("p", "", `${entry.name} 설정을 삭제하시겠습니까?`), actions);
        actions.append(confirm, cancel);
        del.disabled = true;
        row.append(prompt);
        cancel.addEventListener("click", () => { prompt.remove(); del.disabled = false; del.focus(); });
        confirm.addEventListener("click", async () => {
          if (!beginMutation()) return;
          confirm.disabled = cancel.disabled = true;
          try {
            await request(path, {method: "DELETE", signal});
            if (signal.aborted) return;
            closeEditor?.(false);
            entries.splice(entries.indexOf(entry), 1);
            catalogs[kind].delete(entry.id);
            render();
            onChanged?.();
            add.focus();
          } catch (error) {
            if (!signal.aborted) showMessage(errorLine, errorText(error, "잠시 후 다시 삭제하세요."));
          } finally {
            confirm.disabled = cancel.disabled = false;
            endMutation();
          }
        });
        cancel.focus();
      });
      renderCatalog();
      if (entry.id === focusId) check.focus();
    }
  }

  add.addEventListener("click", () => showEditor(null, container, add));
  render();
  if (addOnOpen) showEditor(null, container, add);
}

function judgeSettings(saved, signal) {
  const model = $("judge-model");
  const enabled = $("judge-default-enabled");
  const preview = $("judge-preview-rows");
  const limit = $("judge-max-items");
  const save = $("save-judge-settings");
  const refresh = $("refresh-judge-models");
  const status = $("judge-settings-status");
  const catalogStatus = $("judge-model-status");
  const key = (connection, id) => JSON.stringify([connection, id]);
  preview.value = saved.preview_rows;
  limit.value = saved.max_items;
  enabled.checked = saved.enabled;
  let revision = 0;

  function syncEnabled() {
    enabled.disabled = !model.value;
    if (enabled.disabled) enabled.checked = false;
  }

  async function loadModels(force = false) {
    const current = ++revision;
    const selected = model.value || (saved.available ? key(saved.connection_id, saved.model_id) : "");
    refresh.disabled = save.disabled = true;
    showMessage(catalogStatus, "내부 게이트웨이 모델을 불러오는 중입니다.");
    try {
      const {connections} = await get(`/api/models?internal=true&refresh=${force}`, signal);
      if (signal.aborted || current !== revision) return;
      const groups = connections.filter((connection) => connection.models.length).map((connection) => {
        const group = element("optgroup");
        group.label = connection.name;
        group.append(...connection.models.map(({id, name}) => option(key(connection.id, id), name)));
        return group;
      });
      const errors = connections.filter(({error}) => error).map(({name, error}) => `${name} · ${verifyError(error)}`);
      model.replaceChildren(option("", "선택 안 함"), ...groups);
      if (saved.available && connections.some(({id, error}) => id === saved.connection_id && error)) {
        model.append(option(key(saved.connection_id, saved.model_id), saved.model_id));
      }
      model.value = selected;
      if (model.selectedIndex < 0) model.value = "";
      showMessage(catalogStatus, errors.join("\n") || (groups.length ? "" :
        "사용 중인 모델 연결을 내부 게이트웨이로 지정한 뒤 모델 목록을 새로고침하세요."));
      syncEnabled();
    } catch (error) {
      if (!signal.aborted && current === revision) showMessage(catalogStatus, errorText(error, "모델 연결을 확인하세요."));
    } finally {
      if (current === revision) refresh.disabled = save.disabled = false;
    }
  }

  model.addEventListener("change", syncEnabled);
  refresh.addEventListener("click", () => void loadModels(true));
  $("judge-settings-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    if (save.disabled) return;
    save.disabled = true;
    const [connection_id, model_id] = model.value ? JSON.parse(model.value) : [null, null];
    try {
      const result = await request("/api/settings/judge", {method: "PUT", signal, json: {
        connection_id, model_id, enabled: enabled.checked, preview_rows: preview.valueAsNumber, max_items: limit.valueAsNumber,
      }});
      saved = await result.json();
      if (!signal.aborted) showMessage(status, "판정 설정을 저장했습니다.");
    } catch (error) {
      if (!signal.aborted) showMessage(status, errorText(error, "판정 설정을 확인하세요."));
    } finally {
      save.disabled = false;
    }
  });
  void loadModels();
  return () => void loadModels();
}

function referenceDateSettings(defaults, signal) {
  const date = $("setting-reference-date");
  const button = $("save-reference-date");
  const status = $("reference-date-status");
  date.value = defaults.reference_date;
  date.disabled = button.disabled = false;
  $("prompt-settings-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    button.disabled = true;
    showMessage(status);
    try {
      await request("/api/settings/defaults", {signal, method: "PUT", json: {reference_date: date.value}});
      if (!signal.aborted) showMessage(status, "데이터 기준일을 저장했습니다.");
    } catch (error) {
      if (!signal.aborted) showMessage(status, errorText(error, "데이터 기준일을 확인하세요."));
    } finally {
      button.disabled = false;
    }
  });
}

async function datasetSettings(signal, afterSave) {
  const url = "/api/settings/dataset";
  const form = $("dataset-form");
  const inputs = $("dataset-inputs");
  const path = $("dataset-path");
  const check = $("check-dataset");
  const save = $("save-dataset");
  const status = $("dataset-status");
  const preview = $("dataset-preview");
  const labels = {
    question: "질문", gold_sql: "정답 SQL", db_host: "DB 호스트", difficulty: "난이도", id: "문항 ID",
  };
  const fields = Object.entries(labels).map(([key, label]) => {
    const input = textInput();
    const source = element("span", "hint");
    const wrapper = field(label, input);
    wrapper.append(source);
    $("dataset-field-map").append(wrapper);
    return {key, input, source};
  });
  let state;
  let checked;
  let dirty = false;

  function render(latest) {
    state = latest;
    dirty = false;
    path.value = state.values.path;
    $("dataset-path-source").textContent = state.sources.path ?? "미설정";
    for (const {key, input, source} of fields) {
      input.value = state.values.field_map[key];
      source.textContent = state.sources.field_map[key] ?? "기본값";
    }
  }

  function showPreview(result) {
    const difficulties = Object.entries(result.by_difficulty).map(([name, total]) => `${name} ${count(total)}`);
    const modified = new Date(result.mtime).toLocaleString("ko-KR");
    const errors = element("ul", "error");
    for (const message of result.errors) errors.append(element("li", "", message.replace(/^line (\d+): /, "$1줄 · ")));
    preview.replaceChildren(
      element("p", "muted", `${count(result.item_count)}문항 · DB 호스트 ${count(result.db_host_count)}개`),
      ...(difficulties.length ? [element("p", "muted", difficulties.join(" · "))] : []),
      element("p", "hint", `SHA-256 ${result.hash.slice(0, 12)} · 수정 시각 ${modified}`),
      ...(result.error_count ? [element("p", "error", `파싱 오류 ${count(result.error_count)}개`), errors] : []),
    );
    if (result.missing_id_count) {
      const notice = element("div", "notice");
      const warning = element("p", "", `ID가 없는 문항 ${count(result.missing_id_count)}개: 줄 번호로 ID를 만들고 있어 줄을 추가·삭제하면 다른 실행과 비교가 어긋납니다.`);
      const pin = button("ID 고정");
      pin.disabled = dirty || result.error_count > 0;
      if (dirty) pin.title = "골든셋 설정을 먼저 저장하세요.";
      else if (result.error_count) pin.title = "파일의 파싱 오류를 먼저 수정하세요.";
      pin.addEventListener("click", async () => {
        pin.disabled = true;
        await run(async () => {
          const session = sessionStorage.getItem("nlb-golden-session") || crypto.randomUUID();
          sessionStorage.setItem("nlb-golden-session", session);
          const pinned = await post(`${url}/pin-ids`, signal, {revision: result.revision, session});
          if (signal.aborted) return;
          await inspect();
          if (signal.aborted) return;
          checked = null;
          showMessage(status, `ID를 고정한 문항 ${count(pinned.pinned_count)}개`);
          status.focus();
          afterSave();
        });
        pin.disabled = false;
      });
      notice.append(warning, pin);
      preview.append(notice);
    }
    preview.hidden = false;
  }

  async function run(action) {
    inputs.disabled = check.disabled = save.disabled = true;
    status.classList.remove("error");
    try {
      await action();
    } catch (error) {
      if (!signal.aborted) {
        status.classList.add("error");
        showMessage(status, error.settingsUrl ? error.message : errorText(error, "골든셋 설정을 확인하세요."));
      }
    } finally {
      if (!signal.aborted) {
        inputs.disabled = check.disabled = !state;
        save.disabled = !checked;
      }
    }
  }

  async function inspect() {
    checked = null;
    preview.hidden = true;
    showMessage(status, "골든셋 파일을 확인하는 중입니다.");
    const draft = {path: path.value, field_map: Object.fromEntries(fields.map(({key, input}) => [key, input.value]))};
    dirty = draft.path !== state.values.path ||
      fields.some(({key}) => draft.field_map[key] !== state.values.field_map[key]);
    const result = await post(`${url}/check`, signal, draft);
    if (signal.aborted) return;
    showPreview(result);
    showMessage(status);
    if (!result.error_count) checked = draft;
  }

  inputs.addEventListener("input", () => {
    checked = null;
    save.disabled = preview.hidden = true;
    showMessage(status);
  });
  check.addEventListener("click", () => void run(inspect));
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    if (save.disabled) return;
    void run(async () => {
      const response = await request(url, {method: "PUT", signal, json: checked});
      const saved = await response.json();
      if (signal.aborted) return;
      render(saved);
      afterSave();
      await inspect();
      if (signal.aborted) return;
      checked = null;
      showMessage(status, "골든셋 설정을 저장했습니다.");
    });
  });
  await run(async () => {
    const latest = await get(url, signal);
    if (!signal.aborted) {
      render(latest);
      await inspect();
      checked = null;
    }
  });
}

export async function settingsView(signal, query, refreshSetup) {
  const kinds = ["connections", "mcp"];
  const [connections, mcp, defaults, judge] = await Promise.all([
    ...kinds.map((kind) => get(settingsURL(kind), signal)), get("/api/settings/defaults", signal),
    get("/api/settings/judge", signal),
  ]);
  const lists = [connections, mcp];
  if (signal.aborted) return;
  $("main").replaceChildren($("settings-view").content.cloneNode(true));
  const refreshJudge = judgeSettings(judge, signal);
  kinds.forEach((kind, index) => registry(kind, lists[index], signal, query.get("add") === kind,
    kind === "connections" ? refreshJudge : undefined));
  referenceDateSettings(defaults, signal);
  const gold = goldSettings(signal);
  const clickhouse = clickhouseSettings(signal, query.get("check") === "clickhouse", refreshSetup);
  const solverClickhouse = clickhouseSettings(signal, false, refreshSetup, {solver: true});
  void datasetSettings(signal, () => {
    refreshSetup();
    void gold.then((refresh) => refresh());
    void clickhouse.then((refresh) => refresh());
    void solverClickhouse.then((refresh) => refresh());
  });
  const section = query.get("section");
  if (["dataset", "clickhouse", "judge-settings"].includes(section)) {
    const heading = $(`${section}-heading`);
    heading.tabIndex = -1;
    heading.focus();
  }
}
