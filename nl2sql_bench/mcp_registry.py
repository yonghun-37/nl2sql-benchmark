import hashlib
import json
import re
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import asdict, dataclass, replace
from typing import Any, Protocol

from nl2sql_bench.config import ConfigError, MCPConfig, mask_secrets, secret_pattern
from nl2sql_bench.llm.base import ToolSpec
from nl2sql_bench.mcp_client import MCPError, filter_tools, open_mcp
from nl2sql_bench.settings import Record, SettingsStore, validate_url


class ToolCaller(Protocol):
    async def call_tool(self, name: str, args: dict[str, Any]) -> str: ...


def server_config(store: SettingsStore, entry: Record, allowed: list[str] | None = None) -> MCPConfig:
    values = {"url": entry["url"]}
    if entry["auth"] == "bearer":
        values["token"] = entry["token"]
    resolved = store.resolve(values)
    validate_url(resolved["url"], "url")
    return MCPConfig(
        **resolved, auth=entry["auth"], tool_allowlist=allowed, tool_denylist=entry["tool_denylist"],
        transport=entry["transport"], use_env_proxy=entry["use_env_proxy"],
    )


@dataclass(frozen=True)
class MCPConnection:
    transport: str
    url: str


@dataclass(frozen=True)
class Catalog:
    tools: list[ToolSpec]
    blocked: dict[str, str]

    @property
    def digest(self) -> str:
        payload = json.dumps([asdict(tool) for tool in sorted(self.tools, key=lambda tool: tool.name)],
                             sort_keys=True)
        return hashlib.sha256(payload.encode()).hexdigest()

    def allowed(self, server_id: str, names: list[str] | None) -> list[ToolSpec]:
        if names is None:
            return [tool for tool in self.tools if tool.name not in self.blocked]
        by_name = {tool.name: tool for tool in self.tools}
        missing = [name for name in names if name not in by_name]
        blocked = [name for name in names if name in self.blocked]
        if missing or blocked:
            details = []
            if missing:
                details.append(f"missing tools {', '.join(missing)}")
            if blocked:
                details.append(f"blocked tools {', '.join(blocked)}")
            raise ConfigError(f"MCP server {server_id} has {' and '.join(details)}")
        return [by_name[name] for name in names]


def inspect_catalog(tools: list[ToolSpec], config: MCPConfig) -> Catalog:
    if len({tool.name for tool in tools}) != len(tools):
        raise ConfigError("MCP server reported duplicate tool names")
    hard_policy = replace(config, tool_allowlist=None, tool_denylist=[])
    _, unsafe = filter_tools(tools, hard_policy)
    _, hidden = filter_tools(tools, replace(config, tool_allowlist=None))
    blocked = {
        name: ("Query execution, data changes, or a reserved tool name are blocked"
               if name in unsafe else "Blocked by the server denylist")
        for name in hidden
    }
    redact = secret_pattern(asdict(config))
    if redact is not None:
        blocked.update({
            tool.name: "Tool name contains credentials" for tool in tools if redact.search(tool.name)
        })
    return Catalog(tools, blocked)


async def discover(config: MCPConfig) -> tuple[Catalog, MCPConnection]:
    async with open_mcp(config) as client:
        return inspect_catalog(await client.list_tools(), config), MCPConnection(client.transport, client.url)


def namespaced_tool(server_id: str, tool: str) -> str:
    original = f"{server_id}__{tool}"
    if len(original) <= 64 and re.fullmatch(r"[A-Za-z0-9_-]+", original):
        return original
    slug = re.sub(r"[^A-Za-z0-9_-]", "_", original)
    digest = hashlib.sha256(json.dumps((server_id, tool)).encode()).hexdigest()[:12]
    return f"{slug[:50]}__{digest}"


def _check_collision(name: str, existing: Mapping[str, object]) -> None:
    if name in existing:
        raise ConfigError(f"MCP tool name collision: {name}")


class MultiMCP:
    def __init__(self) -> None:
        self.tools: list[ToolSpec] = []
        self.hidden: list[str] = []
        self.catalog_hashes: dict[str, str] = {}
        self.connections: dict[str, MCPConnection] = {}
        self._routes: dict[str, tuple[ToolCaller, str]] = {}

    def add(self, server_id: str, client: ToolCaller, tools: Sequence[ToolSpec]) -> None:
        for tool in tools:
            name = namespaced_tool(server_id, tool.name)
            _check_collision(name, self._routes)
            self.tools.append(replace(tool, name=name))
            self._routes[name] = client, tool.name

    async def call_tool(self, name: str, args: dict[str, Any]) -> str:
        client, original = self._routes[name]
        return await client.call_tool(original, args)


@asynccontextmanager
async def open_multiple(servers: Mapping[str, MCPConfig]) -> AsyncIterator[MultiMCP]:
    router = MultiMCP()
    async with AsyncExitStack() as stack:
        for server_id, config in servers.items():
            client = await stack.enter_async_context(open_mcp(config))
            catalog = inspect_catalog(await client.list_tools(), config)
            redact = secret_pattern(asdict(config))
            tools = [
                replace(tool, description=mask_secrets(tool.description, redact=redact),
                        json_schema=mask_secrets(tool.json_schema, redact=redact, redact_keys=True, mask_fields=False))
                for tool in catalog.allowed(server_id, config.tool_allowlist)
            ]
            router.catalog_hashes[server_id] = catalog.digest
            router.connections[server_id] = MCPConnection(client.transport, client.url)
            router.hidden.extend(namespaced_tool(server_id, name) for name in catalog.blocked)
            router.add(server_id, client, tools)
        yield router


async def verify_servers(servers: Mapping[str, MCPConfig]) -> tuple[dict[str, str], dict[str, MCPConnection]]:
    hashes: dict[str, str] = {}
    connections: dict[str, MCPConnection] = {}
    names: dict[str, None] = {}
    for server_id, config in servers.items():
        try:
            catalog, connections[server_id] = await discover(config)
            hashes[server_id] = catalog.digest
            for tool in catalog.allowed(server_id, config.tool_allowlist):
                name = namespaced_tool(server_id, tool.name)
                _check_collision(name, names)
                names[name] = None
        except (ConfigError, MCPError) as exc:
            raise ConfigError(mask_secrets(str(exc), redact=secret_pattern(asdict(config)))) from None
    return hashes, connections
