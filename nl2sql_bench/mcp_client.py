import asyncio
import json
import re
import ssl
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Sequence
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import asdict, dataclass, replace
from typing import Any
from urllib.parse import unquote, urlsplit, urlunsplit

from httpx import (
    URL, AsyncByteStream, AsyncClient, ConnectError, HTTPStatusError, InvalidURL, NetworkError, ProxyError,
    RemoteProtocolError, Request, RequestError, Response, Timeout, TimeoutException,
)
from httpx._utils import URLPattern, get_environment_proxies
from mcp import ClientSession
from mcp.client.sse import sse_client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared._httpx_utils import next_request_within_origin
from mcp.shared.message import SessionMessage
from mcp.types import JSONRPCMessage, PaginatedRequestParams, TextContent

from nl2sql_bench.config import ConfigError, MCPConfig, mask_secrets, require_resolved, secret_pattern
from nl2sql_bench.llm.base import ToolSpec
from nl2sql_bench.settings import normalize_secret


SUBMIT_SQL_NAME = "submit_sql"
_DISCOVERY_TIMEOUT = 30
_REDIRECT_COUNT = "nlb_mcp_redirect_count"
_FALLBACK_STATUS = {400, 404, 405, 406}
_DISCOVERY_METHODS = {"initialize", "tools/list", "tools/call"}
_CREDENTIAL = re.compile(r"(?i)(\bBearer\s+)\S+|\beyJ[\w-]+\.[\w-]+\.[\w-]+")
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


class _ResponseTypeError(ValueError):
    def __init__(self, media_type: str) -> None:
        self.media_type = media_type


class _CredentialInURL(ValueError):
    """A server advertised a URL containing the configured token."""


@dataclass(frozen=True)
class _Failure:
    kind: str
    error: BaseException
    status: int | None = None

    @property
    def stop(self) -> bool:
        return self.kind in {"tls", "connect", "network", "timeout", "credential"} or self.status in {401, 403}

    @property
    def label(self) -> str:
        if self.status is not None:
            return f"HTTP {self.status}"
        return {"html": "HTML 응답", "content_type": "응답 형식 불일치", "timeout": "시간 초과",
                "tls": "TLS 오류", "connect": "연결 오류", "network": "네트워크 오류"}.get(
                    self.kind, type(self.error).__name__,
                )


def _exception_chain(exc: BaseException, seen: set[int]) -> Iterator[BaseException]:
    if id(exc) in seen:
        return
    seen.add(id(exc))
    if isinstance(exc, BaseExceptionGroup):
        for child in exc.exceptions:
            yield from _exception_chain(child, seen)
    cause = exc.__cause__ or (None if exc.__suppress_context__ else exc.__context__)
    if cause is not None:
        yield from _exception_chain(cause, seen)
    yield exc


def _classify(exc: BaseException) -> _Failure:
    errors = list(_exception_chain(exc, set()))
    for error in errors:
        if isinstance(error, ssl.SSLError) or (
            isinstance(error, (ConnectError, ProxyError)) and re.search(
                r"\bSSL\b|\bTLS\b|certificate[_ ]verify[_ ]failed", str(error), re.I,
            )
        ):
            return _Failure("tls", error)
    for error in errors:
        if isinstance(error, HTTPStatusError) and error.response.status_code in {401, 403}:
            return _Failure("http", error, error.response.status_code)
        if isinstance(error, (ConnectError, ConnectionRefusedError, ProxyError)):
            return _Failure("connect", error)
        if isinstance(error, (NetworkError, ConnectionError, RemoteProtocolError)):
            return _Failure("network", error)
        if isinstance(error, (TimeoutError, TimeoutException)):
            return _Failure("timeout", error)
        if isinstance(error, _CredentialInURL):
            return _Failure("credential", error)
    for error in errors:
        if isinstance(error, HTTPStatusError):
            status = error.response.status_code if not error.response.is_success else None
            if status not in _FALLBACK_STATUS and error.response.headers.get("content-type", "").lower().startswith("text/html"):
                return _Failure("html", error, status)
            if status is not None:
                return _Failure("http", error, status)
        if isinstance(error, _ResponseTypeError):
            return _Failure("html" if error.media_type == "text/html" else "content_type", error)
    return _Failure("other", errors[0])


def _uses_proxy(url: str) -> bool:
    # Match the same proxy and NO_PROXY mounts as the HTTPX client.
    try:
        mounts = sorted((URLPattern(pattern), proxy) for pattern, proxy in get_environment_proxies().items())
        return next((proxy is not None for pattern, proxy in mounts if pattern.matches(URL(url))), False)
    except (InvalidURL, ValueError):
        return False


