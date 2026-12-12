import json
from asyncio import sleep
from collections.abc import Sequence
from types import TracebackType
from typing import Any, Self, cast

from openai import APIConnectionError, APIStatusError, AsyncOpenAI, DefaultAsyncHttpxClient, omit
from openai.types.chat import ChatCompletionMessageParam, ChatCompletionToolParam

from nl2sql_bench.config import ConfigError, LLMConfig, require_resolved
from nl2sql_bench.llm.base import LLMResponse, Message, ToolCall, ToolSpec, Usage
from nl2sql_bench.settings import normalize_secret


_MAX_ATTEMPTS = 5


def _request_message(message: Message) -> ChatCompletionMessageParam:
    payload: dict[str, Any] = {"role": message.role, "content": message.content}
    if message.tool_call_id is not None:
        payload["tool_call_id"] = message.tool_call_id
    if message.tool_calls:
        payload["tool_calls"] = [
            {"type": "function", "id": call.id, "function": {
                "name": call.name, "arguments": json.dumps(call.arguments, ensure_ascii=False),
            }}
            for call in message.tool_calls
        ]
    return cast(ChatCompletionMessageParam, payload)


def _arguments(raw: str) -> dict[str, Any]:
    try:
        value = json.loads(raw)
        if isinstance(value, dict):
            # Python accepts non-finite numbers that cannot be written to JSON artifacts.
            json.dumps(value, allow_nan=False)
            return value
    except (ValueError, RecursionError):
        pass
    return {"_raw": raw}


class OpenAICompatClient:
    """Use the Chat Completions API on the configured LiteLLM proxy."""

    def __init__(self, config: LLMConfig, *, retry: bool = True) -> None:
        require_resolved(config)
        api_key = normalize_secret(config.api_key, bearer=False) if config.api_key is not None else ""
        if not config.base_url or (not api_key and not config.api_key_optional):
            raise ConfigError("The LiteLLM proxy requires llm.base_url and llm.api_key")
        if not isinstance(config.extra, dict):
            raise ConfigError("llm.extra must be a mapping")
        if config.extra.keys() & {"model", "messages", "tools", "temperature", "stream"}:
            raise ConfigError("llm.extra cannot override model, messages, tools, temperature, or stream")
        self._config = config
        self._max_attempts = _MAX_ATTEMPTS if retry else 1
        headers = {
            "Authorization" if key.lower() == "authorization" else key: value
            for key, value in config.headers.items()
        }
        self._omit_auth = not api_key and "Authorization" not in headers
        restrict_redirects = config.api_key_optional or bool(headers)
        http_client = None
        if restrict_redirects or not config.use_env_proxy:
            http_client = DefaultAsyncHttpxClient(
                follow_redirects=not restrict_redirects, trust_env=config.use_env_proxy,
            )
        self._client = AsyncOpenAI(
            base_url=config.base_url, api_key=api_key or "unused", max_retries=0,
            default_headers=headers, **({"http_client": http_client} if http_client is not None else {}),
        )

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await self._client.close()

    async def chat(
        self, messages: Sequence[Message], tools: Sequence[ToolSpec] | None = None,
    ) -> LLMResponse:
        payload = [_request_message(message) for message in messages]
        tool_payload: list[ChatCompletionToolParam] = [
            {"type": "function", "function": {
                "name": tool.name, "description": tool.description, "parameters": tool.json_schema,
            }}
            for tool in tools or ()
        ]
        for attempt in range(1, self._max_attempts + 1):
            try:
                completion = await self._client.chat.completions.create(
                    model=self._config.model, messages=payload,
                    temperature=self._config.temperature if self._config.temperature is not None else omit,
                    tools=tool_payload if tool_payload else omit,
                    extra_body=self._config.extra or None,
                    extra_headers={"Authorization": omit} if self._omit_auth else None,
                )
                break
            except APIStatusError as exc:
                if attempt == self._max_attempts or not (exc.status_code == 429 or 500 <= exc.status_code < 600):
                    raise
            except APIConnectionError:
                if attempt == self._max_attempts:
                    raise
            await sleep(2 ** (attempt - 1))

        choice = completion.choices[0]
        content = choice.message.content
        if content is not None and not isinstance(content, str):
            raise ValueError("LiteLLM returned invalid message content")
        calls = [
            ToolCall(call.id, call.function.name, _arguments(call.function.arguments))
            for call in choice.message.tool_calls or () if call.type == "function"
        ]
        usage = completion.usage
        return LLMResponse(
            Message("assistant", content, calls),
            Usage(usage.prompt_tokens or 0, usage.completion_tokens or 0) if usage else Usage(),
            choice.finish_reason,
        )
