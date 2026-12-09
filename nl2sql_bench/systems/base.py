from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Protocol

from nl2sql_bench.config import ConfigError, SystemConfig, require_resolved
from nl2sql_bench.llm.openai_compat import OpenAICompatClient
from nl2sql_bench.systems.llm_only import LLMOnlySystem
from nl2sql_bench.types import GenerationTrace, Prediction, Question


class NL2SQLSystem(Protocol):
    name: str
    prompt_hash: str
    schema_hash: str | None

    async def generate(self, item: Question, *, trace: GenerationTrace | None = None) -> Prediction: ...


@asynccontextmanager
async def build_system(config: SystemConfig) -> AsyncIterator[NL2SQLSystem]:
    """Open a configured generation system for one run."""
    require_resolved((config.type, config.llm.provider, config.prompt, config.schema_file))
    if config.type != "llm_only":
        raise ConfigError(f"Unsupported system type {config.type}")
    if config.llm.provider != "openai_compat":
        raise ConfigError(f"Unsupported LLM provider {config.llm.provider}")
    prompt = Path(config.prompt or "prompts/llm_only.md").read_bytes().decode("utf-8")
    schema = Path(config.schema_file).read_bytes().decode("utf-8") if config.schema_file else None
    async with OpenAICompatClient(config.llm) as llm:
        yield LLMOnlySystem(config.name, llm, prompt, schema)
