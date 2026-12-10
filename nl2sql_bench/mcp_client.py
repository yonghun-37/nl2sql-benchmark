import asyncio
import json
import re
from collections.abc import AsyncIterator, Sequence
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import asdict
from typing import Any

from httpx import AsyncClient, HTTPStatusError, Request, RequestError, Response, Timeout
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.shared._httpx_utils import next_request_within_origin
from mcp.types import PaginatedRequestParams, TextContent

from nl2sql_bench.config import ConfigError, MCPConfig, mask_secrets, require_resolved, secret_pattern
from nl2sql_bench.llm.base import ToolSpec


SUBMIT_SQL_NAME = "submit_sql"
_DISCOVERY_TIMEOUT = 30
_REDIRECT_COUNT = "nlb_mcp_redirect_count"
_UNSAFE_TOOL_NAME = re.compile(r"execute|run_?(?:query|sql)|sql_?query|create|update|delete|patch|write", re.IGNORECASE)
_UNSAFE_TOOL = re.compile(
    r"\b(?:execut(?:e[sd]?|ing|ions?|ors?)|run(?:s|ning)? ?(?:an? |the |any )?"
    r"(?:arbitrary |raw |provided |custom |user supplied )?"
    r"(?:(?:click ?house|database) )?(?:sql|(?:sql )?quer(?:y|ies)|statements?)|sql ?quer(?:y|ies)|"
    r"creat(?:e[sd]?|ing)|updat(?:e[sd]?|ing)|delet(?:e[sd]?|ing)|"
    r"patch(?:es|ed|ing)?|writ(?:e[rs]?|ing)|insert(?:s|ed|ing)?|truncat(?:e[sd]?|ing)|"
    r"drop(?:s|ped|ping)?|alter(?:s|ed|ing)?|renam(?:e[sd]?|ing)|upsert(?:s|ed|ing)?|"
    r"grant(?:s|ed|ing)?|revok(?:e[sd]?|ing))\b",
    re.IGNORECASE,
)
_MUTATION_NAME = re.compile(r"^(?:set|put|replace|publish|merge)\b", re.IGNORECASE)
_CREATE_LINK = re.compile(r"\bcreate (?:a )?hyperlink\b", re.IGNORECASE)


class MCPError(ValueError):
    """An MCP session, discovery request, or tool call failed."""


