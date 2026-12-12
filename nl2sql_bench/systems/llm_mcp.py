import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import asdict
from typing import Any, Protocol

from nl2sql_bench.llm.base import LLMClient, Message, ToolCall, ToolSpec
from nl2sql_bench.executor.solver_sql import SolverSQL
from nl2sql_bench.mcp_registry import MCPConnection
from nl2sql_bench.prompts import render_prompt
from nl2sql_bench.systems.tool_loop import EXEC_INSTRUCTIONS, run_tool_loop
from nl2sql_bench.types import GenerationTrace, Prediction, Question


class MCPToolCaller(Protocol):
    async def call_tool(self, name: str, args: dict[str, Any]) -> str: ...


class LLMMCPSystem:
    schema_hash: str | None = None

    def __init__(
        self, name: str, llm: LLMClient, mcp: MCPToolCaller, prompt: str, tools: Sequence[ToolSpec],
        *, max_steps: int = 15, hidden_tools: Sequence[str] = (), catalog_hashes: Mapping[str, str] | None = None,
        mcp_servers: Mapping[str, MCPConnection] | None = None, reference_date: str = "",
        solver: SolverSQL | None = None,
    ) -> None:
        self.name = name
        self.prompt_hash = hashlib.sha256(prompt.encode("utf-8")).hexdigest()
        self.hidden_tools = tuple(hidden_tools)
        self.catalog_hashes = dict(catalog_hashes or {})
        self.mcp_servers = dict(mcp_servers or {})
        catalog = json.dumps([asdict(tool) for tool in tools], sort_keys=True)
        self.mcp_tools_hash = hashlib.sha256(catalog.encode("utf-8")).hexdigest()
        self._llm = llm
        self._mcp = mcp
        self._prompt = prompt
        self._reference_date = reference_date
        self._mcp_names = {tool.name for tool in tools}
        self.allowed_tools = sorted(self._mcp_names)
        self._tools = tuple(tools)
        self.solver = solver
        self._max_steps = max_steps

    async def generate(self, item: Question, *, trace: GenerationTrace | None = None) -> Prediction:
        if trace is None:
            trace = GenerationTrace()
        prompt = render_prompt(self._prompt, item.db_host, self._reference_date)
        if self.solver is not None:
            prompt += f"\n\n{EXEC_INSTRUCTIONS}"
        messages = [Message("system", prompt), Message("user", item.question)]
        return await run_tool_loop(
            self._llm, messages, self._tools, trace, max_steps=self._max_steps, host=item.db_host,
            solver=self.solver, call_mcp=self._call_mcp_tool,
        )

    async def _call_mcp_tool(self, call: ToolCall) -> str:
        if call.name not in self._mcp_names:
            return "Tool error: requested tool is unavailable."
        try:
            return await self._mcp.call_tool(call.name, call.arguments)
        except Exception as exc:
            return f"Tool error: {str(exc) or type(exc).__name__}"
