import {$, count, element, errorText, get, post, showMessage} from "./ui.js";

const dateFormat = new Intl.DateTimeFormat("sv-SE", {dateStyle: "short", timeStyle: "short"});
const active = (status) => status === "queued" || status === "running";
const warnings = {
  nondeterministic: "반복 실행 결과가 다름",
  volatile_sql: "실행 시점에 따라 달라지는 함수 사용",
  zero_rows: "결과 0행",
  many_rows: "결과 10,000행 초과",
  execution_failed: "정답 SQL 실행 실패",
};
const changes = {
  gold_changed: "골든셋 문항, SQL 또는 호스트 변경",
  result_changed: "결과 변경",
  execution_failed: "정답 SQL 실행 실패",
};

export function snapshotDate(timestamp) {
  return dateFormat.format(new Date(timestamp));
}

function issueList(container, groups) {
  container.replaceChildren();
  for (const [label, items] of groups) {
    if (!items.length) continue;
    const list = element("ul", "gold-issue-list");
    for (const item of items) list.append(element("li", "", item));
    container.append(element("h3", "", `${label} · ${count(items.length)}문항`), list);
  }
  container.hidden = !container.children.length;
}

export async function goldSettings(signal) {
  const summary = $("gold-summary");
  const make = $("make-gold");
  const verify = $("verify-gold");
  const progress = $("gold-progress");
  const statusLine = $("gold-status");
  const failure = $("gold-error");
  const verifyResults = $("gold-verify-results");
  const issues = $("gold-issues");
  let state;
  let busy = false;
  let source;

  const updateButtons = () => {
    make.disabled = busy;
    verify.disabled = busy || !state?.snapshot;
  };

  async function refresh() {
    const latest = await get("/api/gold", signal);
    if (signal.aborted) return;
    state = latest;
    const snapshot = state.snapshot;
    if (snapshot) {
      const time = element("time", "num", snapshotDate(snapshot.created_at));
      time.dateTime = snapshot.created_at;
      summary.replaceChildren("활성 스냅샷 ", time,
        ` · ${count(snapshot.item_count)}문항 · 실패 ${count(snapshot.failure_count)} · 경고 ${count(snapshot.warning_count)}`);
      if (state.different_gold) summary.append(" · ", element("span", "ledger-difference", "골든셋 다름"));
    } else {
      summary.textContent = "활성 스냅샷이 없습니다. 스냅샷을 만들면 정답 결과를 재사용할 수 있습니다.";
    }
    issueList(issues, Object.entries(warnings).map(([key, label]) => [
      label,
      state.issues.filter((item) => key === "execution_failed" ? !item.ok : item.warnings.includes(key))
        .map((item) => key === "execution_failed" && item.error ? `${item.id} · ${item.error}` : item.id),
    ]));
  }

  function showProgress(event) {
    progress.hidden = false;
    progress.max = event.total;
    progress.value = event.done;
    showMessage(statusLine, `스냅샷 생성 중 · ${count(event.done)}/${count(event.total)}문항`);
  }

  function watch(job) {
    busy = true;
    updateButtons();
    showMessage(statusLine, job.job_status === "queued" ? "스냅샷 생성 대기 중" : "스냅샷 생성 중");
    const events = new EventSource(`/api/gold/events/${encodeURIComponent(job.job_id)}`);
    source = events;

    async function finish(record) {
      events.close();
      source = undefined;
      progress.hidden = true;
      try {
        await refresh();
        if (signal.aborted) return;
        if (record.job_status === "done") {
          showMessage(statusLine, "스냅샷을 생성하고 활성화했습니다.");
        } else {
          showMessage(statusLine);
          showMessage(failure, errorText(record.error || "스냅샷 생성이 중단됐습니다.", "스냅샷 상태를 확인하고 다시 시도하세요."));
        }
      } catch (error) {
        if (!signal.aborted) showMessage(failure, errorText(error, "설정에서 스냅샷 상태를 다시 확인하세요."));
      } finally {
        busy = false;
        updateButtons();
      }
    }

    events.addEventListener("snapshot", (event) => {
      const record = JSON.parse(event.data);
      if (!active(record.job_status)) void finish(record);
      else if (record.progress.length) showProgress(record.progress.at(-1));
    });
    events.addEventListener("progress", (event) => showProgress(JSON.parse(event.data)));
    events.addEventListener("status", (event) => {
      const record = JSON.parse(event.data);
      if (!active(record.job_status)) void finish(record);
      else if (progress.hidden) showMessage(statusLine, "스냅샷 생성 중");
    });
    events.addEventListener("error", () => void finish({error: "진행 상태 연결이 끊겼습니다."}));
  }

  signal.addEventListener("abort", () => source?.close(), {once: true});
  make.addEventListener("click", async () => {
    busy = true;
    updateButtons();
    showMessage(failure);
    showMessage(statusLine);
    verifyResults.hidden = true;
    try {
      const job = await post("/api/gold/snapshot", signal);
      if (!signal.aborted) watch(job);
    } catch (error) {
      if (!signal.aborted) {
        showMessage(failure, errorText(error, "ClickHouse 연결을 확인한 뒤 다시 시도하세요."));
        busy = false;
        updateButtons();
      }
    }
  });

  verify.addEventListener("click", async () => {
    busy = true;
    updateButtons();
    showMessage(failure);
    verifyResults.hidden = true;
    showMessage(statusLine, "데이터 고정 여부를 확인하는 중입니다.");
    try {
      const report = await post("/api/gold/verify", signal);
      if (signal.aborted) return;
      showMessage(statusLine, `${count(report.checked)}문항 확인 · 차이 ${count(report.changed.length)}문항`);
      issueList(verifyResults, Object.entries(changes).map(([key, label]) => [
        label, report.changed.filter((item) => item.reason === key).map((item) => item.id),
      ]));
    } catch (error) {
      if (!signal.aborted) {
        showMessage(statusLine);
        showMessage(failure, errorText(error, "활성 스냅샷과 ClickHouse 연결을 확인하세요."));
      }
    } finally {
      busy = false;
      updateButtons();
    }
  });

  async function loadStatus() {
    try {
      await refresh();
      if (!signal.aborted && !busy && active(state?.job?.job_status)) watch(state.job);
    } catch (error) {
      if (!signal.aborted) {
        summary.textContent = "활성 스냅샷을 읽을 수 없습니다.";
        showMessage(failure, errorText(error, "스냅샷 경로를 확인하세요."));
      }
    } finally {
      updateButtons();
    }
  }
  await loadStatus();
  return loadStatus;
}
