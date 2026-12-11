export const $ = (id) => document.getElementById(id);
const number = new Intl.NumberFormat("ko-KR", {maximumFractionDigits: 0});

export function element(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined && text !== null) node.textContent = text;
  return node;
}

export function option(value, label) {
  return new Option(label, value);
}

export function showMessage(node, message) {
  if (node.textContent !== (message || "")) node.textContent = message || "";
  node.hidden = !message;
}

export function count(value) {
  return Number.isFinite(value) ? number.format(value) : "—";
}

export async function request(url, {signal, method = "GET", json} = {}) {
  const headers = method === "GET" ? {} : {"X-NLB": "1"};
  if (json !== undefined) headers["Content-Type"] = "application/json";
  const response = await fetch(url, {
    method, headers, signal, body: JSON.stringify(json),
  });
  if (!response.ok) {
    const payload = await response.json().catch(() => null);
    const message = typeof payload?.detail === "string" ? payload.detail : `요청 실패 (${response.status})`;
    throw Object.assign(new Error(message), {status: response.status, settingsUrl: payload?.settings_url});
  }
  return response;
}

export async function get(url, signal) {
  return (await request(url, {signal})).json();
}

export async function post(url, signal, json) {
  return (await request(url, {signal, method: "POST", json})).json();
}

export function errorText(error, recovery) {
  const message = error instanceof Error ? error.message : error;
  const missing = /^Missing environment variables? ([A-Za-z_][A-Za-z0-9_]*(?:, [A-Za-z_][A-Za-z0-9_]*)*)/.exec(message);
  if (missing) return `${missing[1]} 값이 비어 있습니다. .env에 값을 넣고 서버를 다시 시작하세요.`;
  if (message === "Failed to fetch") return "서버에 연결할 수 없습니다. nlb serve를 실행한 뒤 페이지를 새로고침하세요.";
  return `${message} · ${recovery}`;
}

export function button(text, className = "button") {
  const node = element("button", className, text);
  node.type = "button";
  return node;
}

export function checkLabel(text, checked, type = "checkbox") {
  const label = element("label", "check-label");
  const input = element("input");
  input.type = type;
  input.checked = checked;
  label.append(input, element("span", "", text));
  return {label, input};
}

export function field(text, input) {
  const wrapper = element("label", "field");
  wrapper.append(element("span", "field-label", text), input);
  return wrapper;
}

const blockedReasons = {
  "Query execution, data changes, or a reserved tool name are blocked":
    "쿼리 실행, 데이터 변경, 예약된 도구 이름은 허가할 수 없습니다.",
  "Blocked by the server denylist": "서버 설정의 차단 목록에 있습니다.",
  "Tool name contains credentials": "도구 이름에 인증 정보가 포함되어 있습니다.",
};

export function toolChoices(tools, selected, change, remove) {
  const list = element("fieldset", "tool-list");
  list.append(element("legend", "sr-only", "도구"));
  const available = new Map(tools.map((tool) => [tool.name, tool]));
  for (const tool of [...tools, ...[...selected].filter((name) => !available.has(name))
    .map((name) => ({name, blocked: true, missing: true, reason: "현재 도구 목록에 없습니다."}))]) {
    const row = element("div", "tool-row");
    const {label, input} = checkLabel(tool.name, selected.has(tool.name) && !tool.blocked);
    const text = label.lastElementChild;
    text.className = "tool-name";
    if (tool.description) text.append(element("span", "hint", tool.description));
    if (tool.blocked) {
      input.disabled = true;
      text.append(element("span", "hint blocked-reason",
        tool.missing ? tool.reason :
          `차단됨 · ${blockedReasons[tool.reason] ?? (tool.reason || "이 도구를 허가할 수 없습니다.")}`));
    }
    input.addEventListener("change", () => change(tool.name, input.checked, input));
    row.append(label);
    if (tool.blocked && selected.has(tool.name)) {
      const discard = button("선택 해제");
      discard.setAttribute("aria-label", `${tool.name} 선택 해제`);
      discard.addEventListener("click", () => remove(tool.name));
      row.append(discard);
    }
    list.append(row);
  }
  if (!tools.length && !selected.size) list.append(element("p", "hint", "도구가 없습니다."));
  return list;
}

export const settingsURL = (kind, id) =>
  `/api/settings/${kind}${id === undefined ? "" : `/${encodeURIComponent(id)}`}`;

export const verify = (kind, id, signal) => post(`${settingsURL(kind, id)}/verify`, signal);

export function verifyError(error) {
  if (/^Missing environment variables? /.test(error instanceof Error ? error.message : error)) {
    return errorText(error, "");
  }
  return error instanceof Error ? errorText(error, "URL과 인증 설정을 확인하세요.") : error;
}
