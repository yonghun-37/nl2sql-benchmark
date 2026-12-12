import hashlib

from nl2sql_bench.executor.solver_sql import SolverSQL
from nl2sql_bench.llm.base import LLMClient, Message
from nl2sql_bench.prompts import render_prompt
from nl2sql_bench.sql_extract import extract_sql
from nl2sql_bench.systems.tool_loop import EXEC_INSTRUCTIONS, run_tool_loop
from nl2sql_bench.types import GenerationTrace, Prediction, Question


class LLMOnlySystem:
    def __init__(
        self, name: str, llm: LLMClient, prompt: str, schema: str | None = None, *,
        reference_date: str = "", custom: bool = False, solver: SolverSQL | None = None, max_steps: int = 15,
    ) -> None:
        self.name = name
        self.prompt_hash = hashlib.sha256(prompt.encode("utf-8")).hexdigest()
        self.schema_hash = hashlib.sha256(schema.encode("utf-8")).hexdigest() if schema is not None else None
        self._llm = llm
        self._prompt = prompt
        self._schema = schema or ""
        self._reference_date = reference_date
        self._custom = custom
        self.solver = solver
        self._max_steps = max_steps

    async def generate(self, item: Question, *, trace: GenerationTrace | None = None) -> Prediction:
        if trace is None:
            trace = GenerationTrace()
        prompt = render_prompt(
            self._prompt, item.db_host, self._reference_date, question=item.question, schema=self._schema,
        )
        if self._custom and "{schema}" not in self._prompt and self._schema:
            prompt += f"\n\nSchema:\n{self._schema}"
        messages = [Message("user", prompt)]
        if self._custom and "{question}" not in self._prompt:
            messages.append(Message("user", item.question))
        if self.solver is not None:
            return await run_tool_loop(
                self._llm, [Message("system", EXEC_INSTRUCTIONS), *messages], (), trace, max_steps=self._max_steps,
                host=item.db_host, solver=self.solver, fenced_only=False,
            )
        trace.messages.extend(messages)
        trace.llm_calls += 1
        response = await self._llm.chat(messages)
        trace.messages.append(response.message)
        trace.usage = response.usage
        trace.raw_finish_reason = response.raw_finish_reason
        sql = extract_sql(response.message.content)
        return Prediction(sql, "ok" if sql else "no_sql")
