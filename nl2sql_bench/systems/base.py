from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Protocol

from nl2sql_bench.config import ConfigError, SystemConfig, require_resolved
from nl2sql_bench.executor.solver_sql import SolverSQL
from nl2sql_bench.llm.base import ToolSpec
from nl2sql_bench.llm.openai_compat import OpenAICompatClient
from nl2sql_bench.mcp_client import MCPClient, filter_tools, open_mcp
from nl2sql_bench.mcp_registry import MCPConnection, open_multiple
from nl2sql_bench.prompts import PromptStore
from nl2sql_bench.systems.llm_mcp import LLMMCPSystem
from nl2sql_bench.systems.llm_only import LLMOnlySystem
from nl2sql_bench.types import GenerationTrace, Prediction, Question


class NL2SQLSystem(Protocol):
    name: str
    prompt_hash: str
    schema_hash: str | None

    async def generate(self, item: Question, *, trace: GenerationTrace | None = None) -> Prediction: ...


@asynccontextmanager
async def open_system_mcp(config: SystemConfig) -> AsyncIterator[tuple[MCPClient, list[ToolSpec], list[str]]]:
    require_resolved(config.type)
    if config.type != "llm_mcp" or config.mcp is None:
        raise ConfigError("The system must be llm_mcp and have an mcp configuration")
    async with open_mcp(config.mcp) as mcp:
        tools, hidden = filter_tools(await mcp.list_tools(), config.mcp)
        yield mcp, tools, hidden


@asynccontextmanager
async def build_system(config: SystemConfig, *, solver: SolverSQL | None = None) -> AsyncIterator[NL2SQLSystem]:
    """Open a configured generation system for one run."""
    require_resolved((config.type, config.llm.provider, config.prompt))
    if config.type not in ("llm_only", "llm_mcp"):
        raise ConfigError(f"Unsupported system type {config.type}")
    if config.llm.provider != "openai_compat":
        raise ConfigError(f"Unsupported LLM provider {config.llm.provider}")
    prompt = config._prompt_text
    if prompt is None:
        prompt = PromptStore(Path(".nlb/prompts")).resolve(
            config.prompt or f"prompts/{config.type}.md", kind=config.type, allow_file=True,
        ).text
    if config.type == "llm_only":
        require_resolved(config.schema_file)
        schema = Path(config.schema_file).read_bytes().decode("utf-8") if config.schema_file else None
        async with OpenAICompatClient(config.llm) as llm:
            yield LLMOnlySystem(
                config.name, llm, prompt, schema, reference_date=config._reference_date,
                custom=(config.prompt or "").startswith("user:"),
                solver=solver, max_steps=config.max_steps,
            )
        return

    require_resolved(config.max_steps)
    try:
        max_steps = int(str(config.max_steps))
    except ValueError:
        raise ConfigError("system.max_steps must be a positive integer") from None
    if max_steps <= 0:
        raise ConfigError("system.max_steps must be a positive integer")
    async with OpenAICompatClient(config.llm) as llm:
        if config.mcp_servers:
            async with open_multiple(config.mcp_servers) as mcp:
                yield LLMMCPSystem(
                    config.name, llm, mcp, prompt, mcp.tools, max_steps=max_steps,
                    hidden_tools=mcp.hidden, catalog_hashes=mcp.catalog_hashes,
                    mcp_servers=mcp.connections, reference_date=config._reference_date,
                    solver=solver,
                )
        else:
            async with open_system_mcp(config) as (mcp, tools, hidden):
                yield LLMMCPSystem(
                    config.name, llm, mcp, prompt, tools, max_steps=max_steps, hidden_tools=hidden,
                    mcp_servers={config.name: MCPConnection(mcp.transport, mcp.url)}, reference_date=config._reference_date,
                    solver=solver,
                )