def diagnose(exc: BaseException, url: str, *, use_env_proxy: bool = True, token: str | None = None) -> str:
    """Describe an SDK failure without exposing response bodies or credentials."""
    failure = _classify(exc)
    status = failure.status

    def safe(text: str) -> str:
        if token:
            text = text.replace(token, "***")
        return _CREDENTIAL.sub(lambda match: (match[1] or "") + "***", text)

    if failure.kind == "tls":
        return "TLS 인증서 오류. HTTPS 주소와 사내 인증서를 확인하세요."
    if status in {401, 403}:
        return (f"인증 실패 (HTTP {status}). 토큰이 만료됐거나 권한이 없습니다. "
                "OpenMetadata 프로필 → Access Token에서 새로 발급하세요.")
    if failure.kind == "connect":
        address = URL(url)
        port = address.port or (443 if address.scheme == "https" else 80)
        host = f"[{address.host}]" if ":" in address.host else address.host
        reason = f"서버에 연결할 수 없습니다 ({safe(host)}:{port})."
        if use_env_proxy and _uses_proxy(url):
            return (f"{reason} 프록시(HTTP_PROXY/HTTPS_PROXY)를 거치고 있습니다. "
                    "‘시스템 프록시 사용’을 끄거나 NO_PROXY에 추가해 보세요.")
        return f"{reason} IP·포트와 방화벽을 확인하세요. OpenMetadata 기본 포트는 8585입니다."
    if failure.kind == "timeout":
        return "응답 시간 초과. 서버 상태와 네트워크를 확인하세요."
    if status == 404:
        return ("경로를 찾을 수 없습니다 (HTTP 404). 주소가 http://host:8585/mcp 형태인지, "
                "OpenMetadata에 MCP 서버 앱이 설치되어 있는지 확인하세요.")
    if status in {405, 406}:
        return f"이 주소는 MCP 전송 방식이 맞지 않습니다 (HTTP {status}). 전송 방식을 SSE로 바꿔 보세요."
    if failure.kind == "html":
        code = f" (HTTP {status})" if status is not None else ""
        return f"MCP가 아닌 웹 페이지가 응답했습니다{code}. 경로에 /mcp가 빠졌을 수 있습니다."
    if failure.kind == "content_type":
        return "응답 형식이 MCP 전송 방식과 맞지 않습니다. URL과 전송 방식을 확인하세요."
    if failure.kind == "credential":
        return "서버가 인증 정보가 포함된 MCP 경로를 반환했습니다. 서버의 연결 설정을 확인하세요."
    if status is not None:
        return f"MCP 요청에 실패했습니다 (HTTP {status}). 서버 상태와 URL을 확인하세요."
    detail = safe(str(failure.error)).strip()[:200]
    name = type(failure.error).__name__
    return f"{name}: {detail}" if detail else name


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


def _rpc_error(message: dict[str, Any], reason: str) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0", "id": message["id"], "error": {"code": -32603, "message": reason},
    }


class _ReplayEventStream(AsyncByteStream):
    def __init__(self, response: Response, lines: AsyncIterator[str], prefix: list[str], token: str | None) -> None:
        self.response = response
        self.lines = lines
        self.prefix = prefix
        self.token = token

    def _encode(self, line: str) -> bytes:
        if self.token and line.startswith("data:"):
            line = "data:" + line[5:].replace(self.token, "***")
        return (line + "\n").encode()

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for line in self.prefix:
            yield self._encode(line)
        async for line in self.lines:
            yield self._encode(line)

    async def aclose(self) -> None:
        await self.response.aclose()


async def _inspect_event_stream(response: Response, *, legacy: bool, token: str | None) -> Response:
    # Look at the first event before the SDK consumes it. Legacy endpoint events
    # never carry a Streamable HTTP initialize result.
    lines = response.aiter_lines()
    prefix: list[str] = []
    event = ""
    has_data = False
    async for line in lines:
        if line.startswith("event:"):
            event = line[6:].strip()
            if event == "endpoint" and not legacy:
                raise _ResponseTypeError("legacy_sse")
        elif line.startswith("data:"):
            has_data = True
            if event == "endpoint" and token and token in unquote(line):
                raise _CredentialInURL("서버가 인증 정보가 포함된 MCP 경로를 반환했습니다.")
        prefix.append(line)
        if line == "":
            if has_data:
                break
            prefix.clear()  # Skip preamble keep-alives.
            event = ""
    if not has_data:
        raise _ResponseTypeError("text/event-stream")
    headers = {name: value for name, value in response.headers.items()
               if name not in {"content-encoding", "content-length"}}
    headers["content-type"] = "text/event-stream; charset=utf-8"
    return Response(response.status_code, request=response.request, headers=headers,
                    stream=_ReplayEventStream(response, lines, prefix, token))


