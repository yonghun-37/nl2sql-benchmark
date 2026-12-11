import asyncio
import json
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest

from nl2sql_bench.cli import main
from nl2sql_bench.config import MCPConfig
from nl2sql_bench.llm.base import LLMResponse, Message, ToolCall, ToolSpec, Usage
from nl2sql_bench.types import GenerationTrace, Prediction, Question


_LOOKUP = ToolSpec("search_metadata", "Find tables.", {"type": "object"})
_QUESTION = Question("Which table contains orders?", "db.example", "easy")
_TOKEN = "synthetic-catalog-secret"


class FakeMCP:
    def __init__(self) -> None:
        self.transport = "sse"
        self.url = "https://metadata.example/mcp/sse"
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.hidden_tool = "run_sql"
        self.visible_tool = _LOOKUP

    async def list_tools(self) -> list[ToolSpec]:
        return [self.visible_tool, ToolSpec(self.hidden_tool, "", {"type": "object"})]

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> str:
        self.calls.append((name, arguments))
        if arguments.get("query") == "missing":
            raise ValueError("Missing table")
        return f"orders(id UInt64) {_TOKEN}"


class FakeLLM:
    def __init__(self, *messages: Message) -> None:
        self.responses = iter(messages)
        self.requests: list[tuple[list[Message], list[ToolSpec]]] = []

    async def chat(self, messages: Sequence[Message], tools: Sequence[ToolSpec] | None = None) -> LLMResponse:
        self.requests.append((list(messages), list(tools or [])))
        return LLMResponse(next(self.responses), Usage(5, 2), "stop")


def _tool(name: str, id_: str = "call", **args: Any) -> Message:
    return Message("assistant", tool_calls=[ToolCall(id_, name, args)])


def _solve(llm: FakeLLM, mcp: FakeMCP, *, max_steps: int = 15) -> tuple[Prediction, GenerationTrace]:
    from nl2sql_bench.systems.llm_mcp import LLMMCPSystem

    system = LLMMCPSystem("sample", llm, mcp, "Explore metadata for {db_host}.", [_LOOKUP], max_steps=max_steps)
    trace = GenerationTrace()
    return asyncio.run(system.generate(_QUESTION, trace=trace)), trace


def test_lookup_then_submit_sql_records_usage_and_trace() -> None:
    mcp = FakeMCP()
    llm = FakeLLM(_tool("search_metadata", query="orders"), _tool("submit_sql", "end", sql=" SELECT id FROM orders "))
    result, trace = _solve(llm, mcp)

    assert result == Prediction("SELECT id FROM orders", "ok")
    assert mcp.calls == [("search_metadata", {"query": "orders"})]
    messages, tools = llm.requests[1]
    assert messages[:2] == [
        Message("system", "Explore metadata for db.example."), Message("user", _QUESTION.question),
    ]
    assert messages[-1] == Message("tool", f"orders(id UInt64) {_TOKEN}", tool_call_id="call")
    assert [tool.name for tool in tools] == ["search_metadata", "submit_sql"]
    assert tools[-1].json_schema["required"] == ["sql"]
    assert trace.messages[-2].tool_calls == [ToolCall("end", "submit_sql", {"sql": " SELECT id FROM orders "})]
    assert trace.messages[-1].tool_call_id == "end"
    assert trace.usage == Usage(10, 4)
    assert trace.llm_calls == trace.tool_calls == 2
    assert trace.tool_calls_by_name == {"search_metadata": 1, "submit_sql": 1}


def test_fenced_sql_fallback_stops_without_a_tool() -> None:
    result, trace = _solve(FakeLLM(Message("assistant", "Here is the query.\n```sql\nSELECT 1\n```")), FakeMCP())
    assert result == Prediction("SELECT 1", "ok")
    assert trace.llm_calls == 1
    assert trace.tool_calls == 0


def test_first_submission_stops_remaining_calls() -> None:
    mcp = FakeMCP()
    llm = FakeLLM(Message("assistant", tool_calls=[
        ToolCall("submit", "submit_sql", {"sql": "SELECT 1"}),
        ToolCall("lookup", "search_metadata", {"query": "orders"}),
    ]))
    result, trace = _solve(llm, mcp)
    assert result == Prediction("SELECT 1", "ok")
    assert mcp.calls == []
    assert trace.tool_calls_by_name == {"submit_sql": 1}


