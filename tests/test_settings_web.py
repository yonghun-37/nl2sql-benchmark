import asyncio
import json
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from nl2sql_bench.config import MCPConfig, SystemConfig
from nl2sql_bench.llm.base import ToolSpec
from nl2sql_bench.systems.base import NL2SQLSystem
from tests.test_web import Solver, await_state, executor, paths

_HEADERS = {"X-NLB": "1"}
_KEY = "synthetic-discovery-api-key"
_HEADER = "synthetic-discovery-header"
_TOKEN = "synthetic-discovery-bearer"
_CONNECTION = {"id": "fixture", "name": "Fixture", "base_url": "https://models.test/v1"}


@pytest.fixture
def settings_client(tmp_path: Path, paths: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    from nl2sql_bench.web.app import create_app

    (tmp_path / "prompts").mkdir()
    (tmp_path / "prompts" / "llm_only.md").write_text("Read the schema.", encoding="utf-8")
    (tmp_path / "prompts" / "llm_mcp.md").write_text("Read the schema.", encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    @asynccontextmanager
    async def open_solver(config: SystemConfig) -> AsyncIterator[NL2SQLSystem]:
        solver = Solver()
        solver.name = config.name
        yield solver

    with TestClient(create_app(*paths, settings_path=tmp_path / "settings" / "settings.json",
                               system_factory=open_solver, executor_factory=executor),
                    base_url="http://localhost") as client:
        yield client


def request(client: TestClient, method: str, url: str, expected: int = 200, **kwargs: Any) -> Any:
    response = client.request(method, url, headers=_HEADERS, **kwargs)
    assert response.status_code == expected, response.text
    for secret in (_KEY, _HEADER, _TOKEN):
        assert secret not in response.text
    return response.json() if response.content else None


def test_connection_masking_filter_and_refresh(settings_client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    from nl2sql_bench import model_registry

    monkeypatch.setenv("TEST_WEB_NLB_KEY", f' "{_KEY[:13]}\n{_KEY[13:]}" ')
    requests: list[httpx.Request] = []
    proxy_options: list[bool] = []
    status = 200
    now = 0
    rotate_key = False

    def server(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if status == 0:
            raise httpx.ReadTimeout(_KEY, request=request)
        if rotate_key:
            monkeypatch.setenv("TEST_WEB_NLB_KEY", "synthetic-rotated-key")
            return httpx.Response(200, json={"data": [{"id": _KEY}]})
        return httpx.Response(status, json={"object": "list", "data": [
            {"id": "kept", "object": "model", "owned_by": "fixture"},
            {"id": "filtered", "object": "model", "owned_by": "fixture"},
        ], "message": _KEY})

    def http_client(*, timeout: float, trust_env: bool = True) -> httpx.AsyncClient:
        proxy_options.append(trust_env)
        return httpx.AsyncClient(transport=httpx.MockTransport(server), timeout=timeout, trust_env=trust_env)

    monkeypatch.setattr(model_registry, "AsyncClient", http_client)
    monkeypatch.setattr(model_registry, "monotonic", lambda: now)
    client = settings_client
    entry = request(client, "POST", "/api/settings/connections", 201, json={
        **_CONNECTION, "api_key": "${TEST_WEB_NLB_KEY}", "headers": {"X-Extra": _HEADER},
        "model_ids": ["kept"], "prefix_id": "work", "use_env_proxy": False,
    })
    assert entry["api_key"] == {"set": True, "env": "TEST_WEB_NLB_KEY"}
    assert entry["headers"]["X-Extra"] == {"set": True, "env": None}
    request(client, "GET", "/api/settings/connections")
    saved = request(client, "GET", "/api/settings/connections/fixture")
    assert saved["id"] == "fixture" and saved["use_env_proxy"] is False
    verified = request(client, "POST", "/api/settings/connections/fixture/verify")
    assert verified["models"] == [{"id": "kept", "name": "work/kept"}]
    assert len(requests) == 1
    assert proxy_options == [False]
    assert str(requests[0].url) == "https://models.test/v1/models"
    assert requests[0].headers["authorization"] == f"Bearer {_KEY}"
    assert requests[0].headers["x-extra"] == _HEADER
    assert requests[0].extensions["timeout"]["read"] == 10
    assert request(client, "GET", "/api/models")["connections"][0]["models"] == verified["models"]
    assert len(requests) == 1

    status = 401
    now = 301
    assert "API Key" in request(client, "GET", "/api/models")["connections"][0]["error"]
    assert len(requests) == 2
    status = 0
    assert "URL" in request(client, "GET", "/api/models?refresh=1")["connections"][0]["error"]
    assert len(requests) == 3
    request(client, "PUT", "/api/settings/connections/fixture", json={"model_ids": []})
    status, rotate_key = 200, True
    rotated = request(client, "POST", "/api/settings/connections/fixture/verify")
    assert rotated["models"] == [{"id": "***", "name": "work/***"}]
    updated = request(client, "PUT", "/api/settings/connections/fixture", json={"api_key": "", "enabled": False})
    assert updated["api_key"] == entry["api_key"]
    assert request(client, "GET", "/api/models") == {"connections": []}
    assert client.delete("/api/settings/connections/fixture").status_code == 403
    request(client, "DELETE", "/api/settings/connections/fixture", 204)
    request(client, "GET", "/api/settings/connections/fixture", 404)


class Catalog:
    def __init__(self) -> None:
        self.transport = "sse"
        self.url = "https://tools.test/mcp/sse"
        self.tools = [
            ToolSpec("lookup", f"Read metadata {_TOKEN}.", {"type": "object"}),
            ToolSpec("run_sql", "Execute SQL.", {"type": "object"}),
        ]

    async def list_tools(self) -> list[ToolSpec]:
        return self.tools


def test_mcp_and_spec_reverify_and_save_snapshot(
    settings_client: TestClient, paths: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    from nl2sql_bench import mcp_registry

    catalog = Catalog()

    @asynccontextmanager
    async def open_catalog(config: MCPConfig) -> AsyncIterator[Catalog]:
        assert config.token == _TOKEN
        assert config.transport == "auto" and config.use_env_proxy is False
        yield catalog

    monkeypatch.setattr(mcp_registry, "open_mcp", open_catalog)
    client = settings_client
    request(client, "POST", "/api/settings/connections", 201, json={**_CONNECTION, "api_key": _KEY})
    server = request(client, "POST", "/api/settings/mcp", 201, json={
        "id": "meta", "name": "Metadata", "url": "https://tools.test/mcp",
        "auth": "bearer", "token": f' "Bearer   {_TOKEN}" ', "default_tools": ["lookup", "run_sql"],
        "transport": "sse", "use_env_proxy": False,
    })
    assert server["token"] == {"set": True, "env": None}
    saved = request(client, "GET", "/api/settings/mcp/meta")
    assert saved["transport"] == "sse" and saved["use_env_proxy"] is False
    request(client, "PUT", "/api/settings/mcp/meta", 422, json={"transport": "websocket"})
    assert request(client, "PUT", "/api/settings/mcp/meta", json={"transport": "auto"})["transport"] == "auto"
    verified = request(client, "POST", "/api/settings/mcp/meta/verify")
    assert (verified["transport"], verified["url"]) == ("sse", catalog.url)
    assert verified["token_info"] == f"토큰 {len(_TOKEN)}자 · JWT 아님"
    assert {entry["name"]: entry["blocked"] for entry in verified["tools"]} == {"lookup": False, "run_sql": True}
    assert next(entry["reason"] for entry in verified["tools"] if entry["blocked"])
    for url in ("/api/settings/mcp", "/api/settings/mcp/meta", "/api/settings/defaults", "/api/prompts"):
        request(client, "GET", url)
    assert "Read the schema." in request(client, "GET", "/api/prompts?path=prompts/llm_mcp.md")["content"]

    spec = {"model": {"connection_id": "fixture", "model_id": "org/model"},
            "mcp": [{"server_id": "meta", "tools": ["run_sql"]}], "questions": {"ids": ["q/2"], "preset": "전체"}}
    assert "run_sql" in request(client, "POST", "/api/runs", 400, json={"spec": spec})["detail"]
    spec["mcp"][0]["tools"] = ["lookup"]
    catalog.tools.clear()
    assert "lookup" in request(client, "POST", "/api/runs", 400, json={"spec": spec})["detail"]
    catalog.tools.append(ToolSpec("lookup", "Read metadata.", {"type": "object"}))

    started = request(client, "POST", "/api/runs", 202, json={"spec": spec, "run_name": "Fixture run"})
    run_id = started["run_id"]
    await_state(client, run_id, "done")
    state = request(client, "GET", f"/api/runs/{run_id}")
    snap = request(client, "GET", f"/api/runs/{run_id}/spec")
    assert snap == state["run_meta"]["spec"]
    assert snap["model"]["model_id"] == "org/model"
    assert snap["questions"] == {"ids": ["q/2"], "preset": "전체", "rule": None}
    assert len(state["run_meta"]["mcp_catalog_hashes"]["meta"]) == 64
    assert state["run_meta"]["mcp_servers"]["meta"] == {"transport": "sse", "url": catalog.url}
    assert len((paths[1] / run_id / "results.jsonl").read_text().splitlines()) == 1
    for url in ("/api/setup", "/api/runs", f"/api/runs/{run_id}?sheet=1",
                f"/api/runs/{run_id}/items/q%2F2", f"/api/compare?runs={run_id}"):
        request(client, "GET", url)
    request(client, "PUT", "/api/settings/mcp/meta", json={"token": "", "enabled": False})
    request(client, "DELETE", "/api/settings/mcp/meta", 204)
    request(client, "GET", "/api/settings/mcp/meta", 404)


def test_mcp_verify_shows_resolved_token_facts_even_on_failure(
    settings_client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from nl2sql_bench import mcp_registry
    from nl2sql_bench.mcp_client import MCPError

    token = "e30.eyJzdWIiOiJmaXh0dXJlIn0.c2ln"
    monkeypatch.setenv("TEST_WEB_WRAPPED_TOKEN", f" 'bearer  {token[:10]}\n{token[10:]}' ")

    @asynccontextmanager
    async def open_catalog(config: MCPConfig) -> AsyncIterator[Catalog]:
        assert config.token == token
        if config.auth == "bearer":
            raise MCPError(f"HTTP 401 {config.token}")
        yield Catalog()

    monkeypatch.setattr(mcp_registry, "open_mcp", open_catalog)
    server = request(settings_client, "POST", "/api/settings/mcp", 201, json={
        "id": "meta", "name": "Metadata", "url": "https://tools.test/mcp",
        "auth": "bearer", "token": "${TEST_WEB_WRAPPED_TOKEN}",
    })
    assert server["token"] == {"set": True, "env": "TEST_WEB_WRAPPED_TOKEN"}
    result = request(settings_client, "POST", "/api/settings/mcp/meta/verify")
    assert result["error"] == "HTTP 401 ***"
    assert result["token_info"] == f"토큰 {len(token)}자 · JWT · sub=fixture"
    assert token not in json.dumps(result)

    error = request(settings_client, "PUT", "/api/settings/mcp/meta", 422, json={"token": "x y!"})
    assert error["detail"] == "토큰에 공백이나 줄바꿈이 섞여 있습니다"


def test_question_selection_and_question_set_comparison(
    settings_client: TestClient, paths: tuple[Path, Path],
) -> None:
    client = settings_client
    assert [row["count"] for row in request(client, "GET", "/api/questions/presets")] == [2, 2, 2]
    request(client, "POST", "/api/questions/presets", 201, json={"name": "My set", "ids": ["q1"]})
    resolved = request(client, "POST", "/api/questions/resolve", json={"preset": "My set", "difficulty": ["easy"]})
    assert resolved["ids"] == ["q1"]
    pasted = request(client, "POST", "/api/questions/resolve", json={"ids": "q/2, absent\nq1", "db_host": ["fixture.test"]})
    assert pasted["ids"] == ["q1", "q/2"]
    assert pasted["unknown_ids"] == ["absent"]
    assert pasted["sample"][0] == {"id": "q1", "question": "first", "difficulty": "easy", "db_host": "fixture.test"}
    request(client, "DELETE", "/api/questions/presets/전체", 409)
    request(client, "DELETE", "/api/questions/presets/My%20set", 204)

    for run, ids in (("one", ["q1", "q/2"]), ("two", ["q1"])):
        body: dict[str, Any] = {"system": "sample", "run_id": run}
        if run == "two":
            body["ids"] = ids
        request(client, "POST", "/api/runs", 202, json=body)
        await_state(client, run, "done")
        path = paths[1] / run / "results.jsonl"
        rows = [json.loads(line) for line in path.read_text().splitlines()]
        rows[0].update(ex=False, mismatch_reason="values")
        if len(rows) == 2:
            rows[1].update(ex=False, mismatch_reason="pred_error")
        path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    with (paths[0].parent / "golden.jsonl").open("a", encoding="utf-8") as output:
        output.write(json.dumps({"id": "new", "question": "New", "gold_sql": "SELECT 1",
                                 "difficulty": "easy", "db_host": "fixture.test"}) + "\n")
    assert request(client, "POST", "/api/questions/resolve", json={"same_as_run": "one"})["ids"] == ["q1", "q/2"]
    assert request(client, "POST", "/api/questions/resolve", json={
        "from_run": {"run_id": "one", "statuses": ["error"]},
    })["ids"] == ["q/2"]
    assert request(client, "POST", "/api/questions/resolve", json={
        "from_run": {"run_id": "one", "statuses": ["unsubmitted"]},
    })["ids"] == []
    assert request(client, "POST", "/api/questions/resolve", json={
        "all_wrong": {"run_ids": ["one", "two"]},
    })["ids"] == ["q1"]
    assert request(client, "GET", "/api/compare?runs=one,two")["question_set_mismatch"] == {
        "mismatch": True, "common_count": 1, "changed_id_count": 0, "per_run_counts": {"one": 2, "two": 1},
    }


def test_cli_runs_same_spec_with_two_servers_and_lists_yaml_presets(
    settings_client: TestClient, paths: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from collections.abc import Sequence

    from nl2sql_bench import cli, mcp_registry
    from nl2sql_bench.llm.base import LLMResponse, Message, ToolCall
    from nl2sql_bench.llm.openai_compat import OpenAICompatClient

    client = settings_client
    request(client, "POST", "/api/settings/connections", 201, json={**_CONNECTION, "api_key": _KEY})
    for server_id in ("east", "west"):
        request(client, "POST", "/api/settings/mcp", 201, json={
            "id": server_id, "name": server_id, "url": f"https://{server_id}.test/mcp",
            "default_tools": ["lookup"], "auth": "bearer", "token": _TOKEN,
        })

    calls: list[tuple[str, str]] = []
    verified_urls: set[str] = set()

    class Remote:
        def __init__(self, url: str, transport: str) -> None:
            self.url = url
            self.transport = transport

        async def list_tools(self) -> list[ToolSpec]:
            return [ToolSpec("lookup", f"Find assets. {_TOKEN}", {
                "type": "object", "properties": {"token": {"type": "string", "description": _TOKEN}},
            })]

        async def call_tool(self, name: str, args: dict[str, Any]) -> str:
            calls.append((self.url, name))
            return "schema"

    @asynccontextmanager
    async def open_remote(config: MCPConfig) -> AsyncIterator[Remote]:
        assert config.auth == "bearer" and config.token == _TOKEN
        if config.url in verified_urls:
            yield Remote(f"{config.url}/sse", "sse")
        else:
            verified_urls.add(config.url)
            yield Remote(config.url, "streamable_http")

    async def chat(self: OpenAICompatClient, messages: Sequence[Message],
                   tools: Sequence[ToolSpec] | None = None) -> LLMResponse:
        assert self._config.model == "org/model"
        assert [tool.name for tool in tools or ()] == ["east__lookup", "west__lookup", "submit_sql"]
        assert _TOKEN not in repr(tools)
        assert tools and tools[0].json_schema["properties"]["token"]["type"] == "string"
        if messages[-1].role == "user":
            return LLMResponse(Message("assistant", tool_calls=[
                ToolCall("east", "east__lookup", {}), ToolCall("west", "west__lookup", {}),
            ]))
        return LLMResponse(Message("assistant", tool_calls=[ToolCall("submit", "submit_sql", {"sql": "SELECT 1"})]))

    monkeypatch.setattr(mcp_registry, "open_mcp", open_remote)
    monkeypatch.setattr(OpenAICompatClient, "chat", chat)
    monkeypatch.setattr(cli, "ClickHouseExecutor", executor)
    config, runs = paths
    with config.open("a", encoding="utf-8") as output:
        output.write("question_presets:\n  - name: Small set\n    ids: [q1]\n")
    base = ["--config", str(config), "--settings", "settings/settings.json"]
    assert cli.main(["presets", *base]) == 0
    assert "Small set: 1" in capsys.readouterr().out
    assert cli.main(["run", *base, "--model", "fixture/org/model", "--mcp", "east,west",
                     "--preset", "Small set", "--run-id", "cli-fixture"]) == 0
    assert "ClickHouse 계정이 설정되지 않아 기본값(default/빈 비밀번호)" in capsys.readouterr().err
    run = runs / "cli-fixture"
    meta = json.loads((run / "run_meta.json").read_text())
    assert meta["spec"]["questions"] == {"preset": "Small set", "ids": ["q1"], "rule": None}
    assert set(meta["mcp_catalog_hashes"]) == {"east", "west"}
    assert meta["mcp_servers"] == {
        name: {"transport": "sse", "url": f"https://{name}.test/mcp/sse"} for name in ("east", "west")
    }
    assert _KEY not in (run / "run_meta.json").read_text()
    prediction = json.loads((run / "predictions.jsonl").read_text())
    assert prediction["tool_calls_by_name"] == {"east__lookup": 1, "west__lookup": 1, "submit_sql": 1}
    assert calls == [("https://east.test/mcp/sse", "lookup"), ("https://west.test/mcp/sse", "lookup")]
    assert json.loads((run / "results.jsonl").read_text())["ex"] is True


def test_run_submission_survives_restart_before_generation(
    settings_client: TestClient, paths: tuple[Path, Path],
) -> None:
    from nl2sql_bench.web.app import create_app

    request(settings_client, "POST", "/api/settings/connections", 201, json={**_CONNECTION, "api_key": _KEY})

    @asynccontextmanager
    async def wait_on_provider(config: SystemConfig) -> AsyncIterator[NL2SQLSystem]:
        await asyncio.Event().wait()
        yield Solver()

    client_args = {"base_url": "http://localhost"}
    app = create_app(*paths, settings_path="settings/settings.json", system_factory=wait_on_provider)
    with TestClient(app, **client_args) as client:
        request(client, "POST", "/api/runs", 202, json={
            "run_id": "pending-fixture",
            "spec": {"model": {"connection_id": "fixture", "model_id": "fixture"}, "questions": {"ids": ["q1"]}},
        })
        await_state(client, "pending-fixture", "running")
    with TestClient(create_app(*paths, settings_path="settings/settings.json"), **client_args) as client:
        spec = request(client, "GET", "/api/runs/pending-fixture/spec")
        assert spec["questions"]["ids"] == ["q1"]
    assert _KEY not in (paths[1] / "pending-fixture" / "run_meta.json").read_text()
