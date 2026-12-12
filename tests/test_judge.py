import asyncio
import csv
import json
from pathlib import Path
from threading import Event
from typing import Self
from collections.abc import Sequence

import httpx
import pytest
from fastapi.testclient import TestClient

from nl2sql_bench.cli import main
from nl2sql_bench.config import LLMConfig
from nl2sql_bench.llm.base import LLMResponse, Message, ToolSpec, Usage
from nl2sql_bench.scoring import judge
from tests.test_settings_web import request, settings_client
from tests.test_web import paths


def result(qid: str, reason: str | None = "values", **fields: object) -> dict:
    preview = {"columns": ["n"], "column_types": ["String"], "rows": [["a" * 250], ["b"]]}
    return {
        "id": qid, "ex": reason is None, "mismatch_reason": reason, "status": "ok",
        "question": "Show the values.", "gold_sql": "SELECT 'a'", "pred_sql": "SELECT 'b'",
        "gold_exec": {"ok": True, "rows": 2}, "pred_exec": {"ok": True, "rows": 2},
        "gold_preview": preview, "pred_preview": preview, **fields,
    }


class FakeJudge:
    def __init__(self, *replies: str | Exception) -> None:
        self.replies = iter(replies)
        self.inputs: list[dict] = []

    async def chat(self, messages: Sequence[Message], tools: Sequence[ToolSpec] | None = None) -> LLMResponse:
        assert messages[0].role == "system" and tools is None
        self.inputs.append(json.loads(messages[1].content or ""))
        value = next(self.replies)
        if isinstance(value, Exception):
            raise value
        return LLMResponse(Message("assistant", value), Usage(12, 4))


VALID = '{"verdict":"equivalent","reason":"두 쿼리는 같은 값을 계산합니다."}'


def test_judge_selects_successful_result_mismatches_and_bounds_payload() -> None:
    rows = [
        result("correct", None), result("timeout", "timeout"), result("no_sql", "no_sql"),
        result("gold_error", "gold_error"), result("pred_error", "pred_error"),
        result("blocked", status="policy_block"), result("failed", pred_exec={"ok": False}),
        result("values"), result("columns", "column_count"), result("order", "order"), result("rows", "row_count"),
    ]
    client = FakeJudge(VALID, VALID, VALID)
    verdicts = asyncio.run(judge.judge_items(rows, client, "fixture", preview_rows=1, limit=3, reference_date="2026-01-01"))
    assert [row["id"] for row in verdicts] == ["values", "columns", "order"]
    payload = client.inputs[0]
    assert payload["reference_date"] == "2026-01-01"
    assert payload["mismatch_reason"] == "values"
    assert payload["gold_sql"] == "SELECT 'a'"
    assert payload["pred"]["columns"] == ["n"]
    assert payload["pred"]["column_types"] == ["String"]
    assert payload["pred"]["row_count"] == 2
    assert len(payload["pred"]["rows"]) == 1
    assert len(payload["pred"]["rows"][0][0]) == 200
    assert verdicts[0]["input_tokens"] == 12 and verdicts[0]["output_tokens"] == 4


@pytest.mark.parametrize(("reply", "verdict"), [
    (VALID, "equivalent"), ("\x60\x60\x60json\n" + VALID + "\n\x60\x60\x60", "equivalent"),
    ("not JSON", "unclear"), ('{"verdict":"different","reason":null}', "unclear"),
    ('{"verdict":"different","reason":"집계 단위가 다릅니다."}', "different"),
])
def test_judge_parses_response_without_retrying(reply: str, verdict: str) -> None:
    client = FakeJudge(reply)
    [record] = asyncio.run(judge.judge_items([result("q")], client, "fixture"))
    assert record["verdict"] == verdict and record["llm_calls"] == 1
    if verdict == "unclear":
        assert record["reason"] == "판정 응답 파싱 실패"


def test_judge_retries_transport_error_once() -> None:
    client = FakeJudge(httpx.ReadTimeout("internal detail"), VALID)
    [record] = asyncio.run(judge.judge_items([result("q")], client, "fixture"))
    assert record["verdict"] == "equivalent"
    assert record["llm_calls"] == 2
    client = FakeJudge(httpx.ReadTimeout("internal detail"), httpx.ReadTimeout("internal detail"))
    [record] = asyncio.run(judge.judge_items([result("q")], client, "fixture"))
    assert record["verdict"] == "unclear"
    assert "internal detail" not in record["reason"]


