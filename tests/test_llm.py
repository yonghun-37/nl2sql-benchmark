import asyncio
import json
from collections.abc import Callable

import httpx
import openai
import pytest

from nl2sql_bench.config import LLMConfig


def test_chat_completion_converts_tools_and_usage(monkeypatch: pytest.MonkeyPatch) -> None:
    from nl2sql_bench.llm.base import Message, ToolCall, ToolSpec, Usage
    from nl2sql_bench.llm.openai_compat import OpenAICompatClient

    def respond(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://proxy.example/v1/chat/completions"
        assert request.headers["Authorization"] == "Bearer synthetic-key"
        body = json.loads(request.content)
        assert body["model"] == "proxy-model"
        assert body["temperature"] == 0.2
        assert (body["max_tokens"], body["seed"], body["vendor_option"]) == (50, 7, "custom")
        assert body["messages"][1]["tool_calls"][0]["function"] == {
            "name": "lookup", "arguments": '{"name": "sample"}',
        }
        assert body["messages"][2] == {"role": "tool", "content": "sample", "tool_call_id": "call-1"}
        assert body["tools"] == [{
            "type": "function", "function": {
                "name": "lookup", "description": "Lookup metadata", "parameters": {"type": "object"},
            },
        }]
        return httpx.Response(200, json={
            "id": "test", "object": "chat.completion", "created": 0, "model": "synthetic",
            "choices": [{"index": 0, "finish_reason": "tool_calls", "message": {
                "role": "assistant", "content": None,
                "tool_calls": [
                    {"id": "call-2", "type": "function", "function": {"name": "lookup", "arguments": "broken{"}},
                    {"id": "call-3", "type": "function", "function": {"name": "lookup", "arguments": "[]"}},
                    {"id": "call-4", "type": "function", "function": {"name": "lookup", "arguments": '{"x":NaN}'}},
                    {"id": "call-5", "type": "function", "function": {"name": "lookup", "arguments": '{"x":1e999}'}},
                ],
            }}],
            "usage": {"prompt_tokens": 15, "completion_tokens": 6, "total_tokens": 21},
        })

    _mock_transport(monkeypatch, respond)

    async def chat() -> None:
        config = LLMConfig(
            "openai_compat", "proxy-model", "https://proxy.example/v1", ' "synthetic-\nkey" ', 0.2,
            extra={"max_tokens": 50, "seed": 7, "vendor_option": "custom"},
        )
        async with OpenAICompatClient(config) as client:
            result = await client.chat(
                [Message("user", "question"),
                 Message("assistant", None, [ToolCall("call-1", "lookup", {"name": "sample"})]),
                 Message("tool", "sample", tool_call_id="call-1")],
                [ToolSpec("lookup", "Lookup metadata", {"type": "object"})],
            )
        assert result.message.tool_calls == [
            ToolCall("call-2", "lookup", {"_raw": "broken{"}), ToolCall("call-3", "lookup", {"_raw": "[]"}),
            ToolCall("call-4", "lookup", {"_raw": '{"x":NaN}'}), ToolCall("call-5", "lookup", {"_raw": '{"x":1e999}'}),
        ]
        assert result.usage == Usage(15, 6)
        assert result.raw_finish_reason == "tool_calls"

    asyncio.run(chat())


@pytest.mark.parametrize(("status", "attempts"), [(429, 5), (503, 5), (None, 5), (401, 1), (408, 1)])
def test_chat_retries_only_transient_failures(
    monkeypatch: pytest.MonkeyPatch, status: int | None, attempts: int,
) -> None:
    from nl2sql_bench.llm.base import Message
    from nl2sql_bench.llm.openai_compat import OpenAICompatClient

    requests = 0
    delays: list[float] = []

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal requests
        requests += 1
        if status is None:
            raise httpx.ConnectError("connection failed", request=request)
        return httpx.Response(status, json={"error": {"message": "synthetic proxy error"}})

    async def backoff(seconds: float) -> None:
        delays.append(seconds)

    _mock_transport(monkeypatch, respond)
    monkeypatch.setattr("nl2sql_bench.llm.openai_compat.sleep", backoff)

    async def chat() -> None:
        config = LLMConfig("openai_compat", "model", "https://proxy.example/v1", "synthetic-key")
        async with OpenAICompatClient(config) as client:
            with pytest.raises(openai.APIError):
                await client.chat([Message("user", "question")])

    asyncio.run(chat())
    assert requests == attempts
    assert delays == ([1, 2, 4, 8] if attempts == 5 else [])


def _mock_transport(
    monkeypatch: pytest.MonkeyPatch, respond: Callable[[httpx.Request], httpx.Response],
) -> None:
    def client(**options: object) -> openai.AsyncOpenAI:
        http = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        return openai.AsyncOpenAI(http_client=http, **options)

    monkeypatch.setattr("nl2sql_bench.llm.openai_compat.AsyncOpenAI", client)


def test_llm_can_disable_environment_proxy() -> None:
    from nl2sql_bench.llm.openai_compat import OpenAICompatClient

    async def check_client() -> None:
        config = LLMConfig(
            "openai_compat", "fixture", "https://models.test/v1", "synthetic-key", use_env_proxy=False,
        )
        async with OpenAICompatClient(config) as client:
            assert client._client._client.trust_env is False

    asyncio.run(check_client())


@pytest.mark.parametrize(("text", "fenced_only", "expected"), [
    ("Answer below\n```SQL\nSELECT 1\n```\nEnd", False, "SELECT 1"),
    ("  SELECT 2\n ", False, "SELECT 2"),
    ("  SELECT 2\n ", True, None),
    ("```sql\n  \n```", False, None),
    ("  ", False, None),
    (None, False, None),
])
def test_extract_sql(text: str | None, fenced_only: bool, expected: str | None) -> None:
    from nl2sql_bench.sql_extract import extract_sql

    assert extract_sql(text, fenced_only=fenced_only) == expected


def test_keyless_connection_uses_custom_headers_without_logging_them(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    from nl2sql_bench.llm.base import Message
    from nl2sql_bench.llm.openai_compat import OpenAICompatClient

    secret = "synthetic-custom-header-value"

    def respond(request: httpx.Request) -> httpx.Response:
        assert "authorization" not in request.headers
        assert request.headers["x-fixture-credential"] == secret
        return httpx.Response(200, json={
            "id": "test", "object": "chat.completion", "created": 0, "model": "fixture",
            "choices": [{"index": 0, "finish_reason": "stop", "message": {
                "role": "assistant", "content": "SELECT 1",
            }}],
        })

    monkeypatch.setattr(
        "nl2sql_bench.llm.openai_compat.DefaultAsyncHttpxClient",
        lambda **kwargs: httpx.AsyncClient(transport=httpx.MockTransport(respond), **kwargs),
    )
    caplog.set_level("DEBUG", logger="openai._base_client")

    async def chat() -> None:
        config = LLMConfig(
            "openai_compat", "fixture", "https://models.test/v1",
            headers={"X-Fixture-Credential": secret}, api_key_optional=True,
        )
        async with OpenAICompatClient(config) as client:
            assert (await client.chat([Message("user", "fixture")])).message.content == "SELECT 1"

    asyncio.run(chat())
    assert secret not in caplog.text