class _MCPHTTPClient(AsyncClient):
    def __init__(
        self, *, mcp_transport: str, token: str | None,
        on_sse_post_error: Callable[[dict[str, Any], Exception, str], Awaitable[None]] | None = None,
        **options: Any,
    ) -> None:
        super().__init__(**options)
        self._mcp_transport = mcp_transport
        self._token = token
        self._on_sse_post_error = on_sse_post_error
        self.connected_url: str | None = None

    async def send(self, request: Request, **kwargs: Any) -> Response:
        message = json.loads(await request.aread()) if request.method == "POST" else {}
        method = message.get("method")
        is_sse = self._mcp_transport == "sse"
        opening_request = request.method == "GET" if is_sse else method == "initialize"
        response: Response | None = None
        try:
            if self._token and self._token in unquote(str(request.url)):
                raise _CredentialInURL("서버가 인증 정보가 포함된 MCP 경로를 반환했습니다.")
            response = await super().send(request, **kwargs)
            if response.is_success:
                media_type = response.headers.get("content-type", "").partition(";")[0].strip().lower()
                if opening_request:
                    expected = {"text/event-stream"} if is_sse else {"text/event-stream", "application/json"}
                    if media_type not in expected or response.status_code == 202:
                        raise _ResponseTypeError(media_type)
                    self.connected_url = str(response.url)
                    if media_type == "text/event-stream":
                        return await _inspect_event_stream(response, legacy=is_sse, token=self._token)
                if method in _DISCOVERY_METHODS and media_type == "text/html":
                    raise _ResponseTypeError(media_type)
                if media_type == "application/json":
                    # Correlate JSON body read failures before handing the response to the SDK.
                    body = await response.aread()
                    if not is_sse and method in _DISCOVERY_METHODS:
                        try:
                            JSONRPCMessage.model_validate_json(body)
                        except ValueError:
                            # SDK validation errors can log the raw response body.
                            raise _ResponseTypeError(media_type) from None
                return response
            if redirect := next_request_within_origin(response):
                count = request.extensions.get(_REDIRECT_COUNT, 0)
                if count < self.max_redirects:
                    redirect.extensions[_REDIRECT_COUNT] = count + 1
                    await response.aread()
                    return response
            if opening_request or method in _DISCOVERY_METHODS:
                # Preserve status codes the SDK would lose, such as POST 404 on an expired session.
                response.raise_for_status()
        except (RequestError, HTTPStatusError, _ResponseTypeError, _CredentialInURL) as exc:
            if response is not None:
                await response.aclose()
            if method in _DISCOVERY_METHODS and "id" in message and not opening_request:
                # Keep HTTP errors scoped to one RPC on a session shared by concurrent items.
                reason = diagnose(exc, str(request.url), use_env_proxy=self.trust_env, token=self._token)
                if self._on_sse_post_error:
                    await self._on_sse_post_error(message, exc, reason)
                    return Response(202, request=request)
                return Response(200, request=request, json=_rpc_error(message, reason))
            raise
        return response


class MCPClient:
    def __init__(self, session: ClientSession, transport: str, url: str, config: MCPConfig) -> None:
        self._session = session
        self.transport = transport
        self.url = url
        self._config = config
        self._redact = secret_pattern(asdict(config))

    def _diagnosis(self, exc: BaseException) -> str:
        return diagnose(exc, self.url, use_env_proxy=self._config.use_env_proxy, token=self._config.token)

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
                        raise MCPError(f"MCP at {self.url} returned a repeated tool-list cursor")
                    seen_cursors.add(cursor)
        except MCPError:
            raise
        except Exception as exc:
            raise MCPError(f"{self.url}\n{self._diagnosis(exc)}") from None

    async def call_tool(self, name: str, args: dict[str, Any]) -> str:
        try:
            result = await self._session.call_tool(name, arguments=args)
        except Exception as exc:
            raise MCPError(f"{self.url}\n{self._diagnosis(exc)}") from None
        text = "\n".join(part.text if isinstance(part, TextContent) else f"[{part.type}]" for part in result.content)
        text = mask_secrets(text, redact=self._redact)
        if result.isError:
            raise MCPError(text[:200] or "MCP server reported a tool error")
        return text