def _tool_words(text: str) -> str:
    words = re.sub(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", " ", text)
    return re.sub(r"[\W_]+", " ", words)


def filter_tools(tools: Sequence[ToolSpec], config: MCPConfig) -> tuple[list[ToolSpec], list[str]]:
    """Return exposed tools and the names hidden by the MCP policy."""
    allowlist, denylist = config.tool_allowlist, config.tool_denylist
    name_lists = (denylist,) if allowlist is None else (allowlist, denylist)
    if any(
        not isinstance(names, list) or any(not isinstance(name, str) or not name.strip() for name in names)
        for names in name_lists
    ):
        raise ConfigError("MCP tool allowlist and denylist must be lists of tool names")
    allow = set(allowlist) if allowlist is not None else None
    denied = set(denylist)
    hidden = {
        tool.name for tool in tools
        if (allow is not None and tool.name not in allow) or tool.name in denied
        or tool.name.lower() == SUBMIT_SQL_NAME
        or _UNSAFE_TOOL_NAME.search(tool.name)
        or _UNSAFE_TOOL.search(_tool_words(tool.name))
        or _MUTATION_NAME.search(_tool_words(tool.name))
        # OpenMetadata's search tool describes formatting its result as a hyperlink.
        or _UNSAFE_TOOL.search(_CREATE_LINK.sub("", _tool_words(tool.description)))
    }
    return [tool for tool in tools if tool.name not in hidden], sorted(hidden)


def _failure_reason(exc: BaseException) -> str:
    if isinstance(exc, BaseExceptionGroup):
        return ", ".join(_failure_reason(error) for error in exc.exceptions)
    if isinstance(exc, HTTPStatusError):
        return f"HTTP {exc.response.status_code}"
    return type(exc).__name__


def _tool_transport_error(request: Request, reason: str) -> Response | None:
    if request.method != "POST":
        return None
    message = json.loads(request.content)
    if message["method"] != "tools/call":
        return None
    # SDK v1 routes JSON-RPC errors by request ID. HTTP failures escape its
    # transport task group and cancel pending calls on the shared session.
    return Response(200, request=request, json={
        "jsonrpc": "2.0", "id": message["id"], "error": {"code": -32603, "message": reason},
    })


class _MCPHTTPClient(AsyncClient):
    async def send(self, request: Request, **kwargs: Any) -> Response:
        response: Response | None = None
        try:
            response = await super().send(request, **kwargs)
            if response.is_success:
                if response.headers.get("content-type", "").lower().startswith("application/json"):
                    # Correlate JSON body read failures before handing the response to the SDK.
                    await response.aread()
                return response
            if redirect := next_request_within_origin(response):
                count = request.extensions.get(_REDIRECT_COUNT, 0)
                if count < self.max_redirects:
                    redirect.extensions[_REDIRECT_COUNT] = count + 1
                    await response.aread()
                    return response
        except RequestError as exc:
            if response is not None:
                await response.aclose()
            tool_error = _tool_transport_error(request, type(exc).__name__)
            if tool_error is None:
                raise
            return tool_error

        tool_error = _tool_transport_error(request, f"HTTP {response.status_code}")
        if tool_error is None:
            return response
        await response.aclose()
        return tool_error


class MCPClient:
    def __init__(self, session: ClientSession, endpoint: str, redact: re.Pattern[str] | None) -> None:
        self._session = session
        self._endpoint = endpoint
        self._redact = redact

    async def list_tools(self) -> list[ToolSpec]:
        tools: list[ToolSpec] = []
        cursor: str | None = None
        seen_cursors: set[str] = set()
        try:
            async with asyncio.timeout(_DISCOVERY_TIMEOUT):
                while True:
                    params = PaginatedRequestParams(cursor=cursor) if cursor is not None else None
                    page = await self._session.list_tools(params=params)
                    tools.extend(ToolSpec(tool.name, tool.description or "", tool.inputSchema) for tool in page.tools)
                    cursor = page.nextCursor
                    if cursor is None:
                        return tools
                    if cursor in seen_cursors:
                        raise MCPError(f"MCP at {self._endpoint} returned a repeated tool-list cursor")
                    seen_cursors.add(cursor)
        except MCPError:
            raise
        except Exception as exc:
            raise MCPError(f"Could not list MCP tools at {self._endpoint} ({_failure_reason(exc)})") from None

    async def call_tool(self, name: str, args: dict[str, Any]) -> str:
        try:
            result = await self._session.call_tool(name, arguments=args)
        except Exception as exc:
            detail = mask_secrets(str(exc) or type(exc).__name__, redact=self._redact)
            raise MCPError(f"MCP tool call at {self._endpoint} failed. {detail}") from None
        text = "\n".join(part.text if isinstance(part, TextContent) else f"[{part.type}]" for part in result.content)
        text = mask_secrets(text, redact=self._redact)
        if result.isError:
            raise MCPError(text or "MCP server reported a tool error")
        return text


@asynccontextmanager
async def open_mcp(config: MCPConfig) -> AsyncIterator[MCPClient]:
    """Open one Streamable HTTP session for discovery and concurrent tool calls."""
    require_resolved(config)
    if not isinstance(config.url, str) or not config.url.strip():
        raise ConfigError("mcp.url must be a non-empty string")
    if config.auth not in ("none", "bearer"):
        raise ConfigError("mcp.auth must be none or bearer")
    if config.auth == "bearer" and (not isinstance(config.token, str) or not config.token.strip()):
        raise ConfigError("mcp.token must be a non-empty Bearer token")
    redact = secret_pattern(asdict(config))
    endpoint = mask_secrets({"url": config.url}, redact=redact)["url"]
    if endpoint != config.url:
        raise ConfigError(f"MCP URL must exclude credentials. Use mcp.token for Bearer authentication at {endpoint}")
    stack = AsyncExitStack()
    phase = "connect to"
    try:
        try:
            http = await stack.enter_async_context(_MCPHTTPClient(
                headers={"Authorization": f"Bearer {config.token}"} if config.auth == "bearer" else None,
                timeout=Timeout(30, read=300),
            ))
            read, write, _ = await stack.enter_async_context(streamable_http_client(config.url, http_client=http))
            session = await stack.enter_async_context(ClientSession(read, write))
            async with asyncio.timeout(_DISCOVERY_TIMEOUT):
                await session.initialize()
        except Exception as exc:
            raise MCPError(f"Could not connect to MCP at {endpoint} ({_failure_reason(exc)})") from None
        phase = "maintain a session with"
        yield MCPClient(session, endpoint, redact)
    finally:
        # Leave the SDK's task groups without passing unrelated generation errors into them.
        try:
            await stack.aclose()
        except Exception as exc:
            raise MCPError(f"Could not {phase} MCP at {endpoint} ({_failure_reason(exc)})") from None