def test_auxiliary_metrics_keep_official_denominator_and_use_review_history() -> None:
    rows = [result("correct", None), result("a"), result("b"), result("c"), result("error", "gold_error")]
    verdicts = {
        "a": {"verdict": "equivalent", "llm_calls": 2, "input_tokens": 10, "output_tokens": 5},
        "b": {"verdict": "different", "llm_calls": 1, "input_tokens": 10, "output_tokens": 5},
    }
    reviews = {
        "a": {"decision": "keep_incorrect", "judge_verdict": "equivalent"},
        "b": {"decision": "accept", "judge_verdict": "equivalent"},
        "c": {"decision": "accept", "judge_verdict": "different"},
    }
    metrics = judge.auxiliary_metrics(rows, verdicts, reviews)
    assert metrics["ex"] == .25
    assert metrics["ex_judge"] == .5
    assert metrics["ex_review"] == .75
    assert metrics["judge_agreement_count"] == 1
    assert metrics["reviewed_count"] == 3
    assert metrics["judge_agreement"] == pytest.approx(1 / 3)
    assert metrics["judge_calls"] == 3 and metrics["judge_tokens"] == 30


def test_judge_settings_reject_external_models(settings_client: TestClient) -> None:
    connection = {"id": "judge-gateway", "name": "Judge Gateway", "base_url": "https://fixture.test/v1",
                  "model_ids": ["reviewer"]}
    request(settings_client, "POST", "/api/settings/connections", 201, json=connection)
    selection = {"connection_id": "judge-gateway", "model_id": "reviewer", "enabled": True}
    request(settings_client, "PUT", "/api/settings/judge", 422, json=selection)
    request(settings_client, "PUT", "/api/settings/connections/judge-gateway", json={"internal": True})
    request(settings_client, "PUT", "/api/settings/judge", 422, json={**selection, "model_id": "missing"})
    saved = request(settings_client, "PUT", "/api/settings/judge", json=selection)
    assert saved["enabled"] is True
    assert saved["preview_rows"] == 10 and saved["max_items"] == 200
    request(settings_client, "PUT", "/api/settings/connections/judge-gateway", json={"internal": False})
    assert request(settings_client, "GET", "/api/settings/judge")["available"] is False


