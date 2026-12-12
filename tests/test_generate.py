import asyncio
import hashlib
import json
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import fields
from pathlib import Path

import pytest

from nl2sql_bench.cli import main
from nl2sql_bench.config import Config, load_config, SystemConfig
from nl2sql_bench.types import ExecResult
from tests.fakes import FakeExecutor


_TOOL_ID = "tool/" + "한글" * 20


@pytest.fixture
def config_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    Path("golden.jsonl").write_text(
        "".join(json.dumps({
            "id": id_, "question": question, "gold_sql": "SELECT 100", "db_host": "example.test",
            "difficulty": difficulty, "extra_secret": "golden metadata",
        }) + "\n" for id_, question, difficulty in [
            ("good", "one", "easy"), ("blank", "none", "easy"), ("bad", "fail", "hard"),
            ("slow", "slow", "hard"), (_TOOL_ID, "tool", "hard"),
        ]), encoding="utf-8",
    )
    Path("prompt.md").write_text("Use {schema} for {db_host} ({difficulty}). Ask {question}.", encoding="utf-8")
    Path("schema.txt").write_text("sample(id UInt64)", encoding="utf-8")
    path = Path("config.yaml")
    path.write_text(
        "dataset: {path: golden.jsonl}\n"
        "clickhouse: {default: {password: synthetic-database-secret}}\n"
        "systems:\n"
        "  - name: sample\n"
        "    type: llm_only\n"
        "    llm:\n"
        "      provider: openai_compat\n"
        "      model: alias\n"
        "      base_url: https://proxy-user:synthetic-url-secret@proxy.example/v1?api_key=synthetic-query-secret\n"
        "      api_key: synthetic-proxy-secret\n"
        "      extra: {extra_body: {token: synthetic-extra-secret, note: synthetic-extra-secret}}\n"
        "    prompt: prompt.md\n"
        "    schema_file: schema.txt\n"
        "    item_timeout_s: 0.02\n"
        "concurrency: 2\n"
        "trace: {max_chars: 12}\n",
        encoding="utf-8",
    )
    return path


