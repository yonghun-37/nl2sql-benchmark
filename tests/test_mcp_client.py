import asyncio
import json
import ssl
from base64 import urlsafe_b64encode
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from nl2sql_bench.config import MCPConfig
from nl2sql_bench.llm.base import ToolSpec


_URL = "https://metadata.example/mcp"
_TOKEN = "synthetic-mcp-token"


class BrokenJSONBody(httpx.AsyncByteStream):
    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield b'{"jsonrpc":'
        raise httpx.ReadError("Connection dropped while reading JSON")


def test_filter_applies_allow_deny_and_builtin_rules() -> None:
    from nl2sql_bench.mcp_client import filter_tools

    descriptions = {
        "search_metadata": "Find assets and use their Href to create a hyperlink.",
        "get_details": "List columns and descriptions.",
        "get_lineage": "Show dependencies.",
        "run_sql": "",
        "RUNQUERY": "",
        "ExecuteQuery": "",
        "EXECUTEQUERY": "",
        "executequery": "",
        "query_executor": "",
        "sql_query": "",
        "create_tag": "",
        "updateAsset": "",
        "delete_asset": "",
        "patch_asset": "",
        "write_data": "",
        "rename_table": "",
        "drop_table": "",
        "alter_table": "",
        "set_table_owner": "",
        "catalog_action": "Drops a table.",
        "lookup": "This tool runs ClickHouse queries.",
        "lookup_other": "Run a statement against ClickHouse.",
        "lookup_sql": "Run the provided SQL.",
        "read_records": "Executes arbitrary SQL.",
        "asset_action": "Delete the entity.",
        "submit_sql": "Server tool with a reserved name.",
    }
    tools = [ToolSpec(name, description, {"type": "object"}) for name, description in descriptions.items()]
    visible, hidden = filter_tools(tools, MCPConfig(
        _URL, tool_allowlist=[name for name in descriptions if name != "get_lineage"],
        tool_denylist=["get_details"],
    ))
    assert [tool.name for tool in visible] == ["search_metadata"]
    assert set(hidden) == set(descriptions) - {"search_metadata"}
    assert filter_tools(tools, MCPConfig(_URL, tool_allowlist=[]))[0] == []


def _mock_http(
    monkeypatch: pytest.MonkeyPatch, handler: httpx.MockTransport,
) -> None:
    from nl2sql_bench.mcp_client import _MCPHTTPClient

    def make_client(**options: Any) -> _MCPHTTPClient:
        return _MCPHTTPClient(transport=handler, **options)

    monkeypatch.setattr("nl2sql_bench.mcp_client._MCPHTTPClient", make_client)