def test_web_judge_and_review_publish_auxiliary_scores(
    settings_client: TestClient, paths: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    from nl2sql_bench.pipeline import judge as job
    from tests.test_web import await_state

    class Client(FakeJudge):
        def __init__(self, config: LLMConfig, *, retry: bool) -> None:
            assert config.temperature == 0 and not retry
            super().__init__(VALID)

        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(self, *exc: object) -> None:
            pass

    monkeypatch.setattr(job, "OpenAICompatClient", Client)
    client = settings_client
    directory = paths[1] / "aux"
    directory.mkdir()
    results = directory / "results.jsonl"
    results.write_text(json.dumps(result("q/1")) + "\n", encoding="utf-8")
    original = results.read_bytes()
    summary = {"meta": {"model": "reviewer", "system": "fixture"}, "metrics": {"overall": {"ex": 0}}}
    (directory / "summary.json").write_text(json.dumps(summary), encoding="utf-8")

    request(client, "POST", "/api/settings/connections", 201, json={
        "id": "internal", "name": "Internal", "base_url": "https://fixture.test/v1", "internal": True,
        "model_ids": ["reviewer"],
    })
    request(client, "PUT", "/api/settings/judge", json={"connection_id": "internal", "model_id": "reviewer"})
    request(client, "POST", "/api/runs/aux/judge", 202)
    finished = await_state(client, "aux", "done")
    assert finished["judge"]["metrics"]["ex_judge"] == 1
    assert finished["summary"] == summary
    assert "같습니다" in finished["judge"]["warning"]
    item = request(client, "GET", "/api/runs/aux/items", params={"qid": "q/1"})
    assert item["judge"]["verdict"] == "equivalent"
    request(client, "PUT", "/api/runs/aux/review", 409, json={
        "id": "q/1", "decision": "accept", "judge_verdict": "different",
    })
    for decision, rate in (("accept", 1), ("keep_incorrect", 0)):
        request(client, "PUT", "/api/runs/aux/review", json={
            "id": "q/1", "decision": decision, "judge_verdict": "equivalent",
        })
        metrics = request(client, "GET", "/api/runs/aux")["judge"]["metrics"]
        assert metrics["ex_review"] == rate and metrics["judge_agreement"] == rate
        assert metrics["reviewed_count"] == 1
    assert (directory / "report.md").is_file()
    assert "EX (검토 반영, 보조)" in (directory / "report.md").read_text(encoding="utf-8")
    assert results.read_bytes() == original


    # A partial rerun can omit a previously reviewed item. The decision still contributes
    # to the auxiliary score and remains editable from the historical judgment.
    settings = paths[1].parent / "settings" / "settings.json"
    (directory / judge.JUDGE_FILE).write_text("interrupted write\n", encoding="utf-8")
    assert request(client, "GET", "/api/runs/aux")["summary"] == summary
    assert main(["judge", str(directory), "--settings", str(settings), "--limit", "0"]) == 0
    assert (directory / judge.JUDGE_FILE).read_bytes() == b""
    item = request(client, "GET", "/api/runs/aux/items", params={"qid": "q/1"})
    assert item["judge"]["historical"] is True
    request(client, "PUT", "/api/runs/aux/review", json={
        "id": "q/1", "decision": "accept", "judge_verdict": "equivalent",
    })
    assert request(client, "GET", "/api/runs/aux")["judge"]["metrics"]["ex_review"] == 1

    from nl2sql_bench.report.ledger import append_ledger

    append_ledger(paths[1] / "ledger.jsonl", {"run_id": "aux", "run_dir": "aux", "ex": 0})
    output = paths[1].parent / "ledger.csv"
    assert main(["ledger", "--runs-dir", str(paths[1]), "--csv", str(output)]) == 0
    with output.open(newline="", encoding="utf-8") as source:
        [row] = csv.DictReader(source)
    assert row["ex"] == "0" and row["ex_judge"] == "0.0" and row["ex_review"] == "1.0"


def test_cancelled_judge_keeps_previous_file(
    settings_client: TestClient, paths: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    from nl2sql_bench.pipeline import judge as job
    from tests.test_web import await_state

    entered = Event()
    stopped = Event()

    class Client:
        def __init__(self, config: LLMConfig, *, retry: bool) -> None:
            assert config.model == "reviewer" and not retry

        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(self, *exc: object) -> None:
            stopped.set()

        async def chat(self, messages: Sequence[Message], tools: Sequence[ToolSpec] | None = None) -> LLMResponse:
            entered.set()
            await asyncio.Event().wait()
            raise AssertionError("The job should be cancelled")

    monkeypatch.setattr(job, "OpenAICompatClient", Client)
    directory = paths[1] / "cancellable"
    directory.mkdir()
    (directory / "results.jsonl").write_text(json.dumps(result("q")) + "\n", encoding="utf-8")
    (directory / "summary.json").write_text('{"metrics":{"overall":{"ex":0}}}', encoding="utf-8")
    sidecar = directory / judge.JUDGE_FILE
    previous = json.dumps({
        "id": "q", "verdict": "equivalent", "reason": "같은 답입니다.",
        "llm_calls": 1, "input_tokens": 12, "output_tokens": 4,
    }) + "\n"
    sidecar.write_text(previous, encoding="utf-8")
    client = settings_client
    request(client, "POST", "/api/settings/connections", 201, json={
        "id": "internal", "name": "Internal", "base_url": "https://fixture.test/v1", "internal": True,
        "model_ids": ["reviewer"],
    })
    request(client, "PUT", "/api/settings/judge", json={"connection_id": "internal", "model_id": "reviewer"})
    request(client, "POST", "/api/runs/cancellable/judge", 202)
    assert entered.wait(3)
    request(client, "POST", "/api/runs/cancellable/cancel", 202)
    await_state(client, "cancellable", "cancelled")
    assert stopped.is_set()
    assert sidecar.read_text(encoding="utf-8") == previous


def test_new_runs_apply_judge_default_and_allow_opt_out(
    settings_client: TestClient, paths: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    from nl2sql_bench.pipeline import judge as job
    from tests.test_web import await_state

    class Client(FakeJudge):
        def __init__(self, config: LLMConfig, *, retry: bool) -> None:
            super().__init__()

        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(self, *exc: object) -> None:
            pass

    monkeypatch.setattr(job, "OpenAICompatClient", Client)
    client = settings_client
    request(client, "POST", "/api/settings/connections", 201, json={
        "id": "internal", "name": "Internal", "base_url": "https://fixture.test/v1", "internal": True,
        "model_ids": ["reviewer"],
    })
    request(client, "PUT", "/api/settings/judge", json={
        "enabled": True, "connection_id": "internal", "model_id": "reviewer",
    })
    request(client, "POST", "/api/runs", 202, json={"run_id": "auto", "system": "sample"})
    auto = await_state(client, "auto", "done")
    assert auto["run_meta"]["judge"]["model_id"] == "reviewer"
    assert (paths[1] / "auto" / judge.JUDGE_FILE).is_file()
    assert auto["judge"]["metrics"]["judge_calls"] == 0
    request(client, "POST", "/api/runs", 202, json={"run_id": "off", "system": "sample", "judge_enabled": False})
    off = await_state(client, "off", "done")
    assert off["summary"]["metrics"]["overall"]["ex"] == 1
    assert off["judge"]["metrics"] is None
