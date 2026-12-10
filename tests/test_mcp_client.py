import asyncio
import json
from collections.abc import AsyncIterator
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


def test_sdk_session_paginates_and_routes_concurrent_tool_results(monkeypatch: pytest.MonkeyPatch) -> None:
    from nl2sql_bench.mcp_client import MCPError, open_mcp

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
        async with open_mcp(MCPConfig(_URL, token=_TOKEN)) as mcp:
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
            assert isinstance(errors[1], MCPError) and "ConnectError" in str(errors[1])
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