def test_sdk_session_paginates_and_routes_concurrent_tool_results(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from nl2sql_bench.mcp_client import MCPError, open_mcp
    from nl2sql_bench.settings import SettingsStore

    config_file = tmp_path / "config.yaml"
    config_file.write_text("dataset: {path: unused}\n", encoding="utf-8")
    store = SettingsStore(tmp_path / "settings.json", config_file)
    store.edit("mcp_servers", {"name": "Fixture", "url": _URL, "auth": "bearer", "token": f"bearer  {_TOKEN}"})
    saved_token = store.read()["mcp_servers"][0]["token"]

    methods: list[str] = []

    async def exercise() -> None:
        second_call = asyncio.Event()

        async def handle(request: httpx.Request) -> httpx.Response:
            assert request.headers["authorization"] == f"Bearer {_TOKEN}"
            if request.method == "DELETE":
                assert request.headers["mcp-session-id"] == "benchmark"
                methods.append("DELETE")
                return httpx.Response(204)
            if request.method == "GET":
                return httpx.Response(405)

            payload = json.loads(request.content)
            method = payload["method"]
            methods.append(method)
            params = payload.get("params", {})
            headers = {}
            if method == "initialize":
                result = {
                    "protocolVersion": params["protocolVersion"], "capabilities": {"tools": {}},
                    "serverInfo": {"name": "mock-catalog", "version": "1"},
                }
                headers = {"mcp-session-id": "benchmark"}
            else:
                assert request.headers["mcp-session-id"] == "benchmark"
                if method == "notifications/initialized":
                    return httpx.Response(202)
                if method == "tools/list":
                    name = "get_details" if params.get("cursor") == "second" else "search_metadata"
                    result = {"tools": [{
                        "name": name, "description": "Read metadata",
                        "inputSchema": {"type": "object"},
                    }]}
                    if name == "search_metadata":
                        result["nextCursor"] = "second"
                else:
                    assert method == "tools/call"
                    query = params["arguments"]["query"]
                    if query == "first":
                        await second_call.wait()
                    elif query == "second":
                        second_call.set()
                    elif query == "http-error":
                        return httpx.Response(500)
                    elif query == "network-error":
                        raise httpx.ConnectError("Unavailable", request=request)
                    elif query == "read-error":
                        return httpx.Response(
                            200, headers={"Content-Type": "application/json"}, stream=BrokenJSONBody(),
                        )
                    elif query == "login-redirect":
                        return httpx.Response(302, headers={"Location": "/login"})
                    elif query == "same-origin" and request.url.path == "/mcp":
                        return httpx.Response(307, headers={"Location": "/mcp/"})
                    result = {"content": [
                        {"type": "text", "text": query},
                        {"type": "image", "mimeType": "image/png", "data": "aGVsbG8="},
                        {"type": "text", "text": "columns"},
                    ]}
                    if query == "error":
                        result = {"isError": True, "content": [
                            {"type": "text", "text": f"Missing entity {_TOKEN}"}
                        ]}
            return httpx.Response(200, headers=headers, json={
                "jsonrpc": "2.0", "id": payload["id"], "result": result,
            })

        _mock_http(monkeypatch, httpx.MockTransport(handle))
        async with open_mcp(MCPConfig(_URL, token=saved_token)) as mcp:
            assert await mcp.list_tools() == [
                ToolSpec("search_metadata", "Read metadata", {"type": "object"}),
                ToolSpec("get_details", "Read metadata", {"type": "object"}),
            ]
            async with asyncio.timeout(2):
                results = await asyncio.gather(
                    mcp.call_tool("search_metadata", {"query": "first"}),
                    mcp.call_tool("get_details", {"query": "second"}),
                )
            assert results == ["first\n[image]\ncolumns", "second\n[image]\ncolumns"]
            with pytest.raises(MCPError, match=r"Missing entity \*\*\*"):
                await mcp.call_tool("get_details", {"query": "error"})
            async with asyncio.timeout(2):
                errors = await asyncio.gather(
                    mcp.call_tool("search_metadata", {"query": "http-error"}),
                    mcp.call_tool("search_metadata", {"query": "network-error"}),
                    mcp.call_tool("search_metadata", {"query": "read-error"}),
                    mcp.call_tool("search_metadata", {"query": "login-redirect"}),
                    mcp.call_tool("get_details", {"query": "same-origin"}),
                    mcp.call_tool("get_details", {"query": "sibling"}),
                    return_exceptions=True,
                )
            assert isinstance(errors[0], MCPError) and "HTTP 500" in str(errors[0])
            assert isinstance(errors[1], MCPError) and "서버에 연결할 수 없습니다" in str(errors[1])
            assert isinstance(errors[2], MCPError) and "ReadError" in str(errors[2])
            assert isinstance(errors[3], MCPError) and "HTTP 302" in str(errors[3])
            assert errors[4:] == ["same-origin\n[image]\ncolumns", "sibling\n[image]\ncolumns"]

    asyncio.run(exercise())
    assert methods == [
        "initialize", "notifications/initialized", "tools/list", "tools/list",
        "tools/call", "tools/call", "tools/call",
        "tools/call", "tools/call", "tools/call", "tools/call", "tools/call", "tools/call", "tools/call", "DELETE",
    ]


def test_connection_failure_includes_http_status_and_redacted_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    from nl2sql_bench.mcp_client import MCPError, open_mcp

    _mock_http(monkeypatch, httpx.MockTransport(lambda request: httpx.Response(401)))

    async def exercise() -> None:
        with pytest.raises(MCPError) as error:
            async with open_mcp(MCPConfig(_URL, token=_TOKEN)):
                pytest.fail("The failed session was yielded")
        assert _URL in str(error.value)
        assert "401" in str(error.value)
        assert _TOKEN not in str(error.value)

    asyncio.run(exercise())


def test_mcp_rejects_url_credentials_before_contacting_sdk(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    from nl2sql_bench.config import ConfigError
    from nl2sql_bench.mcp_client import open_mcp

    def handle(request: httpx.Request) -> httpx.Response:
        pytest.fail("Credential-bearing URLs must not reach HTTP")

    _mock_http(monkeypatch, httpx.MockTransport(handle))
    with caplog.at_level("DEBUG"):
        async def exercise() -> None:
            with pytest.raises(ConfigError, match="mcp.token") as error:
                async with open_mcp(MCPConfig(f"{_URL}?token={_TOKEN}", token=_TOKEN)):
                    pytest.fail("The credential-bearing session was yielded")
            assert _URL in str(error.value)
            assert _TOKEN not in str(error.value)

        asyncio.run(exercise())
    assert _TOKEN not in caplog.text


class LegacyEventStream(httpx.AsyncByteStream):
    def __init__(self, endpoint: str = "/messages") -> None:
        self.events: asyncio.Queue[bytes] = asyncio.Queue()
        self.endpoint = endpoint

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield f"event: endpoint\ndata: {self.endpoint}\n\n".encode()
        while True:
            yield await self.events.get()


@pytest.mark.parametrize("sse_path", ["/mcp", "/mcp/sse"])
def test_auto_negotiates_legacy_sse(monkeypatch: pytest.MonkeyPatch, sse_path: str) -> None:
    from nl2sql_bench.mcp_client import _MCPHTTPClient, open_mcp

    clients: list[bool] = []
    attempts: list[tuple[str, str, str]] = []
    stream = LegacyEventStream()

    async def handle(request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == f"Bearer {_TOKEN}"
        if request.url.path == sse_path and request.method == "GET":
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=stream)
        if request.url.path == "/messages":
            payload = json.loads(request.content)
            if payload["method"] == "initialize":
                result = {"protocolVersion": payload["params"]["protocolVersion"], "capabilities": {},
                          "serverInfo": {"name": "legacy", "version": "1"}}
                message = json.dumps({"jsonrpc": "2.0", "id": payload["id"], "result": result})
                await stream.events.put(f"event: message\ndata: {message}\n\n".encode())
            return httpx.Response(202)
        return httpx.Response(404)

    def make_client(**options: Any) -> _MCPHTTPClient:
        clients.append(options["trust_env"])
        return _MCPHTTPClient(transport=httpx.MockTransport(handle), **options)

    async def exercise() -> None:
        def record(label: str, url: str, result: str) -> None:
            attempts.append((label, url, result))

        async with open_mcp(MCPConfig(_URL, token=_TOKEN, use_env_proxy=False), on_attempt=record) as client:
            assert client.transport == "sse"
            assert client.url == f"https://metadata.example{sse_path}"

    monkeypatch.setattr("nl2sql_bench.mcp_client._MCPHTTPClient", make_client)
    asyncio.run(exercise())
    expected = [("Streamable HTTP", _URL, "HTTP 404"), ("SSE", _URL, "연결됨")]
    if sse_path.endswith("/sse"):
        expected[-1] = ("SSE", _URL, "HTTP 404")
        expected.append(("SSE(/sse)", f"{_URL}/sse", "연결됨"))
    assert attempts == expected
    assert clients == [False] * len(expected)


def _http_error(status: int, content_type: str = "application/json") -> httpx.HTTPStatusError:
    response = httpx.Response(status, headers={"content-type": content_type}, request=httpx.Request("POST", _URL))
    return httpx.HTTPStatusError("synthetic error", request=response.request, response=response)


@pytest.mark.parametrize(("error", "message"), [
    (httpx.ConnectError("connection refused"), "IP·포트와 방화벽"),
    (httpx.ReadTimeout("read timeout"), "응답 시간 초과"),
    (ssl.SSLCertVerificationError("certificate verify failed"), "TLS 인증서 오류"),
    (_http_error(401), "인증 실패 (HTTP 401)"),
    (_http_error(403), "인증 실패 (HTTP 403)"),
    (_http_error(404), "MCP 서버 앱이 설치"),
    (_http_error(405), "전송 방식을 SSE로"),
    (_http_error(406), "전송 방식을 SSE로"),
    (_http_error(200, "text/html"), "웹 페이지가 응답"),
])
def test_diagnose_unwraps_sdk_errors(error: Exception, message: str) -> None:
    from nl2sql_bench.mcp_client import diagnose

    wrapped = RuntimeError("wrapper")
    wrapped.__cause__ = error
    assert message in diagnose(ExceptionGroup("SDK", [wrapped]), _URL, use_env_proxy=False)


def test_diagnose_matches_proxy_routes_and_masks_unknown_details(monkeypatch: pytest.MonkeyPatch) -> None:
    from nl2sql_bench.mcp_client import diagnose

    for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "all_proxy",
                "no_proxy", "REQUEST_METHOD"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.example:8080")
    url = "http://metadata.example:8585/mcp"
    error = httpx.ConnectError("connect")
    assert "NO_PROXY" in diagnose(error, url)
    assert "NO_PROXY" not in diagnose(error, url, use_env_proxy=False)
    monkeypatch.setenv("NO_PROXY", ".example")
    assert "NO_PROXY" not in diagnose(error, url)

    detail = diagnose(RuntimeError(f"{_TOKEN} " + "x" * 300), url, token=_TOKEN)
    assert detail.startswith("RuntimeError: *** ")
    assert _TOKEN not in detail
    assert len(detail.removeprefix("RuntimeError: ")) <= 200


@pytest.mark.parametrize("failure", [401, 403, httpx.ConnectError("refused"), httpx.ConnectTimeout("timed out")])
def test_auto_does_not_retry_auth_or_network_failures(monkeypatch: pytest.MonkeyPatch, failure: int | Exception) -> None:
    from nl2sql_bench.mcp_client import MCPError, open_mcp

    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if isinstance(failure, Exception):
            raise failure
        return httpx.Response(failure)

    async def exercise() -> None:
        with pytest.raises(MCPError):
            async with open_mcp(MCPConfig(_URL, token=_TOKEN)):
                pytest.fail("The failed session was yielded")

    _mock_http(monkeypatch, httpx.MockTransport(handle))
    asyncio.run(exercise())
    assert [(req.method, req.url.path) for req in requests] == [("POST", "/mcp")]


def test_auto_stops_when_legacy_sse_message_endpoint_rejects_auth(monkeypatch: pytest.MonkeyPatch) -> None:
    from nl2sql_bench.mcp_client import MCPError, open_mcp

    requests: list[tuple[str, str]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append((request.method, request.url.path))
        if request.url.path == "/messages":
            return httpx.Response(401)
        if request.method == "GET":
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=LegacyEventStream())
        return httpx.Response(405)

    async def exercise() -> None:
        async with asyncio.timeout(2):
            with pytest.raises(MCPError, match="인증 실패 \\(HTTP 401\\)"):
                async with open_mcp(MCPConfig(_URL, token=_TOKEN)):
                    pytest.fail("The failed session was yielded")

    _mock_http(monkeypatch, httpx.MockTransport(handle))
    asyncio.run(exercise())
    assert requests == [("POST", "/mcp"), ("GET", "/mcp"), ("POST", "/messages")]


def test_auto_keeps_html_diagnosis_when_alternate_path_is_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    from nl2sql_bench.mcp_client import MCPError, open_mcp

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/mcp/sse":
            return httpx.Response(404)
        return httpx.Response(200, headers={"content-type": "text/html"}, text=f"<html>{_TOKEN}</html>")

    async def exercise() -> None:
        with pytest.raises(MCPError, match="웹 페이지가 응답") as failure:
            async with open_mcp(MCPConfig(_URL, token=_TOKEN)):
                pytest.fail("HTML response accepted")
        assert "Streamable HTTP: HTML 응답 · SSE: HTML 응답 · SSE(/sse): HTTP 404" in str(failure.value)
        assert _TOKEN not in str(failure.value)

    _mock_http(monkeypatch, httpx.MockTransport(handle))
    asyncio.run(exercise())


def test_auto_switches_to_sse_when_initialize_post_returns_legacy_event(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from nl2sql_bench.mcp_client import open_mcp

    stream = LegacyEventStream()

    async def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/messages":
            payload = json.loads(request.content)
            if payload["method"] == "initialize":
                result = {"protocolVersion": payload["params"]["protocolVersion"], "capabilities": {},
                          "serverInfo": {"name": "legacy", "version": "1"}}
                message = json.dumps({"jsonrpc": "2.0", "id": payload["id"], "result": result})
                await stream.events.put(f"event: message\ndata: {message}\n\n".encode())
            return httpx.Response(202)
        return httpx.Response(200, headers={"content-type": "text/event-stream"},
                              stream=stream if request.method == "GET" else LegacyEventStream())

    async def exercise() -> None:
        async with asyncio.timeout(2):
            async with open_mcp(MCPConfig(_URL, token=_TOKEN)) as client:
                assert client.transport == "sse"

    _mock_http(monkeypatch, httpx.MockTransport(handle))
    asyncio.run(exercise())


def test_streamable_http_accepts_initialize_over_sse_after_redirect(monkeypatch: pytest.MonkeyPatch) -> None:
    from nl2sql_bench.mcp_client import open_mcp

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/mcp":
            return httpx.Response(307, headers={"location": "/mcp/"})
        payload = json.loads(request.content)
        if payload["method"] == "notifications/initialized":
            return httpx.Response(202)
        result = {"protocolVersion": payload["params"]["protocolVersion"], "capabilities": {},
                  "serverInfo": {"name": "streamable", "version": "1"}}
        message = json.dumps({"jsonrpc": "2.0", "id": payload["id"], "result": result})
        return httpx.Response(200, headers={"content-type": "text/event-stream"},
                              text=f": keep-alive\n\nevent: message\ndata: {message}\n\n")

    async def exercise() -> None:
        async with open_mcp(MCPConfig(_URL, token=_TOKEN)) as client:
            assert client.transport == "streamable_http"
            assert client.url == f"{_URL}/"

    _mock_http(monkeypatch, httpx.MockTransport(handle))
    asyncio.run(exercise())


def test_sse_discovery_reports_http_failure_and_keeps_session_open(monkeypatch: pytest.MonkeyPatch) -> None:
    from nl2sql_bench.mcp_client import MCPError, open_mcp

    stream = LegacyEventStream()
    discovery_requests = 0

    async def handle(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=stream)
        payload = json.loads(request.content)
        if payload["method"] == "initialize":
            result = {"protocolVersion": payload["params"]["protocolVersion"], "capabilities": {"tools": {}},
                      "serverInfo": {"name": "legacy", "version": "1"}}
        elif payload["method"] == "tools/list":
            nonlocal discovery_requests
            discovery_requests += 1
            if discovery_requests == 1:
                return httpx.Response(401)
            result = {"tools": []}
        else:
            return httpx.Response(202)
        message = json.dumps({"jsonrpc": "2.0", "id": payload["id"], "result": result})
        await stream.events.put(f"event: message\ndata: {message}\n\n".encode())
        return httpx.Response(202)

    async def exercise() -> None:
        async with asyncio.timeout(2):
            async with open_mcp(MCPConfig(_URL, token=_TOKEN, transport="sse")) as client:
                with pytest.raises(MCPError, match="인증 실패"):
                    await client.list_tools()
                assert await client.list_tools() == []

    _mock_http(monkeypatch, httpx.MockTransport(handle))
    asyncio.run(exercise())


@pytest.mark.parametrize("transport", ["streamable_http", "sse"])
def test_mcp_hides_reflected_credentials_in_sdk_failures(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, transport: str,
) -> None:
    from nl2sql_bench.mcp_client import MCPError, open_mcp

    def handle(request: httpx.Request) -> httpx.Response:
        if transport == "sse":
            assert request.method == "GET"
            return httpx.Response(200, headers={"content-type": "text/event-stream"},
                                  stream=LegacyEventStream(f"/messages?token={_TOKEN}"))
        return httpx.Response(200, headers={"content-type": "application/json"}, text=f'{{"{_TOKEN}":')

    async def exercise() -> None:
        async with asyncio.timeout(2):
            with pytest.raises(MCPError) as failure:
                async with open_mcp(MCPConfig(_URL, token=_TOKEN, transport=transport)):
                    pytest.fail("The failed session was yielded")
        assert _TOKEN not in str(failure.value)

    _mock_http(monkeypatch, httpx.MockTransport(handle))
    with caplog.at_level("DEBUG"):
        asyncio.run(exercise())
    assert _TOKEN not in caplog.text


def test_cli_probes_without_config_and_prints_each_attempt(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from nl2sql_bench.cli import main

    def handle(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == f"Bearer {_TOKEN}"
        return httpx.Response(404, text=f"untrusted body {_TOKEN}")

    _mock_http(monkeypatch, httpx.MockTransport(handle))
    monkeypatch.setenv("NLB_TEST_MCP_TOKEN", ' "bEaReR   synthetic-\nmcp-token" ')
    assert main(["mcp-tools", "--url", _URL, "--token-env", "NLB_TEST_MCP_TOKEN", "--no-proxy"]) == 1
    output = capsys.readouterr()
    assert output.out.splitlines() == [
        f"토큰 {len(_TOKEN)}자 · JWT 아님",
        f"Streamable HTTP · {_URL} · HTTP 404", f"SSE · {_URL} · HTTP 404", f"SSE(/sse) · {_URL}/sse · HTTP 404",
    ]
    assert "MCP 서버 앱이 설치" in output.err
    assert "untrusted body" not in output.err
    assert _TOKEN not in output.out + output.err


def test_cli_diagnoses_actual_header_and_redacts_reflected_credentials(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path,
) -> None:
    from nl2sql_bench.cli import main

    api_key = "synthetic-catalog-api-key"
    payload = urlsafe_b64encode(json.dumps({"sub": api_key}).encode()).decode().rstrip("=")
    token = f"e30.{payload}.c2ln"
    config_file = tmp_path / "config.yaml"
    config_file.write_text(
        "dataset: {path: unused}\nsystems:\n"
        "  - name: hygiene\n    type: llm_mcp\n"
        f"    llm: {{provider: openai_compat, model: sample, api_key: {api_key}}}\n"
        f"    mcp: {{url: '{_URL}'}}\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("NLB_TEST_MCP_TOKEN", f'Bearer "{token}"')

    def handle(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == f"Bearer {token}"
        if request.method == "GET":
            return httpx.Response(405)
        payload = json.loads(request.content)
        if payload["method"] == "initialize":
            result = {
                "protocolVersion": payload["params"]["protocolVersion"], "capabilities": {"tools": {}},
                "serverInfo": {"name": "fixture", "version": "1"},
            }
        elif payload["method"] == "tools/list":
            result = {"tools": [{"name": token, "inputSchema": {"type": "object"}}]}
        else:
            return httpx.Response(202)
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": payload["id"], "result": result})

    _mock_http(monkeypatch, httpx.MockTransport(handle))
    assert main(["mcp-tools", "--config", str(config_file), "--system", "hygiene",
                 "--token-env", "NLB_TEST_MCP_TOKEN", "--transport", "streamable_http"]) == 0
    output = capsys.readouterr()
    assert f"토큰 {len(token)}자 · JWT · sub=***" in output.out
    assert output.out.splitlines()[-1] == "***"
    assert token not in output.out + output.err and api_key not in output.out + output.err