def test_two_reminders_for_text_without_fenced_sql() -> None:
    llm = FakeLLM(*(Message("assistant", "SELECT 1") for _ in range(3)))
    result, trace = _solve(llm, FakeMCP())
    assert result == Prediction(None, "no_sql")
    assert trace.llm_calls == 3
    assert all(
        messages[-1].role == "user" and "submit_sql" in (messages[-1].content or "")
        for messages, _ in llm.requests[1:]
    )


def test_max_steps_counts_llm_turns_and_keeps_tool_counts() -> None:
    llm = FakeLLM(_tool("search_metadata", "first"), _tool("search_metadata", "second"))
    result, trace = _solve(llm, FakeMCP(), max_steps=2)
    assert result == Prediction(None, "no_sql")
    assert trace.llm_calls == trace.tool_calls == 2
    assert trace.tool_calls_by_name == {"search_metadata": 2}


def test_errors_and_hidden_tools_are_returned_as_tool_messages() -> None:
    llm = FakeLLM(Message("assistant", tool_calls=[
        ToolCall("blocked", "run_sql", {"sql": "SELECT 1"}),
        ToolCall("bad-lookup", "search_metadata", {"query": "missing"}),
        ToolCall("empty-submit", "submit_sql", {"sql": ""}),
    ]), _tool("submit_sql", "end", sql="SELECT 1"))
    mcp = FakeMCP()
    result, trace = _solve(llm, mcp, max_steps=2)
    assert result == Prediction("SELECT 1", "ok")
    assert mcp.calls == [("search_metadata", {"query": "missing"})]
    errors = {message.tool_call_id: message.content or "" for message in llm.requests[1][0] if message.role == "tool"}
    assert "unavailable" in errors["blocked"]
    assert "Missing table" in errors["bad-lookup"]
    assert "non-empty" in errors["empty-submit"]
    assert trace.tool_calls_by_name == {"run_sql": 1, "search_metadata": 1, "submit_sql": 2}


def test_cli_lists_filtered_tools_and_generation_records_one_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from nl2sql_bench.llm.openai_compat import OpenAICompatClient

    monkeypatch.chdir(tmp_path)
    Path("golden.jsonl").write_text("".join(
        json.dumps({"id": id_, "question": id_, "gold_sql": "SELECT 999", "db_host": "test", "difficulty": "easy"}) + "\n"
        for id_ in ("first", "second", "third")
    ), encoding="utf-8")
    prompt = Path(__file__).resolve().parents[1] / "prompts/llm_mcp.md"
    Path("config.yaml").write_text(
        "dataset: {path: golden.jsonl}\n"
        "systems:\n"
        "  - name: sample\n"
        "    type: llm_mcp\n"
        f"    prompt: {prompt}\n"
        "    llm: {provider: openai_compat, model: alias, base_url: '${NLB_TEST_LLM_URL}', api_key: '${NLB_TEST_LLM_KEY}'}\n"
        f"    mcp: {{url: https://metadata.example/mcp, token: {_TOKEN}}}\n"
        "trace: {max_chars: 40}\n",
        encoding="utf-8",
    )
    monkeypatch.delenv("NLB_TEST_LLM_URL", raising=False)
    monkeypatch.delenv("NLB_TEST_LLM_KEY", raising=False)

    mcp = FakeMCP()
    lifetimes: list[str] = []

    @asynccontextmanager
    async def connect(config: MCPConfig, *, on_attempt: object = None) -> AsyncIterator[FakeMCP]:
        assert config.token == _TOKEN
        lifetimes.append("open")
        try:
            yield mcp
        finally:
            lifetimes.append("close")

    monkeypatch.setattr("nl2sql_bench.systems.base.open_mcp", connect)
    monkeypatch.setattr("nl2sql_bench.cli.open_mcp", connect, raising=False)
    args = ["--config", "config.yaml", "--system", "sample"]
    assert main(["mcp-tools", *args]) == 0
    assert capsys.readouterr().out.splitlines() == [
        f"토큰 {len(_TOKEN)}자 · JWT 아님", "search_metadata", "run_sql (hidden)",
    ]
    assert lifetimes == ["open", "close"]
    lifetimes.clear()

    monkeypatch.setenv("NLB_TEST_LLM_URL", "https://proxy.example/v1")
    monkeypatch.setenv("NLB_TEST_LLM_KEY", "synthetic-llm-key")
    async def chat(
        self: OpenAICompatClient, messages: Sequence[Message], tools: Sequence[ToolSpec] | None = None,
    ) -> LLMResponse:
        if messages[-1].role == "tool":
            return LLMResponse(_tool("submit_sql", "end", sql="SELECT 1"))
        await asyncio.sleep(0)
        assert "SELECT 999" not in repr(messages)
        assert [tool.name for tool in tools or ()] == ["search_metadata", "submit_sql"]
        return LLMResponse(_tool("search_metadata", query=messages[-1].content))

    monkeypatch.setattr(OpenAICompatClient, "chat", chat)
    assert main(["generate", *args, "--run-id", "mcp", "--limit", "2"]) == 0
    assert lifetimes == ["open", "close"]
    assert {args["query"] for _, args in mcp.calls} == {"first", "second"}
    run = Path("runs/mcp")
    metadata = json.loads((run / "run_meta.json").read_text())
    assert metadata["hidden_tools"] == ["run_sql"]
    assert metadata["mcp_servers"]["sample"] == {"transport": "sse", "url": mcp.url}
    assert metadata["system_config"]["mcp"]["token"] == "***"
    assert "auth" not in metadata["system_config"]["mcp"]
    assert "mcp_servers" not in metadata["system_config"]
    assert "headers" not in metadata["system_config"]["llm"]
    assert "api_key_optional" not in metadata["system_config"]["llm"]
    for line in (run / "predictions.jsonl").read_text().splitlines():
        record = json.loads(line)
        assert record["tool_calls_by_name"] == {"search_metadata": 1, "submit_sql": 1}
        assert record["stop_reason"] == "submitted"
        trace = json.loads((run / record["trace_path"]).read_text())
        assert trace["messages"][3]["content"] == "orders(id UInt64) ***"
    for artifact in run.rglob("*.json*"):
        assert _TOKEN not in artifact.read_text()

    # Artifacts created before transport negotiation lack the runtime metadata.
    metadata.pop("mcp_servers")
    (run / "run_meta.json").write_text(json.dumps(metadata), encoding="utf-8")
    mcp.hidden_tool = "delete_entity"
    assert main(["generate", *args, "--run-id", "mcp", "--resume", "--limit", "2"]) == 0
    assert len(mcp.calls) == 2
    metadata = json.loads((run / "run_meta.json").read_text())
    assert metadata["hidden_tools"] == ["delete_entity", "run_sql"]
    assert metadata["mcp_servers"]["sample"] == {"transport": "sse", "url": mcp.url}

    mcp.visible_tool = ToolSpec("search_metadata", "Find relevant assets.", {"type": "object"})
    assert main(["generate", *args, "--run-id", "mcp", "--resume"]) == 1
    assert "MCP tool catalog differs" in capsys.readouterr().err
    assert len(mcp.calls) == 2