@asynccontextmanager
async def _open_transport(config: MCPConfig, transport: str, url: str) -> AsyncIterator[MCPClient]:
    headers = {"Authorization": f"Bearer {config.token}"} if config.auth == "bearer" else None
    stack = AsyncExitStack()
    post_error: Exception | None = None
    try:
        http: _MCPHTTPClient | None = None
        async with asyncio.timeout(_DISCOVERY_TIMEOUT):
            if transport == "sse":
                async def receive_post_error(message: dict[str, Any], exc: Exception, reason: str) -> None:
                    # The legacy SSE writer cannot forward failed POSTs to the read stream.
                    # Give the SDK's request router the corresponding JSON-RPC error directly.
                    nonlocal post_error
                    if message["method"] == "initialize":
                        post_error = exc
                    error = JSONRPCMessage.model_validate(_rpc_error(message, reason))
                    await session._handle_response(SessionMessage(error))

                def sse_http_client(
                    headers: dict[str, str] | None = None, timeout: Timeout | None = None, auth: Any = None,
                ) -> AsyncClient:
                    nonlocal http
                    http = _MCPHTTPClient(
                        mcp_transport=transport, token=config.token, trust_env=config.use_env_proxy,
                        headers=headers, timeout=timeout, auth=auth, on_sse_post_error=receive_post_error,
                    )
                    return http

                read, write = await stack.enter_async_context(sse_client(
                    url, headers=headers, timeout=_DISCOVERY_TIMEOUT, httpx_client_factory=sse_http_client,
                ))
            else:
                http = await stack.enter_async_context(_MCPHTTPClient(
                    mcp_transport=transport, token=config.token, trust_env=config.use_env_proxy,
                    headers=headers, timeout=Timeout(_DISCOVERY_TIMEOUT, read=300),
                ))
                read, write, _ = await stack.enter_async_context(streamable_http_client(url, http_client=http))
            session = await stack.enter_async_context(ClientSession(read, write))
            try:
                await session.initialize()
            except Exception:
                if post_error is not None:
                    raise post_error from None
                raise
        final_url = http.connected_url if http else None
        safe_url = mask_secrets({"url": final_url or url}, redact=secret_pattern(asdict(config)))["url"]
        yield MCPClient(session, transport, safe_url, config)
    finally:
        # Leave the SDK task groups without passing unrelated generation errors into them.
        await stack.aclose()


@asynccontextmanager
async def open_mcp(
    config: MCPConfig, *, on_attempt: Callable[[str, str, str], None] | None = None,
) -> AsyncIterator[MCPClient]:
    """Open one initialized MCP session for discovery and concurrent tool calls."""
    require_resolved(config)
    if not isinstance(config.url, str) or not config.url.strip():
        raise ConfigError("mcp.url must be a non-empty string")
    if config.auth not in ("none", "bearer"):
        raise ConfigError("mcp.auth must be none or bearer")
    raw_token = config.token
    if config.auth == "bearer":
        if not isinstance(raw_token, str) or not (token := normalize_secret(raw_token)):
            raise ConfigError("mcp.token must be a non-empty Bearer token")
        config = replace(config, token=token)
    redact = secret_pattern([asdict(config), {"token": raw_token}])
    endpoint = mask_secrets({"url": config.url}, redact=redact)["url"]
    if endpoint != config.url:
        raise ConfigError(f"MCP URL must exclude credentials. Use mcp.token for Bearer authentication at {endpoint}")
    parts = urlsplit(endpoint)
    try:
        parts.port  # Validate an explicit port.
    except ValueError:
        raise ConfigError("mcp.url must have a valid port") from None
    if parts.scheme not in {"http", "https"} or not parts.hostname or parts.fragment:
        raise ConfigError("mcp.url must be an HTTP or HTTPS endpoint")
    automatic = config.transport == "auto"
    candidates = [("sse", "SSE", endpoint)] if config.transport == "sse" else [
        ("streamable_http", "Streamable HTTP", endpoint),
    ]
    if automatic:
        candidates.append(("sse", "SSE", endpoint))
        path = parts.path.rstrip("/")
        if not path.endswith("/sse"):
            candidates.append(("sse", "SSE(/sse)", urlunsplit(parts._replace(path=f"{path}/sse"))))
    failures: list[tuple[str, str, _Failure]] = []
    for transport, label, url in candidates:
        context = _open_transport(config, transport, url)
        try:
            client = await context.__aenter__()
        except Exception as exc:
            failure = _classify(exc)
            failures.append((label, url, failure))
            if on_attempt:
                on_attempt(label, url, failure.label)
            if failure.stop or (transport == "streamable_http" and failure.status not in _FALLBACK_STATUS
                                and failure.kind not in {"html", "content_type"}):
                break
            continue
        try:
            if on_attempt:
                on_attempt(label, url, "연결됨")
            yield client
        finally:
            try:
                await context.__aexit__(None, None, None)
            except Exception as exc:
                reason = diagnose(exc, client.url, use_env_proxy=config.use_env_proxy, token=config.token)
                raise MCPError(f"{client.url}\n{reason}") from None
        return

    _, url, last = failures[-1]
    if last.status == 404:
        # A missing alternate path adds less information than an incompatible response on the original URL.
        _, url, last = next((attempt for attempt in reversed(failures) if attempt[2].status != 404), failures[-1])
    reason = diagnose(last.error, url, use_env_proxy=config.use_env_proxy, token=config.token)
    attempts = " · ".join(f"{label}: {failure.label}" for label, _, failure in failures)
    raise MCPError(f"{endpoint}\n{reason}" + (f"\n{attempts}" if automatic else ""))