def test_generate_isolates_items_and_writes_redacted_traces(
    config_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from nl2sql_bench.llm.base import LLMResponse, Message, ToolCall, ToolSpec, Usage
    from nl2sql_bench.pipeline.generate import generate
    from nl2sql_bench.systems.base import NL2SQLSystem
    from nl2sql_bench.systems.llm_only import LLMOnlySystem
    from nl2sql_bench.types import GenerationTrace, Prediction, Question

    class FakeLLM:
        active = 0
        peak = 0

        async def chat(self, messages: Sequence[Message], tools: Sequence[ToolSpec] | None = None) -> LLMResponse:
            self.active += 1
            self.peak = max(self.peak, self.active)
            try:
                await asyncio.sleep(0)
                prompt = "\n".join(message.content or "" for message in messages)
                if "Ask slow." in prompt:
                    await asyncio.sleep(10)
                if "Ask fail." in prompt:
                    raise ValueError("proxy said synthetic-proxy-secret and synthetic-database-secret")
                text = " \n " if "Ask none." in prompt else "Some text\n```sql\nSELECT 1\n```"
                return LLMResponse(Message("assistant", text, [ToolCall("x", "lookup", {"token": "tool-secret"})]),
                                   Usage(8, 2), "stop")
            finally:
                self.active -= 1

    llm = FakeLLM()
    real_system = LLMOnlySystem("sample", llm, Path("prompt.md").read_text(), Path("schema.txt").read_text())

    class CheckedSystem:
        name = real_system.name
        prompt_hash = real_system.prompt_hash
        schema_hash = real_system.schema_hash

        async def generate(self, item: Question, *, trace: GenerationTrace | None = None) -> Prediction:
            assert {field.name for field in fields(item)} == {"question", "db_host", "difficulty"}
            assert not hasattr(item, "gold_sql")
            assert trace is not None
            prediction = await real_system.generate(item, trace=trace)
            if item.question == "tool":
                trace.messages.append(Message("tool", "synthetic-extra-secret: long tool result", tool_call_id="x"))
            return prediction

    @asynccontextmanager
    async def build(system: SystemConfig) -> AsyncIterator[NL2SQLSystem]:
        assert system.name == "sample"
        assert not hasattr(system, "clickhouse")
        yield CheckedSystem()

    monkeypatch.setattr("nl2sql_bench.pipeline.generate.build_system", build)
    run_dir = asyncio.run(generate(load_config(config_path), "sample", run_id="generated"))
    rows = _predictions(run_dir)
    assert llm.peak == 2
    assert {id_: row["status"] for id_, row in rows.items()} == {
        "good": "ok", "blank": "no_sql", "bad": "error", "slow": "timeout", _TOOL_ID: "ok",
    }
    assert rows["good"]["pred_sql"] == "SELECT 1"
    assert rows["good"]["llm_calls"] == 1
    assert rows["good"]["tool_calls"] == 0
    assert rows["good"]["input_tokens"] == 8
    assert rows["good"]["output_tokens"] == 2
    assert rows["bad"]["error"] == "proxy said *** and ***"
    assert rows["slow"]["latency_ms"] >= 10
    assert [json.loads((run_dir / row["trace_path"]).read_text())["status"] for row in rows.values()] == [
        row["status"] for row in rows.values()
    ]
    trace = json.loads((run_dir / rows["good"]["trace_path"]).read_text())
    assert trace["truncated"] is False
    assert trace["usage"] == {"input_tokens": 8, "output_tokens": 2}
    assert trace["messages"][1]["tool_calls"][0]["arguments"] == {"token": "***"}
    assert "sample(id UInt64) for example.test ({difficulty}). Ask one." in json.dumps(trace)
    tool_trace = json.loads((run_dir / rows[_TOOL_ID]["trace_path"]).read_text())
    assert tool_trace["truncated"] is True
    assert tool_trace["id"] == _TOOL_ID
    assert tool_trace["messages"][-1]["content"].startswith("***:")
    assert len(tool_trace["messages"][-1]["content"]) <= 12
    meta = json.loads((run_dir / "run_meta.json").read_text())
    assert meta["system_config"]["llm"]["api_key"] == "***"
    assert meta["prompt_hash"] == hashlib.sha256(Path("prompt.md").read_bytes()).hexdigest()
    assert meta["dataset_hash"] == hashlib.sha256(Path("golden.jsonl").read_bytes()).hexdigest()
    for artifact in run_dir.rglob("*.json*"):
        content = artifact.read_text()
        for secret in (
            "synthetic-proxy-secret", "synthetic-database-secret", "synthetic-extra-secret",
            "tool-secret", "synthetic-url-secret", "synthetic-query-secret", "proxy-user",
        ):
            assert secret not in content
        assert "SELECT 100" not in content


def test_run_resumes_partial_jsonl_and_scores_selected_items(
    config_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from nl2sql_bench.llm.base import LLMResponse, Message, ToolSpec
    from nl2sql_bench.llm.openai_compat import OpenAICompatClient

    prompts: list[str] = []

    async def chat(
        self: OpenAICompatClient, messages: Sequence[Message], tools: Sequence[ToolSpec] | None = None,
    ) -> LLMResponse:
        prompt = "\n".join(message.content or "" for message in messages)
        prompts.append(prompt)
        assert Path("runs/resume/run_meta.json").exists()
        return LLMResponse(Message("assistant", " SELECT 100 "))

    monkeypatch.setattr(OpenAICompatClient, "chat", chat)
    monkeypatch.setattr("nl2sql_bench.cli.ClickHouseExecutor", lambda config: FakeExecutor({
        "SELECT 100": ExecResult(True, ("answer",), ((100,),)),
    }))
    args = ["--config", str(config_path), "--system", "sample", "--run-id", "resume", "--difficulty", "easy",
            "--ids", "good, blank,bad"]
    assert main(["generate", *args, "--limit", "1"]) == 0
    path = Path("runs/resume/predictions.jsonl")
    committed = path.read_bytes()
    path.write_bytes(committed + b'{"id":')
    settings = Path("saved-settings.json")
    settings.write_text(json.dumps({"version": 1, "dataset": {
        "path": "golden.jsonl", "field_map": {"question": "question", "id": "id"},
    }}))
    assert main(["run", *args, "--resume", "--limit", "2", "--settings", str(settings)]) == 0
    assert len(prompts) == 2
    assert "Ask one." in prompts[0] and "Ask none." in prompts[1]
    assert path.read_bytes().startswith(committed)
    assert set(_predictions(path.parent)) == {"good", "blank"}
    summary = json.loads((path.parent / "summary.json").read_text())
    assert "synthetic-url-secret" not in json.dumps(summary)
    assert "synthetic-query-secret" not in json.dumps(summary)
    assert "synthetic-extra-secret" not in json.dumps(summary)
    assert summary["metrics"]["overall"]["ex"] == 1
    assert len((path.parent / "results.jsonl").read_text().splitlines()) == 2
    recorded = hashlib.sha256(Path("prompt.md").read_bytes()).hexdigest()
    Path("prompt.md").write_text("Edited after generation")
    evaluate_args = ["evaluate", "--config", str(config_path), "--run", str(path.parent)]
    assert main(evaluate_args) == 0
    assert json.loads((path.parent / "summary.json").read_text())["meta"]["prompt_hash"] == recorded
    configuration = config_path.read_text()
    config_path.write_text(configuration.replace("path: golden.jsonl", "path: golden.jsonl, field_map: {question: extra_secret}"))
    assert main(evaluate_args) == 1
    assert "Dataset field mapping differs" in capsys.readouterr().err
    config_path.write_text(configuration)
    dataset = Path("golden.jsonl")
    dataset.write_text(dataset.read_text().replace("SELECT 100", "SELECT 200"))
    assert main(evaluate_args) == 1
    assert "Golden dataset differs" in capsys.readouterr().err


def test_second_writer_cannot_resume_an_active_run(config_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from nl2sql_bench.llm.base import LLMResponse, Message, ToolSpec
    from nl2sql_bench.llm.openai_compat import OpenAICompatClient
    from nl2sql_bench.pipeline.generate import GenerationError, generate

    async def exercise(config: Config) -> Path:
        started = asyncio.Event()
        finish = asyncio.Event()

        async def chat(
            self: OpenAICompatClient, messages: Sequence[Message], tools: Sequence[ToolSpec] | None = None,
        ) -> LLMResponse:
            started.set()
            await finish.wait()
            return LLMResponse(Message("assistant", "SELECT 1"))

        config.systems[0].item_timeout_s = 5
        monkeypatch.setattr(OpenAICompatClient, "chat", chat)
        active = asyncio.create_task(generate(config, "sample", run_id="locked", limit=1))
        await asyncio.wait_for(started.wait(), timeout=1)
        try:
            with pytest.raises(GenerationError, match="active writer"):
                await generate(config, "sample", run_id="locked", resume=True, limit=1)
        finally:
            finish.set()
            await active
        return await generate(config, "sample", run_id="locked", resume=True, limit=2)

    run_dir = asyncio.run(exercise(load_config(config_path)))
    assert list(_predictions(run_dir)) == ["good", "blank"]
    assert len((run_dir / "predictions.jsonl").read_text().splitlines()) == 2


def _predictions(run_dir: Path) -> dict[str, dict[str, object]]:
    return {row["id"]: row for line in (run_dir / "predictions.jsonl").read_text().splitlines()
            if (row := json.loads(line))}
