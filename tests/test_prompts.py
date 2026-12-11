import asyncio
import hashlib
import json
import stat
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from nl2sql_bench.cli import main
from nl2sql_bench.config import ConfigError, LLMConfig, SystemConfig, load_config
from nl2sql_bench.llm.base import LLMResponse, Message, ToolSpec, Usage
from nl2sql_bench.pipeline.generate import GenerationError, generate
from nl2sql_bench.systems.base import NL2SQLSystem, build_system
from nl2sql_bench.types import GoldenItem
from nl2sql_bench.web.app import create_app


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    Path("prompts").mkdir()
    Path("prompts/llm_only.md").write_text("Return raw SQL for {question}.", encoding="utf-8")
    Path("gold.jsonl").write_text(json.dumps({
        "id": "sample", "question": "How many synthetic orders were returned?",
        "gold_sql": "SELECT TOTAL FROM SYNTHETIC_TABLE", "db_host": "sample.test", "difficulty": "easy",
    }) + "\n")
    path = Path("config.yaml")
    path.write_text(
        "dataset: {path: gold.jsonl}\n"
        "systems:\n"
        "  - name: sample\n"
        "    type: llm_only\n"
        "    prompt: user:custom\n"
        "    llm: {provider: openai_compat, model: fake, base_url: 'https://example.test', api_key: synthetic-test-secret}\n"
    )
    return path


def test_prompt_library_api_versions_archive_and_purge(project: Path) -> None:
    headers = {"X-NLB": "1"}
    with TestClient(create_app(project), base_url="http://localhost", headers=headers) as client:
        assert client.get("/api/prompts").json()[0]["path"] == "prompts/llm_only.md"
        body = {"name": "Custom", "kind": "any", "text": "Return raw SQL."}
        created = client.post("/api/prompts", json=body)
        assert created.status_code == 201
        assert created.json()["id"] == "custom"
        assert created.json()["versions"][0]["sha256"] == hashlib.sha256(b"Return raw SQL.").hexdigest()
        path = Path(".nlb/prompts/custom.json")
        assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert client.put("/api/prompts/custom", json={
            **body, "text": "{gold_sql}",
        }).status_code == 400
        assert client.put("/api/prompts/custom", json={
            **body, "text": "Return raw SQL. How many synthetic orders were returned?", "note": "v2",
        }).json()["leakage_suspected"]
        assert client.get("/api/prompts", params={"path": "user:custom@1"}).json()["text"] == body["text"]
        assert client.get("/api/prompts", params={"path": "user:custom"}).json()["resolved_version"] == 2
        assert client.get("/api/prompts", params={"path": "user:missing"}).status_code == 400
        assert client.delete("/api/prompts/custom/purge?confirm=true").status_code == 400
        (Path("runs") / "sample").mkdir()
        meta = Path("runs/sample/run_meta.json")
        meta.write_text(json.dumps({"prompt": {"ref": "user:custom@1"}}))
        assert client.delete("/api/prompts/custom").status_code == 204
        archived = client.get("/api/prompts?include_archived=true").json()[-1]
        assert archived["archived"] and archived["run_count"] == 1
        assert len(client.get("/api/prompts").json()) == 1
        assert client.get("/api/prompts", params={"path": "user:custom@1"}).status_code == 200
        assert client.delete("/api/prompts/custom/purge?confirm=true").status_code == 400
        meta.unlink()
        assert client.delete("/api/prompts/custom/purge").status_code == 400
        assert client.delete("/api/prompts/custom/purge?confirm=true").status_code == 204
        assert not path.exists()


def test_prompt_lint_leakage_and_literal_braces() -> None:
    from nl2sql_bench.prompts import lint_prompt, render_prompt

    sql = "SELECT USER_IDENTIFIER, ORDER_TIMESTAMP, RETURN_REASON FROM SYNTHETIC_TABLE"
    item = GoldenItem(id="sample", db_host="sample.test", difficulty="easy", extra={},
                      question="How many synthetic orders were returned?", gold_sql=sql)
    template = 'Query {db_host} as of {reference_date}. {"example":{raw}}'
    assert render_prompt(template, "sample.test", "") == 'Query sample.test as of {reference_date}. {"example":{raw}}'
    assert render_prompt(template, "{reference_date}", "2025-12-31") == (
        'Query {reference_date} as of 2025-12-31. {"example":{raw}}'
    )
    warnings = lint_prompt(template + " {difficulty} {answer}", "llm_mcp", [item], "")
    assert {issue.code for issue in warnings} >= {"forbidden_variable", "unknown_variable", "reference_date", "submit_sql"}
    assert all(issue.severity == "error" for issue in warnings if issue.code == "forbidden_variable")
    for text in (item.question, sql.lower().replace(" ", " \n "), sql[7:47].lower()):
        assert any(issue.code == "golden_leakage" for issue in lint_prompt(text, "any", [item], ""))
    assert not any(issue.code == "golden_leakage" for issue in lint_prompt(sql[7:46], "any", [item], ""))


