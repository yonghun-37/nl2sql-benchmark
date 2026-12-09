import hashlib
import re

from nl2sql_bench.llm.base import LLMClient, Message
from nl2sql_bench.sql_extract import extract_sql
from nl2sql_bench.types import GenerationTrace, Prediction, Question


_PROMPT_FIELDS = re.compile(r"\{(question|schema|db_host|difficulty)\}")


class LLMOnlySystem:
    def __init__(self, name: str, llm: LLMClient, prompt: str, schema: str | None = None) -> None:
        self.name = name
        self.prompt_hash = hashlib.sha256(prompt.encode("utf-8")).hexdigest()
        self.schema_hash = hashlib.sha256(schema.encode("utf-8")).hexdigest() if schema is not None else None
        self._llm = llm
        self._prompt = prompt
        self._schema = schema or ""

    async def generate(self, item: Question, *, trace: GenerationTrace | None = None) -> Prediction:
        if trace is None:
            trace = GenerationTrace()
        values = {
            "question": item.question, "schema": self._schema,
            "db_host": item.db_host, "difficulty": item.difficulty,
        }
        prompt = _PROMPT_FIELDS.sub(lambda match: values[match[1]], self._prompt)
        messages = [Message("user", prompt)]
        trace.messages.extend(messages)
        trace.llm_calls += 1
        response = await self._llm.chat(messages)
        trace.messages.append(response.message)
        trace.usage = response.usage
        trace.raw_finish_reason = response.raw_finish_reason
        sql = extract_sql(response.message.content)
        return Prediction(sql, "ok" if sql else "no_sql")
