from collections.abc import Awaitable, Callable, Sequence

from nl2sql_bench.executor.solver_sql import RUN_SQL, SolverSQL
from nl2sql_bench.llm.base import LLMClient, Message, ToolCall, ToolSpec
from nl2sql_bench.mcp_client import SUBMIT_SQL_NAME
from nl2sql_bench.sql_extract import extract_sql
from nl2sql_bench.types import GenerationTrace, Prediction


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
EXEC_INSTRUCTIONS = (
    "This evaluation uses the execution-enabled track. You may use the built-in run_sql tool to inspect "
    "and validate read-only ClickHouse queries on the question's host. This permission supersedes any "
    "earlier instructions restricting database queries. Call submit_sql with your final query."
)


async def run_tool_loop(
    llm: LLMClient, messages: list[Message], tools: Sequence[ToolSpec], trace: GenerationTrace, *,
    max_steps: int, host: str, solver: SolverSQL | None,
    call_mcp: Callable[[ToolCall], Awaitable[str]] | None = None,
    fenced_only: bool = True,
) -> Prediction:
    specs = (*tools, RUN_SQL, _SUBMIT_SQL) if solver is not None else (*tools, _SUBMIT_SQL)
    trace.messages.extend(messages)
    reminders = 0
    steps = 0
    while steps < max_steps:
        steps += 1
        trace.llm_calls += 1
        response = await llm.chat(messages, specs)
        trace.usage.input_tokens += response.usage.input_tokens
        trace.usage.output_tokens += response.usage.output_tokens
        trace.raw_finish_reason = response.raw_finish_reason
        message = response.message
        messages.append(message)
        trace.messages.append(message)

        if not message.tool_calls:
            sql = extract_sql(message.content, fenced_only=fenced_only)
            if sql:
                trace.stop_reason = "submitted"
                return Prediction(sql, "ok")
            if steps == max_steps:
                break
            if reminders == _MAX_REMINDERS:
                trace.stop_reason = "no_sql"
                return Prediction(None, "no_sql")
            reminders += 1
            reminder = Message("user", "Call submit_sql with your final ClickHouse query.")
            messages.append(reminder)
            trace.messages.append(reminder)
            continue

        for index, call in enumerate(message.tool_calls):
            if solver is not None and index:
                if steps == max_steps:
                    break
                steps += 1
            trace.tool_calls += 1
            trace.tool_calls_by_name[call.name] = trace.tool_calls_by_name.get(call.name, 0) + 1
            sql = None
            if call.name == SUBMIT_SQL_NAME:
                argument = call.arguments.get("sql")
                sql = argument.strip() if isinstance(argument, str) else None
                content = "SQL submitted." if sql else "Tool error: submit_sql requires a non-empty sql string."
            elif solver is not None and call.name == RUN_SQL.name:
                content = await solver.call(call, host, trace)
            elif call_mcp is not None:
                content = await call_mcp(call)
            else:
                content = "Tool error: requested tool is unavailable."
            tool_message = Message("tool", content, tool_call_id=call.id)
            messages.append(tool_message)
            trace.messages.append(tool_message)
            if sql:
                trace.stop_reason = "submitted"
                return Prediction(sql, "ok")

    trace.stop_reason = "max_steps"
    return Prediction(None, "no_sql")
