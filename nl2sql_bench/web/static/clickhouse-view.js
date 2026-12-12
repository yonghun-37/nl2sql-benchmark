import {$, button, count, element, errorText, field, get, option, post, request, showMessage} from "./ui.js";

const booleanOptions = [["true", "켜짐"], ["false", "꺼짐"]];
const fields = [
  ["port", "포트", "number"],
  ["username", "사용자", "text"],
  ["password", "비밀번호", "password"],
  ["database", "데이터베이스", "text"],
  ["secure", "TLS", booleanOptions],
  ["settings_mode", "설정 전송", [["auto", "자동 (auto)"], ["send", "항상 전송 (send)"], ["none", "전송 안 함 (none)"]]],
  ["use_env_proxy", "시스템 프록시 사용", booleanOptions],
];

export async function clickhouseSettings(signal, focusCheck, afterSave, {solver = false} = {}) {
  const section = solver ? "solver-clickhouse" : "clickhouse";
  const url = `/api/settings/${section}`;
  const container = $(`${section}-profiles`);
  const checkAll = $(`check-${section}`);
  const output = $(`${section}-output`);
  const status = $(`${section}-status`);
  const checkStatus = $(`${section}-check-status`);
  const warnings = solver ? $(`${section}-warnings`) : null;
  const profileFields = solver ? [["host", "접속 호스트", "text"], ...fields] : fields;
  let state;

  async function check(control, result, feedback, host, warningLine = warnings) {
    control.disabled = true;
    showMessage(result);
    if (warningLine) showMessage(warningLine);
    showMessage(feedback, solver ? "풀이용 계정의 연결과 권한을 점검하는 중입니다." : "ClickHouse 연결과 정답 SQL을 점검하는 중입니다.");
    try {
      const report = await post(`${url}/check`, signal, host ? {host} : {});
      if (signal.aborted) return;
      showMessage(result, report.output);
      if (warningLine) showMessage(warningLine, report.warnings?.join("\n"));
      showMessage(feedback, report.ok ? "점검을 마쳤습니다." :
        report.output ? "점검 결과에서 실패 원인을 확인하세요." : "골든셋에 점검할 호스트가 없습니다.");
    } catch (error) {
      if (!signal.aborted) showMessage(feedback, errorText(error, "ClickHouse 연결 설정을 확인하세요."));
    } finally {
      control.disabled = false;
    }
  }

  function profile(host, settings, opened) {
    const details = element("details", "ch-profile");
    details.name = `${section}-profile`;
    details.open = host === opened;
    const heading = element("summary", "", host === null ? "기본 프로필" : `${host} · ${count(settings.count)}문항`);
    if (settings.warning) heading.append(element("span", "ch-warning", settings.warning));
    const form = element("form", "form-stack ch-profile-form");
    const controls = element("div", "ch-fields");
    const inputs = new Map();
    for (const [key, label, kind] of profileFields) {
      const input = element(Array.isArray(kind) ? "select" : "input");
      inputs.set(key, input);
      const current = settings.values[key];
      const source = key === "password" ? settings.password_source : settings.sources[key];
      const saved = settings.overrides[key];
      if (Array.isArray(kind)) {
        input.append(option("", "상속"), ...kind.map(([value, text]) => option(value, text)));
        input.value = saved == null ? "" : String(saved);
      } else {
        input.type = kind;
        input.value = saved ?? "";
        if (key === "port") {
          input.min = 1;
          input.max = 65535;
        }
        input.placeholder = key === "password" ? "새 비밀번호 또는 ${VAR}" : String(current ?? host ?? "");
        if (key === "password") input.autocomplete = "new-password";
      }
      const row = field(label, input);
      const shown = key === "password" ? (settings.password_set ? "등록됨" : "비어 있음") :
        Array.isArray(kind) ? kind.find(([value]) => value === String(current))?.[1] ?? String(current) :
          current ?? (key === "host" ? host ?? "자동 선택" : "");
      row.append(element("span", "hint", `${shown} · ${source}`));
      controls.append(row);
    }
    const passwordAction = element("select");
    passwordAction.append(option("", "유지 또는 새 비밀번호 입력"), option("empty", "빈 비밀번호 사용"));
    if (settings.password_override) passwordAction.append(option("inherit", "저장한 비밀번호 삭제 및 상속"));
    passwordAction.addEventListener("change", () => { inputs.get("password").disabled = !!passwordAction.value; });
    const actions = element("div", "actions");
    const save = button("저장", "button primary");
    save.type = "submit";
    actions.append(save);
    const statusLine = element("p", "muted");
    statusLine.setAttribute("role", "status");
    statusLine.hidden = true;
    const result = element("pre", "ch-output");
    result.hidden = true;
    const warningLine = solver ? element("p", "notice error") : null;
    if (warningLine) {
      warningLine.setAttribute("role", "status");
      warningLine.hidden = true;
    }
    if (host !== null) {
      const connect = button(solver ? "점검" : "연결 확인");
      connect.setAttribute("aria-label", `${host} ${solver ? "풀이용 계정 점검" : "연결 확인"}`);
      connect.addEventListener("click", () => void check(connect, result, statusLine, host, warningLine));
      actions.append(connect);
    }
    form.append(controls, field("비밀번호 변경 방식", passwordAction));
    form.append(actions, statusLine, result);
    if (warningLine) form.append(warningLine);
    details.append(heading, form);

    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      const values = {};
      for (const [key, input] of inputs) {
        if (key === "password") {
          if (passwordAction.value === "inherit") values.password = null;
          else if (passwordAction.value === "empty") values.password = "";
          else if (input.value) values.password = input.value;
        } else if (!input.value) {
          values[key] = null;
        } else if (key === "port") {
          values[key] = input.valueAsNumber;
        } else if (key === "secure" || key === "use_env_proxy") {
          values[key] = input.value === "true";
        } else {
          values[key] = input.value;
        }
      }
      save.disabled = true;
      try {
        const response = await request(url, {method: "PUT", signal, json: {host, values}});
        state = await response.json();
        if (signal.aborted) return;
        showMessage(status, "ClickHouse 연결 프로필을 저장했습니다.");
        render(host);
        afterSave();
        container.querySelector("details[open] summary")?.focus();
      } catch (error) {
        if (!signal.aborted) showMessage(statusLine, errorText(error, "프로필 값을 확인하세요."));
      } finally {
        save.disabled = false;
      }
    });
    return details;
  }

  function render(opened) {
    container.replaceChildren(
      profile(null, state.default, opened),
      ...Object.entries(state.hosts).map(([host, settings]) => profile(host, settings, opened)),
    );
  }

  checkAll.addEventListener("click", () => void check(checkAll, output, checkStatus));
  async function refresh() {
    try {
      state = await get(url, signal);
      if (signal.aborted) return;
      render(null);
      checkAll.disabled = false;
    } catch (error) {
      if (!signal.aborted) showMessage(status, errorText(error, "ClickHouse 연결 설정을 확인하세요."));
    }
  }
  await refresh();
  if (focusCheck && !signal.aborted) checkAll.focus();
  return refresh;
}
