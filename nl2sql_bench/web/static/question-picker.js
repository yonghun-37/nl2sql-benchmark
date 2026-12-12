import {$, button, checkLabel, count, element, errorText, field, option, post, showMessage} from "./ui.js";

const balanced = "난이도별 균등 샘플";
const quickChoices = [
  ["from_run", "이전 실행에서 틀린 문항"],
  ["same_as_run", "다른 실행과 같은 문항"],
  ["all_wrong", "선택한 실행 모두가 틀린 문항"],
  ["ids", "ID 붙여넣기"],
];
const presetsURL = "/api/questions/presets";

export function questionPicker({dataset, presets, saved, matrixIDs, getRuns, signal, onChange, onDatasetError}) {
  const presetOptions = $("preset-options");
  const quick = $("quick-fields");
  const editor = $("preset-editor");
  const save = $("save-preset");
  const confirm = $("confirm-preset");
  const sampleCount = $("sample-count");
  const sampleSeed = $("sample-seed");
  const warning = $("question-warning");
  const filters = {difficulty: new Set(), db_host: new Set()};
  const difficulties = dataset.difficulty_order;
  let mode = saved || matrixIDs ? "ids" : "preset";
  let preset = presets.find(({name}) => name === "전체")?.name ?? presets[0]?.name;
  let pasted = (saved?.ids ?? matrixIDs ?? []).join(", ");
  let sourceLabel = saved ? `지난 실행 문항${saved.preset ? ` · ${saved.preset}` : ""}` :
    matrixIDs ? "비교 답안지에서 선택한 문항" : "";
  let readSource;
  let resolved;
  let saving = false;
  let pending;
  let timer;

  const runLabel = (run) => run.system && run.system !== run.run_id ? `${run.system} (${run.run_id})` : run.run_id;
  const quickButtons = new Map(quickChoices.map(([kind, label]) => [kind, button(label)]));
  $("quick-choices").append(...quickButtons.values());

  function renderPresets() {
    presetOptions.replaceChildren();
    for (const entry of presets) {
      const {label, input} = checkLabel(entry.name, mode === "preset" && preset === entry.name, "radio");
      input.name = "question-preset";
      input.value = entry.name;
      label.classList.add("preset-row");
      const text = label.lastElementChild;
      if (entry.description) text.append(element("span", "hint", entry.description));
      label.append(element("span", "num muted preset-count", `${count(entry.count)}문항`));
      presetOptions.append(label);
      input.addEventListener("change", () => {
        mode = "preset";
        preset = entry.name;
        syncSource();
        resolveSoon(0);
      });
    }
  }

  function syncSource() {
    const sampling = mode === "preset" && preset === balanced;
    $("sample-fields").hidden = !sampling;
    sampleCount.disabled = sampleSeed.disabled = !sampling;
    for (const [kind, trigger] of quickButtons) trigger.setAttribute("aria-pressed", String(mode === kind));
    for (const radio of presetOptions.querySelectorAll("input")) {
      radio.checked = mode === "preset" && radio.value === preset;
    }
    if (mode === "preset") {
      quick.hidden = true;
      quick.replaceChildren();
      readSource = () => {
        const result = {preset};
        if (preset === balanced) {
          if (!sampleCount.validity.valid || !sampleSeed.validity.valid ||
              !Number.isSafeInteger(sampleCount.valueAsNumber) || !Number.isSafeInteger(sampleSeed.valueAsNumber)) {
            return {warning: "표본 문항 수는 양의 정수, 시드는 정수로 입력하세요."};
          }
          Object.assign(result, {n: sampleCount.valueAsNumber, seed: sampleSeed.valueAsNumber});
        }
        return {body: result};
      };
    }
  }

  function openQuick(kind, focus = false) {
    mode = kind;
    quick.hidden = false;
    quick.replaceChildren();
    let target;
    if (kind === "ids") {
      const ids = element("textarea");
      ids.rows = 2;
      ids.spellcheck = false;
      ids.value = pasted;
      if (sourceLabel) quick.append(element("p", "muted", sourceLabel));
      quick.append(field("문항 ID", ids), element("p", "hint", "쉼표, 공백 또는 줄바꿈으로 구분하세요."));
      target = ids;
      readSource = () => ({body: {ids: ids.value}});
      ids.addEventListener("input", () => {
        pasted = ids.value;
        resolveSoon();
      });
    } else {
      const eligible = kind === "all_wrong" ? getRuns().filter((run) => run.metrics) : getRuns();
      if (kind === "all_wrong") {
        const runs = element("fieldset", "quick-run-list");
        runs.append(element("legend", "", "실행 선택"));
        for (const run of eligible) {
          const {label, input} = checkLabel(runLabel(run), false);
          input.value = run.run_id;
          runs.append(label);
          target ??= input;
        }
        quick.append(runs);
        readSource = () => {
          const run_ids = [...runs.querySelectorAll("input:checked")].map(({value}) => value);
          return run_ids.length ? {body: {all_wrong: {run_ids}}} : {warning: "문항을 가져올 실행을 선택하세요."};
        };
      } else {
        const run = element("select");
        run.append(option("", "선택하세요"), ...eligible.map((entry) => option(entry.run_id, runLabel(entry))));
        quick.append(field("실행 선택", run));
        target = run;
        const statuses = element("fieldset", "actions choice-checks");
        if (kind === "from_run") {
          statuses.append(element("legend", "", "포함할 판정"));
          for (const [value, text] of [["wrong", "오답"], ["error", "오류"], ["unsubmitted", "미제출"]]) {
            const {label, input} = checkLabel(text, value === "wrong");
            input.value = value;
            statuses.append(label);
          }
          quick.append(statuses);
        }
        readSource = () => {
          if (!run.value) return {warning: "문항을 가져올 실행을 선택하세요."};
          if (kind === "same_as_run") return {body: {same_as_run: run.value}};
          const selected = [...statuses.querySelectorAll("input:checked")].map(({value}) => value);
          return selected.length ? {body: {from_run: {run_id: run.value, statuses: selected}}} :
            {warning: "포함할 판정을 선택하세요."};
        };
      }
      if (!eligible.length) {
        quick.append(element("p", "hint", "문항을 가져올 실행 기록이 없습니다."));
        readSource = () => ({});
      }
      quick.onchange = () => resolveSoon(0);
    }
    if (kind === "ids") quick.onchange = null;
    syncSource();
    resolveSoon(0);
    if (focus) target?.focus();
  }

  for (const [kind, trigger] of quickButtons) trigger.addEventListener("click", () => openQuick(kind, true));
  for (const input of [sampleCount, sampleSeed]) input.addEventListener("input", () => resolveSoon());

  for (const [key, title, values] of [
    ["difficulty", "난이도", difficulties], ["db_host", "DB 호스트", Object.keys(dataset.by_db_host)],
  ]) {
    if (!values.length) continue;
    const group = element("fieldset", "filter-group");
    group.append(element("legend", "", title));
    const chips = element("div", "actions");
    for (const value of values) {
      const chip = button(value, "button filter-chip");
      chip.setAttribute("aria-pressed", "false");
      chip.addEventListener("click", () => {
        const chosen = filters[key];
        if (chosen.has(value)) chosen.delete(value);
        else chosen.add(value);
        chip.setAttribute("aria-pressed", String(chosen.has(value)));
        resolveSoon(0);
      });
      chips.append(chip);
    }
    group.append(chips);
    $("question-filters").append(group);
  }

  function syncSave() {
    const available = !!(resolved?.ids.length && !resolved.unknown_ids.length);
    save.disabled = confirm.disabled = !available || saving;
  }

  function render(result, message = "", loading = false) {
    resolved = result;
    const total = result?.ids.length ?? 0;
    const breakdown = difficulties.map((name) =>
      `${name} ${count(result?.counts_by_difficulty[name] ?? 0)}`).join(" / ");
    const summary = loading ? "문항을 확인하는 중입니다." :
      `선택 ${count(total)}문항${breakdown ? ` · ${breakdown}` : ""}`;
    $("question-summary").textContent = summary;
    showMessage(warning, message);
    $("question-preview").hidden = !result?.sample.length;
    $("preview-count").textContent = result?.sample.length ? `(처음 ${count(result.sample.length)}문항)` : "";
    $("preview-list").replaceChildren(...(result?.sample ?? []).map((item) => {
      const row = element("li");
      row.append(element("strong", "", item.id), element("span", "", item.question));
      return row;
    }));
    syncSave();
    const selection = result && {ids: result.ids, preset: result.preset, rule: result.rule};
    // A rerun starts with exact saved IDs. Preserve their provenance until the IDs are edited.
    if (selection && mode === "ids" && saved && pasted === saved.ids.join(", ")) {
      Object.assign(selection, {preset: saved.preset, rule: saved.rule});
    }
    onChange(selection, summary, !!result?.unknown_ids.length, result?.clickhouse_warnings, result?.selected_hosts);
  }

  function resolveSoon(delay = 180) {
    clearTimeout(timer);
    pending?.abort();
    const controller = new AbortController();
    pending = controller;
    const resolveSignal = AbortSignal.any([signal, controller.signal]);
    const {body, warning: incomplete} = readSource();
    render(null, incomplete, !!body);
    if (!body) return;
    for (const [key, values] of Object.entries(filters)) {
      if (values.size) body[key] = [...values];
    }
    timer = setTimeout(async () => {
      try {
        const result = await post("/api/questions/resolve", resolveSignal, body);
        if (resolveSignal.aborted) return;
        const unknown = result.unknown_ids;
        render(result, unknown.length ?
          `골든셋에서 찾을 수 없는 문항 ID가 있습니다. ${unknown.join(", ")}. 문항 ID를 확인하세요.` :
          result.ids.length ? "" : "조건에 맞는 문항이 없습니다. 문항 선택이나 필터를 바꿔 보세요.");
      } catch (error) {
        if (!resolveSignal.aborted && !onDatasetError(error)) {
          render(null, errorText(error, "문항 선택을 확인하세요."));
        }
      }
    }, delay);
  }
  signal.addEventListener("abort", () => clearTimeout(timer), {once: true});

  function closePreset() {
    editor.hidden = true;
    save.setAttribute("aria-expanded", "false");
    if (!save.disabled) save.focus();
  }
  save.addEventListener("click", () => {
    if (!editor.hidden) {
      closePreset();
      return;
    }
    showMessage($("preset-message"));
    editor.hidden = false;
    save.setAttribute("aria-expanded", "true");
    $("preset-name").focus();
  });
  $("cancel-preset").addEventListener("click", closePreset);
  confirm.addEventListener("click", async () => {
    const name = $("preset-name").value.trim();
    const message = $("preset-message");
    if (!name) {
      showMessage(message, "프리셋 이름을 입력하세요.");
      $("preset-name").focus();
      return;
    }
    saving = true;
    syncSave();
    const ids = resolved.ids;
    try {
      const created = await post(presetsURL, signal, {
        name, description: $("preset-description").value.trim(), ids,
      });
      if (signal.aborted) return;
      presets.push({...created, count: ids.length});
      renderPresets();
      showMessage(message, `‘${created.name}’ 프리셋을 저장했습니다.`);
      $("preset-name").value = $("preset-description").value = "";
      saving = false;
      syncSave();
      closePreset();
    } catch (error) {
      if (!signal.aborted) showMessage(message, errorText(error, "프리셋 이름을 확인하세요."));
    } finally {
      saving = false;
      if (!signal.aborted) syncSave();
    }
  });

  renderPresets();
  if (mode === "ids") openQuick("ids");
  else {
    syncSource();
    resolveSoon(0);
  }
}
