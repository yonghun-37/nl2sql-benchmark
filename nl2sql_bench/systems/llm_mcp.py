import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import asdict
from typing import Any, Protocol

from nl2sql_bench.llm.base import LLMClient, Message, ToolCall, ToolSpec
from nl2sql_bench.mcp_client import SUBMIT_SQL_NAME
from nl2sql_bench.mcp_registry import MCPConnection
from nl2sql_bench.prompts import render_prompt
from nl2sql_bench.sql_extract import extract_sql
from nl2sql_bench.types import GenerationTrace, Prediction, Question


_SUBMIT_SQL = ToolSpec(
    SUBMIT_SQL_NAME, "Submit the final ClickHouse SQL query.",
    {
        "type": "object",
        "properties": {"sql": {"type": "string"}},
        "required": ["sql"],
        "additionalProperties": False,
    },
)
_MAX_REMINDERS = 2


class MCPToolCaller(Protocol):
    async def call_tool(self, name: str, args: dict[str, Any]) -> str: ...


class LLMMCPSystem:
    schema_hash: str | None = None

    def __init__(
        self, name: str, llm: LLMClient, mcp: MCPToolCaller, prompt: str, tools: Sequence[ToolSpec],
        *, max_steps: int = 15, hidden_tools: Sequence[str] = (), catalog_hashes: Mapping[str, str] | None = None,
        mcp_servers: Mapping[str, MCPConnection] | None = None, reference_date: str = "",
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
        self._tools = (*tools, _SUBMIT_SQL)
        self._max_steps = max_steps

    async def generate(self, item: Question, *, trace: GenerationTrace | None = None) -> Prediction:
        if trace is None:
            trace = GenerationTrace()
        messages = [
            Message("system", render_prompt(self._prompt, item.db_host, self._reference_date)),
            Message("user", item.question),
        ]
        trace.messages.extend(messages)
        reminders = 0
        for step in range(self._max_steps):
            trace.llm_calls += 1
            response = await self._llm.chat(messages, self._tools)
            trace.usage.input_tokens += response.usage.input_tokens
            trace.usage.output_tokens += response.usage.output_tokens
            trace.raw_finish_reason = response.raw_finish_reason
            message = response.message
            messages.append(message)
            trace.messages.append(message)

            if not message.tool_calls:
                sql = extract_sql(message.content, fenced_only=True)
                if sql:
                    trace.stop_reason = "submitted"
                    return Prediction(sql, "ok")
                if step + 1 == self._max_steps:
                    break
                if reminders == _MAX_REMINDERS:
                    trace.stop_reason = "no_sql"
                    return Prediction(None, "no_sql")
                reminders += 1
                reminder = Message("user", "Call submit_sql with your final ClickHouse query.")
                messages.append(reminder)
                trace.messages.append(reminder)
                continue

            for call in message.tool_calls:
                trace.tool_calls += 1
                trace.tool_calls_by_name[call.name] = trace.tool_calls_by_name.get(call.name, 0) + 1
                sql = None
                if call.name == SUBMIT_SQL_NAME:
                    argument = call.arguments.get("sql")
                    sql = argument.strip() if isinstance(argument, str) else None
                    content = "SQL submitted." if sql else "Tool error: submit_sql requires a non-empty sql string."
                else:
                    content = await self._call_mcp_tool(call)
                tool_message = Message("tool", content, tool_call_id=call.id)
                messages.append(tool_message)
                trace.messages.append(tool_message)
                if sql:
                    trace.stop_reason = "submitted"
                    return Prediction(sql, "ok")

        trace.stop_reason = "max_steps"
        return Prediction(None, "no_sql")

    async def _call_mcp_tool(self, call: ToolCall) -> str:
        if call.name not in self._mcp_names:
            return "Tool error: requested tool is unavailable."
        try:
            return await self._mcp.call_tool(call.name, call.arguments)
        except Exception as exc:
            return f"Tool error: {str(exc) or type(exc).__name__}"