def test_multiple_mcp_servers_dispatch_same_tool_name_and_record_calls() -> None:
    from nl2sql_bench.mcp_registry import MultiMCP
    from nl2sql_bench.systems.llm_mcp import LLMMCPSystem

    east, west = FakeMCP(), FakeMCP()
    router = MultiMCP()
    router.add("east", east, [_LOOKUP])
    router.add("west", west, [_LOOKUP, ToolSpec("한글-" + "x" * 80, "", {"type": "object"})])
    names = [tool.name for tool in router.tools]
    assert names[:2] == ["east__search_metadata", "west__search_metadata"]
    assert len(names[2]) <= 64 and names[2].isascii()

    llm = FakeLLM(_tool(names[0], "east", query="east"), _tool(names[1], "west", query="west"),
                  _tool("submit_sql", "end", sql="SELECT 1"))
    trace = GenerationTrace()
    system = LLMMCPSystem("sample", llm, router, "Read metadata.", router.tools)
    assert asyncio.run(system.generate(_QUESTION, trace=trace)) == Prediction("SELECT 1", "ok")
    assert east.calls == [("search_metadata", {"query": "east"})]
    assert west.calls == [("search_metadata", {"query": "west"})]
    assert trace.tool_calls_by_name == {"east__search_metadata": 1, "west__search_metadata": 1, "submit_sql": 1}


def test_multi_mcp_detects_ambiguous_namespaces() -> None:
    from nl2sql_bench.mcp_registry import MultiMCP

    router = MultiMCP()
    router.add("one__two", FakeMCP(), [ToolSpec("lookup", "", {})])
    with pytest.raises(ValueError, match="collision"):
        router.add("one", FakeMCP(), [ToolSpec("two__lookup", "", {})])


def test_mcp_records_step_limit_and_early_no_sql_separately() -> None:
    for max_steps, expected in [(2, "max_steps"), (5, "no_sql")]:
        llm = FakeLLM(*[Message("assistant", "No query.")] * 5)
        result, trace = _solve(llm, FakeMCP(), max_steps=max_steps)
        assert result.status == "no_sql"
        assert trace.stop_reason == expected