def test_generation_pins_template_and_resume_reuses_it(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from nl2sql_bench.prompts import PromptStore
    from nl2sql_bench.settings import SettingsStore

    settings = SettingsStore(".nlb/settings.json", project)
    library = PromptStore(settings.path.parent / "prompts")
    first = "Return raw SQL. {reference_date}\r\nSELECT TOTAL FROM SYNTHETIC_TABLE"
    library.save({"name": "Custom", "kind": "llm_only", "text": first})
    settings.update(lambda data: data["defaults"].update(reference_date="2025-12-31"))
    used: list[str] = []
    received: list[Message] = []

    class FakeLLM:
        async def chat(self, messages: Sequence[Message], tools: Sequence[ToolSpec] | None = None) -> LLMResponse:
            received.extend(messages)
            return LLMResponse(Message("assistant", "SELECT 1"), Usage(5, 2), "stop")

    @asynccontextmanager
    async def open_llm(config: LLMConfig) -> AsyncIterator[FakeLLM]:
        yield FakeLLM()

    @asynccontextmanager
    async def build(system: SystemConfig) -> AsyncIterator[NL2SQLSystem]:
        used.append(system.prompt or "")
        async with build_system(system) as solver:
            yield solver

    monkeypatch.setattr("nl2sql_bench.systems.base.OpenAICompatClient", open_llm)
    config = load_config(project)
    run = asyncio.run(generate(
        config, "sample", run_id="pinned", runs_dir="alternate", limit=0, system_factory=build, settings_store=settings,
    ))
    library.save({"name": "Renamed", "kind": "llm_only", "text": "Return raw SQL."}, "custom")
    settings.update(lambda data: data["defaults"].update(reference_date="2026-01-01"))
    asyncio.run(generate(
        config, "sample", run_id="pinned", runs_dir="alternate", resume=True, system_factory=build, settings_store=settings,
    ))
    assert used == ["user:custom@1", "user:custom@1"]
    assert [message.content for message in received] == [
        first.replace("{reference_date}", "2025-12-31"), "How many synthetic orders were returned?",
    ]
    assert (run / "prompt.md").read_bytes() == first.encode()
    raw = (run / "run_meta.json").read_text()
    meta = json.loads(raw)
    assert meta["prompt"] == {
        "ref": "user:custom@1", "resolved_version": 1, "sha256": hashlib.sha256(first.encode()).hexdigest(),
        "name": "Custom",
    }
    assert meta["prompt_hash"] == meta["prompt"]["sha256"]
    assert meta["reference_date"] == "2025-12-31"
    assert meta["prompt_leakage_suspected"] is True
    assert "synthetic-test-secret" not in raw
    with pytest.raises(ConfigError):
        library.resolve("user:custom@3")

    library.archive("custom")
    with pytest.raises(ConfigError, match="이 프롬프트를 사용한 실행"):
        library.purge("custom", [Path("runs")], confirmed=True)


def test_rejected_resume_keeps_original_prompt_metadata(project: Path) -> None:
    from nl2sql_bench.prompts import PromptStore
    from nl2sql_bench.settings import SettingsStore

    store = SettingsStore(".nlb/settings.json", project)
    library = PromptStore(store.path.parent / "prompts")
    library.save({"name": "Custom", "kind": "llm_only", "text": "Return raw SQL. SELECT unrelated_column FROM demo"})
    config = load_config(project)

    class Solver:
        schema_hash = None

    @asynccontextmanager
    async def build(system: SystemConfig) -> AsyncIterator[Solver]:
        yield Solver()

    async def run(resume: bool = False) -> Path:
        return await generate(
            config, "sample", run_id="resumed", limit=0, resume=resume, system_factory=build, settings_store=store,
        )

    directory = asyncio.run(run())
    meta_path = directory / "run_meta.json"
    original = meta_path.read_bytes()
    row = json.loads(Path("gold.jsonl").read_bytes())
    row["gold_sql"] = "SELECT unrelated_column FROM demo"
    Path("gold.jsonl").write_text(json.dumps(row) + "\n", encoding="utf-8")
    with pytest.raises(GenerationError, match="Run metadata differs"):
        asyncio.run(run(resume=True))
    assert meta_path.read_bytes() == original


def test_prompt_cli_round_trip(project: Path, capsys: pytest.CaptureFixture[str]) -> None:
    Path("custom.md").write_text("Return raw SQL.", encoding="utf-8")
    assert main(["prompts", "import", "custom.md", "--name", "My prompt", "--kind", "llm_only"]) == 0
    assert main(["prompts", "list"]) == 0
    assert "user:my-prompt" in capsys.readouterr().out
    assert main(["prompts", "show", "user:my-prompt@1"]) == 0
    assert capsys.readouterr().out == "Return raw SQL."
    assert main(["prompts", "export", "user:my-prompt", "-o", "export.md"]) == 0
    assert Path("export.md").read_bytes() == b"Return raw SQL."
    assert main(["prompts", "lint", "export.md", "--kind", "llm_only"]) == 0


def test_prompt_save_rejects_normalized_credentials(
    project: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SAMPLE_MCP_TOKEN", "Bearer SYNTHETIC CREDENTIAL")
    with TestClient(create_app(project), base_url="http://localhost", headers={"X-NLB": "1"}) as client:
        result = client.post("/api/settings/mcp", json={
            "name": "Catalog", "url": "https://example.test/mcp", "auth": "bearer", "token": "${SAMPLE_MCP_TOKEN}",
        })
        assert result.status_code == 201
        response = client.post("/api/prompts", json={
            "name": "SYNTHETICCREDENTIAL", "kind": "any", "text": "Return raw SQL.",
        })
        assert response.status_code == 400
        assert "SYNTHETICCREDENTIAL" not in response.text
        assert not list(Path(".nlb/prompts").glob("*.json"))
