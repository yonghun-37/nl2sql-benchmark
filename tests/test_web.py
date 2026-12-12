import asyncio
import hashlib
import json
import re
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, tzinfo
from io import BytesIO
from pathlib import Path
from threading import Event, Lock
from time import monotonic, sleep
from typing import Any
from zipfile import ZipFile

import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook

from nl2sql_bench.config import ClickHouseConfig, ConfigError, SystemConfig
from nl2sql_bench.llm.base import Message, ToolCall
from nl2sql_bench.mcp_client import MCPError
from nl2sql_bench.report.ledger import append_ledger
from nl2sql_bench.systems.base import NL2SQLSystem
from nl2sql_bench.types import ExecResult, GenerationTrace, Prediction, Question
from tests.fakes import FakeExecutor
from tests.test_report import write_run

_HEADERS = {"X-NLB": "1"}
_SECRET = "synthetic-web-proxy-secret"
_DATA = {"system": "sample", "run_id": "run+one"}


class Solver:
    name = "sample"
    prompt_hash = hashlib.sha256(b"Read the schema.").hexdigest()
    schema_hash = None

    def __init__(self) -> None:
        self.questions: list[str] = []
        self.hold = Event()

    @asynccontextmanager
    async def open(self, config: SystemConfig) -> AsyncIterator[NL2SQLSystem]:
        assert config.name == self.name
        yield self

    async def generate(self, item: Question, *, trace: GenerationTrace | None = None) -> Prediction:
        self.questions.append(item.question)
        while item.question == "second" and self.hold.is_set():
            await asyncio.sleep(0.005)
        if trace is not None:
            trace.messages.extend([
                Message("assistant", None, [ToolCall("tool1", "lookup", {"token": _SECRET, "table": "sample"})]),
                Message("tool", "result " + _SECRET + "a" * 1000, tool_call_id="tool1"),
            ])
        return Prediction("SELECT 1", "ok")


def executor(config: ClickHouseConfig) -> FakeExecutor:
    return FakeExecutor({"SELECT 1": ExecResult(True, ("value",), [(1,)])})


@pytest.fixture
def paths(tmp_path: Path) -> tuple[Path, Path]:
    prompt = tmp_path / "prompt.md"
    prompt.write_text("Read the schema.", encoding="utf-8")
    dataset = tmp_path / "golden.jsonl"
    dataset.write_text("".join(json.dumps({
        "id": id_, "question": question, "gold_sql": "SELECT 1", "db_host": "fixture.test",
        "difficulty": difficulty,
    }) + "\n" for id_, question, difficulty in [("q1", "first", "easy"), ("q/2", "second", "hard")]),
        encoding="utf-8")
    config = tmp_path / "config.yaml"
    config.write_text(
        f"dataset: {{path: {dataset}}}\n"
        "concurrency: 1\n"
        "systems:\n"
        "  - name: sample\n"
        "    type: llm_only\n"
        f"    llm: {{provider: openai_compat, model: fixture-alias, api_key: {_SECRET}}}\n"
        f"    prompt: {prompt}\n",
        encoding="utf-8",
    )
    runs = tmp_path / "runs"
    runs.mkdir()
    return config, runs


@pytest.fixture
def solver() -> Solver:
    return Solver()


@pytest.fixture
def client(paths: tuple[Path, Path], solver: Solver) -> Iterator[TestClient]:
    from nl2sql_bench.web.app import create_app

    with TestClient(create_app(*paths, system_factory=solver.open, executor_factory=executor),
                    base_url="http://localhost") as client:
        yield client


def post(client: TestClient, url: str, data: dict[str, Any] | None = None) -> dict[str, Any]:
    response = client.post(url, json=data, headers=_HEADERS)
    assert response.status_code == 202, response.text
    assert _SECRET not in response.text
    return response.json()


def await_state(client: TestClient, run_id: str, status: str) -> dict[str, Any]:
    deadline = monotonic() + 5
    while monotonic() < deadline:
        response = client.get(f"/api/runs/{run_id}")
        assert response.status_code == 200, response.text
        assert _SECRET not in response.text
        payload = response.json()
        if payload["job"]["job_status"] == status:
            return payload
        sleep(0.005)
    pytest.fail(f"Run {run_id} did not reach {status}: {payload}")


def events(client: TestClient, run_id: str) -> list[tuple[str, dict[str, Any]]]:
    with client.stream("GET", f"/api/runs/{run_id}/events") as response:
        response.read()
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        assert _SECRET not in response.text
        return [(kind.removeprefix("event: "), json.loads(data.removeprefix("data: ")))
                for block in response.text.strip().split("\n\n") if not block.startswith(":")
                for kind, data in [block.splitlines()]]


def test_serves_setup(client: TestClient, solver: Solver) -> None:
    response = client.get("/api/setup")
    assert response.status_code == 200
    assert _SECRET not in response.text
    assert response.json() == {
        "systems": [{"name": "sample", "type": "llm_only", "model": "fixture-alias",
                     "prompt_hash": solver.prompt_hash}],
        "ves": {"enabled": True, "repeats": 3},
        "missing": ["clickhouse"],
        "dataset": {"total": 2, "difficulty_order": ["easy", "hard"],
                    "by_difficulty": {"easy": 1, "hard": 1}, "by_db_host": {"fixture.test": 2}},
    }


def test_clickhouse_profiles_show_sources_and_keep_password_write_only(
    paths: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from nl2sql_bench.web.app import create_app

    config, runs = paths
    config.write_text(config.read_text() + "\nclickhouse:\n  hosts: {fixture.test: {port: 8443}}\n")
    monkeypatch.setenv("NLB_CH_TEST_PASSWORD", "synthetic-db-password")
    with TestClient(create_app(config, runs, settings_path=tmp_path / "settings.json"),
                    base_url="http://localhost") as client:
        url = "/api/settings/clickhouse"
        initial = client.get(url).json()
        assert initial["hosts"]["fixture.test"]["count"] == 2
        assert initial["hosts"]["fixture.test"]["values"]["port"] == 8443
        assert initial["hosts"]["fixture.test"]["sources"]["port"] == "YAML"
        assert initial["hosts"]["fixture.test"]["password_source"] == "기본값"
        assert "기본값(default/빈 비밀번호)" in initial["hosts"]["fixture.test"]["warning"]
        selection = client.post("/api/questions/resolve", headers=_HEADERS, json={"ids": ["q1"]}).json()
        assert "기본값(default/빈 비밀번호)" in selection["clickhouse_warnings"]["fixture.test"]
        saved = client.put(url, headers=_HEADERS, json={
            "values": {"port": 8124, "username": "reader", "password": "${NLB_CH_TEST_PASSWORD}"},
        })
        assert saved.status_code == 200
        assert "synthetic-db-password" not in saved.text and "NLB_CH_TEST_PASSWORD" not in saved.text
        host = saved.json()["hosts"]["fixture.test"]
        assert host["values"]["port"] == 8124
        assert host["sources"]["port"] == "설정"
        assert host["password_source"] == "설정"
        assert host["warning"] is None
        selection = client.post("/api/questions/resolve", headers=_HEADERS, json={"ids": ["q1"]}).json()
        assert selection["clickhouse_warnings"] == {}
        empty = client.put(url, headers=_HEADERS, json={
            "host": "fixture.test", "values": {"database": "warehouse", "password": ""},
        }).json()["hosts"]["fixture.test"]
        assert empty["password_override"] and not empty["password_set"]
        assert empty["values"]["database"] == "warehouse" and empty["sources"]["database"] == "설정"
        inherited = client.put(url, headers=_HEADERS, json={
            "host": "fixture.test", "values": {"password": None},
        }).json()["hosts"]["fixture.test"]
        assert inherited["password_set"] and not inherited["password_override"]


def test_serves_frontend_assets_locally(client: TestClient) -> None:
    index = client.get("/")
    assert index.status_code == 200
    assert index.headers["content-type"].startswith("text/html")
    styles = client.get("/static/app.css")
    assert styles.status_code == 200
    scripts = [
        client.get(f"/static/{name}.js")
        for name in ("app", "ui", "settings-view", "new-view", "question-picker")
    ]
    for asset in (index, styles, *scripts):
        assert asset.status_code == 200
        source = asset.text.replace("http://www.w3.org/2000/svg", "")
        source = source.replace('url.placeholder = "http://host:8585/mcp";', "")
        assert not re.search(r"https?://|(?<=['\"])//[\w.-]+", source, re.IGNORECASE)
    fonts = re.findall(r"url\(['\"]?(fonts/[^'\")]+\.woff2)", styles.text)
    assert len(set(fonts)) >= 5
    for font in set(fonts):
        response = client.get(f"/static/{font}")
        assert response.status_code == 200
        assert response.content.startswith(b"wOF2")


def test_run_streams_progress_and_writes_results(
    client: TestClient, paths: tuple[Path, Path],
) -> None:
    started = post(client, "/api/runs", _DATA)
    assert started == {"run_id": "run+one", "job_status": "queued"}
    frames = events(client, "run+one")
    assert frames[0][0] == "snapshot"
    snapshot = frames[0][1]
    progress = snapshot["progress"] + [data for kind, data in frames if kind == "progress"]
    assert [(item["phase"], item["id"], item["status"], item.get("ex"), item["done"], item["total"])
            for item in progress] == [
        ("generate", "q1", "ok", None, 1, 2), ("generate", "q/2", "ok", None, 2, 2),
        ("evaluate", "q1", "ok", True, 1, 2), ("evaluate", "q/2", "ok", True, 2, 2),
    ]
    assert frames[-1][1]["job_status"] == "done"
    assert events(client, "run+one")[0][1]["progress"] == progress
    payload = await_state(client, "run+one", "done")
    assert payload["summary"]["metrics"]["overall"]["ex"] == 1
    assert payload["run_meta"]["system_config"]["llm"]["api_key"] == "***"
    assert len((paths[1] / "run+one" / "results.jsonl").read_text().splitlines()) == 2
    item = client.get("/api/runs/run+one/items/q%2F2")
    assert item.status_code == 200
    assert _SECRET not in item.text
    assert item.json()["gold_exec"]["rows"] == 1
    assert item.json()["trace"]["tool_calls"] == [{
        "name": "lookup", "arguments": {"token": "***", "table": "sample"},
        "result": ("result ***" + "a" * 1000)[:500],
    }]
    runs = client.get("/api/runs")
    assert _SECRET not in runs.text
    assert runs.json()[0]["metrics"]["benchmark_index"] == 100
    assert runs.json()[0]["started_at"]


def test_queue_runs_in_order(client: TestClient, solver: Solver) -> None:
    solver.hold.set()
    try:
        post(client, "/api/runs", _DATA)
        await_state(client, "run+one", "running")
        for run_id in ("wait-a", "wait-b"):
            post(client, "/api/runs", {**_DATA, "run_id": run_id, "limit": 1})
            await_state(client, run_id, "queued")
        states = {row["run_id"]: row["job_status"] for row in client.get("/api/runs").json()}
        assert states == {"run+one": "running", "wait-a": "queued", "wait-b": "queued"}
    finally:
        solver.hold.clear()

    first = await_state(client, "run+one", "done")["job"]
    second = await_state(client, "wait-a", "done")["job"]
    third = await_state(client, "wait-b", "done")["job"]
    assert first["finished_at"] <= second["started_at"] < third["started_at"]


def test_queued_sheet_uses_the_run_filter(client: TestClient, solver: Solver) -> None:
    solver.hold.set()
    try:
        post(client, "/api/runs", _DATA)
        await_state(client, "run+one", "running")
        post(client, "/api/runs", {**_DATA, "run_id": "filtered", "difficulty": "hard"})
        payload = client.get("/api/runs/filtered?sheet=true").json()
        assert payload["model"] == "fixture-alias"
        assert payload["job"]["started_at"] is None
        assert payload["sheet"] == {
            "items": [{"id": "q/2", "difficulty": "hard"}],
            "difficulty_order": ["hard"], "has_predictions": False,
        }
        pending = client.get("/api/runs/filtered/items/q%2F2")
        assert pending.status_code == 200
        assert pending.json()["gold_sql"] == "SELECT 1"
        assert "pred_sql" not in pending.json()
    finally:
        solver.hold.clear()
    await_state(client, "filtered", "done")
    sheet = client.get("/api/runs/filtered?sheet=true").json()["sheet"]
    assert sheet["has_predictions"] is True
    assert sheet["items"] == [{
        "id": "q/2", "difficulty": "hard", "status": "ok", "ex": True, "mismatch_reason": None,
    }]


def test_comparison_detail_keeps_saved_results_during_reevaluation(
    client: TestClient, solver: Solver, paths: tuple[Path, Path],
) -> None:
    row = {
        "id": "q1", "question": "first", "difficulty": "easy", "db_host": "fixture.test",
        "gold_sql": "SELECT 1", "pred_sql": "SELECT 1", "ex": True, "valid_sql": True, "em_norm": True,
        "gold_exec": {"ok": True, "rows": 1}, "pred_exec": {"ok": True, "rows": 1}, "mismatch_reason": None,
    }
    run = write_run(paths[1] / "saved", [row], {"system": "sample"})
    (run / "predictions.jsonl").write_text(json.dumps({"id": "q1", "pred_sql": "SELECT 2", "status": "ok"}) + "\n")
    solver.hold.set()
    try:
        post(client, "/api/runs", _DATA)
        await_state(client, "run+one", "running")
        post(client, "/api/runs/saved/evaluate")
        comparison = client.get("/api/runs/saved/items/q1").json()
        assert comparison["pred_sql"] == "SELECT 1"
        assert comparison["pred_exec"]["rows"] == 1
        live = client.get("/api/runs/saved/items/q1?live=true").json()
        assert live["pred_sql"] == "SELECT 2"
        assert "pred_exec" not in live
    finally:
        solver.hold.clear()


def test_cancel_generation_keeps_predictions_for_resume(
    client: TestClient, paths: tuple[Path, Path], solver: Solver,
) -> None:
    predictions = paths[1] / "run+one" / "predictions.jsonl"
    solver.hold.set()
    try:
        post(client, "/api/runs", _DATA)
        deadline = monotonic() + 5
        while monotonic() < deadline and (not predictions.exists() or not predictions.stat().st_size):
            sleep(0.005)
        assert json.loads(predictions.read_text())["id"] == "q1"
        post(client, "/api/runs/run+one/cancel")
        await_state(client, "run+one", "cancelled")
        assert json.loads(predictions.read_text())["id"] == "q1"
    finally:
        solver.hold.clear()

    post(client, "/api/runs", {**_DATA, "resume": True})
    await_state(client, "run+one", "done")
    assert {"id": "q1", "status": "ok"} in events(client, "run+one")[0][1]["predictions"]
    assert solver.questions.count("first") == 1
    assert [json.loads(line)["id"] for line in predictions.read_text().splitlines()] == ["q1", "q/2"]


def test_cancel_evaluation_finishes_current_item_and_can_reevaluate(
    paths: tuple[Path, Path], solver: Solver,
) -> None:
    from nl2sql_bench.web.app import create_app

    started, release = Event(), Event()
    queries: list[str] = []

    class SlowExecutor(FakeExecutor):
        def execute(self, host: str, sql: str) -> ExecResult:
            queries.append(sql)
            started.set()
            assert release.wait(5)
            return super().execute(host, sql)

    def factory(config: ClickHouseConfig) -> SlowExecutor:
        return SlowExecutor({"SELECT 1": ExecResult(True, ("value",), [(1,)])})

    with TestClient(create_app(*paths, system_factory=solver.open, executor_factory=factory),
                    base_url="http://localhost") as client:
        post(client, "/api/runs", _DATA)
        try:
            assert started.wait(5)
            post(client, "/api/runs/run+one/cancel")
            await_state(client, "run+one", "running")
        finally:
            release.set()
        payload = await_state(client, "run+one", "cancelled")
        assert payload["summary"] is None
        assert len(queries) == 2
        post(client, "/api/runs/run+one/evaluate")
        payload = await_state(client, "run+one", "done")
        assert payload["summary"]["metrics"]["overall"]["ex"] == 1
        assert solver.questions == ["first", "second"]


def test_cancel_evaluation_drains_only_in_flight_scores(paths: tuple[Path, Path]) -> None:
    from nl2sql_bench.web.app import create_app

    config, runs = paths
    config.write_text(config.read_text().replace("concurrency: 1", "concurrency: 2"))
    (config.parent / "golden.jsonl").write_text("".join(json.dumps({
        "id": f"q{i}", "question": f"question {i}", "gold_sql": f"SELECT {i}", "db_host": "fixture.test",
        "difficulty": "easy",
    }) + "\n" for i in range(1, 5)))
    run = runs / "parallel"
    run.mkdir()
    (run / "predictions.jsonl").write_text("".join(json.dumps({
        "id": f"q{i}", "pred_sql": f"SELECT {i}",
    }) + "\n" for i in range(1, 5)))

    two_scores_started, release = Event(), Event()
    lock = Lock()
    queries: set[str] = set()

    class BlockingExecutor:
        def execute(self, host: str, sql: str) -> ExecResult:
            with lock:
                queries.add(sql)
                if len(queries) >= 2:
                    two_scores_started.set()
            assert release.wait(10)
            return ExecResult(True, ("value",), [(1,)])

    def factory(config: ClickHouseConfig) -> BlockingExecutor:
        return BlockingExecutor()

    with TestClient(create_app(*paths, executor_factory=factory), base_url="http://localhost") as client:
        post(client, "/api/runs/parallel/evaluate")
        try:
            assert two_scores_started.wait(5)
            post(client, "/api/runs/parallel/cancel")
            await_state(client, "parallel", "running")
        finally:
            release.set()
        assert await_state(client, "parallel", "cancelled")["summary"] is None
        progress = events(client, "parallel")[0][1]["progress"]
        assert queries == {"SELECT 1", "SELECT 2"}
        assert {update["id"] for update in progress} == {"q1", "q2"}
        assert [(update["done"], update["total"]) for update in progress] == [(1, 4), (2, 4)]
        assert not (run / "results.jsonl").exists()


def test_restart_marks_stale_jobs_interrupted(paths: tuple[Path, Path]) -> None:
    from nl2sql_bench.web.app import create_app

    for run_id, status in [("active", "running"), ("waiting", "queued")]:
        run = paths[1] / run_id
        run.mkdir()
        (run / "job.json").write_text(json.dumps({"job_status": status, "run_id": run_id, "system": "sample"}))

    broken = paths[1] / "broken"
    broken.mkdir()
    (broken / "job.json").write_text("{")

    with TestClient(create_app(*paths), base_url="http://localhost") as restarted:
        for run_id in ("active", "waiting"):
            assert await_state(restarted, run_id, "interrupted")["job"]["finished_at"]
            assert json.loads((paths[1] / run_id / "job.json").read_text())["job_status"] == "interrupted"
        assert len(restarted.get("/api/runs").json()) == 2


def test_post_requires_both_headers(client: TestClient) -> None:
    for route in ("/api/runs", "/api/runs/x/cancel", "/api/runs/x/evaluate"):
        for headers in ({}, {"X-NLB": "0"}, {**_HEADERS, "Host": "other.test"},
                        {**_HEADERS, "Host": "localhost.other.test"}):
            assert client.post(route, headers=headers).status_code == 403
    assert client.post("/api/runs", json=_DATA,
                       headers={**_HEADERS, "Host": "127.0.0.1:8765"}).status_code == 202


def test_delete_moves_run_and_hides_it_from_web_views(client: TestClient, paths: tuple[Path, Path]) -> None:
    runs = paths[1]
    post(client, "/api/runs", _DATA)
    await_state(client, "run+one", "done")
    run = runs / "run+one"
    inode = run.stat().st_ino
    summary = (run / "summary.json").read_bytes()
    write_run(runs / "imported", [], {"run_id": "original-id", "system": "sample"})
    write_run(runs / ".trash", [], {"run_id": ".trash", "system": "sample"})
    ledger = runs / "ledger.jsonl"
    append_ledger(ledger, {"run_id": ".trash", "run_dir": ".trash"})
    append_ledger(ledger, {"run_id": "original-id", "run_dir": "imported", "finished_at": "2025-01-01",
                           "snapshot_id": "old"})
    original_ledger = ledger.read_bytes()
    url = "/api/runs/run+one"
    assert {row["run_id"] for row in client.get("/api/runs").json()} == {"run+one", "imported"}
    assert client.delete(url, headers=_HEADERS).status_code == 204

    assert not run.exists()
    archived, = (runs / ".trash").glob("run+one-*")
    assert re.fullmatch(r"run\+one-\d{8}-\d{6}", archived.name)
    assert archived.stat().st_ino == inode
    assert (archived / "summary.json").read_bytes() == summary
    assert client.get(url).status_code == 404
    assert client.delete(url, headers=_HEADERS).status_code == 404
    assert client.delete("/api/runs/.trash", headers=_HEADERS).status_code == 404
    assert [row["run_id"] for row in client.get("/api/runs").json()] == ["imported"]
    rows = client.get("/api/ledger").json()
    assert [row["run_id"] for row in rows] == ["original-id"]
    assert rows[0]["different_snapshot"] is False
    assert ledger.read_bytes() == original_ledger

    response = client.get("/api/compare", params={"runs": "run+one,imported,.trash"})
    assert response.status_code == 200
    assert [row["run_id"] for row in response.json()["leaderboard"]] == ["imported"]
    response = client.get("/api/compare", params={"runs": "run+one,.trash"})
    assert response.status_code == 200
    assert response.json()["leaderboard"] == []

    archived.rename(run)
    assert client.get(url).status_code == 200
    assert [row["run_id"] for row in client.get("/api/ledger").json()] == ["run+one", "original-id"]


def test_delete_rejects_queued_and_running_jobs(client: TestClient, solver: Solver) -> None:
    solver.hold.set()
    try:
        post(client, "/api/runs", _DATA)
        await_state(client, "run+one", "running")
        post(client, "/api/runs", {**_DATA, "run_id": "waiting"})
        await_state(client, "waiting", "queued")
        for run_id in ("run+one", "waiting"):
            assert client.delete(f"/api/runs/{run_id}", headers=_HEADERS).status_code == 409
    finally:
        solver.hold.clear()


def test_delete_preserves_an_existing_trash_destination(
    client: TestClient, paths: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FixedClock(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> datetime:
            return datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC).astimezone(tz)

    monkeypatch.setattr("nl2sql_bench.web.storage.datetime", FixedClock)
    trash = paths[1] / ".trash"
    previous = trash / "saved-20260102-030405"
    previous.mkdir(parents=True)
    run = write_run(paths[1] / "saved", [], {"system": "sample"})
    inode = run.stat().st_ino
    assert client.delete("/api/runs/saved", headers=_HEADERS).status_code == 204
    assert list(previous.iterdir()) == []
    assert (trash / "saved-20260102-030406").stat().st_ino == inode


def test_delete_requires_local_mutation_headers(client: TestClient, paths: tuple[Path, Path]) -> None:
    run = write_run(paths[1] / "saved", [], {"system": "sample"})
    url = "/api/runs/saved"
    assert client.delete(url).status_code == 403
    assert client.delete(url, headers={**_HEADERS, "Host": "other.test"}).status_code == 403
    assert run.is_dir()
    assert not (paths[1] / ".trash").exists()


def test_delete_rejects_invalid_paths(client: TestClient, paths: tuple[Path, Path]) -> None:
    runs = paths[1]
    outside = paths[0].parent / "outside"
    outside.mkdir()
    (runs / "linked").symlink_to(outside, target_is_directory=True)
    for endpoint in ("%2e%2e", "%2e%2e%2Foutside", "a%5Cb", "linked"):
        assert client.delete(f"/api/runs/{endpoint}", headers=_HEADERS).status_code == 404

    run = write_run(runs / "saved", [], {"system": "sample"})
    (runs / ".trash").symlink_to(outside, target_is_directory=True)
    assert client.delete("/api/runs/saved", headers=_HEADERS).status_code == 400
    assert run.is_dir()
    assert list(outside.iterdir()) == []


def test_paths_reject_traversal_and_outside_symlinks(client: TestClient, paths: tuple[Path, Path]) -> None:
    outside = paths[1].parent / "outside"
    outside.mkdir()
    (paths[1] / "linked").symlink_to(outside, target_is_directory=True)
    for run_id in ("../outside", ".", "..", "a/b", "a\\b", "linked"):
        response = client.post("/api/runs", headers=_HEADERS, json={**_DATA, "run_id": run_id})
        assert response.status_code == 400
    for url in ("/api/runs/%2e%2e", "/api/runs/a%5Cb", "/api/runs/linked", "/api/runs/%2e%2e%2Foutside"):
        assert client.get(url).status_code in (400, 404)
    for url in ("/api/compare", "/api/export"):
        assert client.get(url, params={"runs": "linked", "format": "xlsx"}).status_code == 400
    assert list(outside.iterdir()) == []


def test_item_query_supports_question_ids_that_normalize_as_path_segments(
    client: TestClient, paths: tuple[Path, Path],
) -> None:
    rows = [{
        "id": qid, "question": f"question {qid}", "difficulty": "easy", "db_host": "fixture.test",
        "ex": True, "valid_sql": True, "em_norm": True, "mismatch_reason": None,
    } for qid in (".", "..")]
    write_run(paths[1] / "dot-items", rows, {"system": "sample"})
    for qid in (".", ".."):
        response = client.get("/api/runs/dot-items/items", params={"qid": qid})
        assert response.status_code == 200
        assert response.json()["question"] == f"question {qid}"


@pytest.mark.parametrize(("exception", "reason"), [
    (ConfigError, "Missing environment variable DEMO_API_KEY"),
    (MCPError, "서버에 연결할 수 없습니다."),
])
def test_failed_job_and_invalid_requests_do_not_expose_secrets(
    paths: tuple[Path, Path], exception: type[ValueError], reason: str,
) -> None:
    from nl2sql_bench.web.app import create_app

    @asynccontextmanager
    async def broken(config: SystemConfig) -> AsyncIterator[NL2SQLSystem]:
        if config.llm.api_key == _SECRET:
            raise exception(f"{reason} (fixture secret: {_SECRET})")
        yield Solver()

    with TestClient(create_app(*paths, system_factory=broken), base_url="http://localhost") as client:
        response = client.post("/api/runs", headers=_HEADERS, json={**_DATA, "limit": {"input": _SECRET}})
        assert response.status_code == 422 and _SECRET not in response.text
        post(client, "/api/runs", _DATA)
        assert reason in await_state(client, "run+one", "failed")["job"]["error"]
        for url in ("/api/setup", "/api/runs", "/api/runs/run+one", "/api/runs/run+one/events"):
            assert _SECRET not in client.get(url).text
    assert _SECRET not in (paths[1] / "run+one" / "job.json").read_text()


def test_compare_and_downloads_use_existing_run_files(client: TestClient, paths: tuple[Path, Path]) -> None:
    row = {"id": "q1", "question": "first", "difficulty": "easy", "db_host": "fixture.test",
           "gold_sql": "SELECT 1", "pred_sql": "SELECT 1", "ex": True, "valid_sql": True,
           "em_norm": True, "mismatch_reason": None}
    first = write_run(paths[1] / "first", [row],
                      {"run_id": "different-id", "system": "sample",
                       "config": {"password": "legacy-private"}},
                      {"note": "legacy-private"})
    write_run(paths[1] / "token", [{**row, "ex": False, "mismatch_reason": "values"}],
              {"run_id": "second", "system": "other"})
    response = client.get("/api/compare", params={"runs": "first,token"})
    assert response.status_code == 200
    data = response.json()
    assert {run["run_id"]: run["overall"]["ex"] for run in data["leaderboard"]} == {"first": 1, "token": 0}
    assert data["difficulties"] == ["easy"]
    assert data["mismatch_reasons"]["token"] == {"values": 1}
    assert data["matrix"][0]["cells"]["first"]["ex"] is True
    assert data["matrix"][0]["cells"]["token"]["ex"] is False
    assert "legacy-private" not in client.get("/api/runs/first").text

    with ZipFile(BytesIO(client.get("/api/export?runs=first,token&format=csv").content)) as files:
        assert files.namelist() == ["benchmark_results.csv", "benchmark_summary.csv"]
        assert b"SELECT 1" in files.read("benchmark_results.csv")
    response = client.get("/api/export?runs=first,token&format=xlsx")
    assert 'filename="benchmark.xlsx"' in response.headers["content-disposition"]
    workbook = load_workbook(BytesIO(response.content), read_only=True)
    try:
        assert workbook.sheetnames == ["summary", "by_difficulty", "results", "wide"]
    finally:
        workbook.close()

    (first / "results.jsonl").unlink()
    (first / "results.jsonl").symlink_to(paths[0])
    assert client.get("/api/runs/first/items/q1").status_code == 400


def test_run_detail_uses_the_recorded_model(client: TestClient, paths: tuple[Path, Path]) -> None:
    write_run(paths[1] / "recorded", [], {"system": "sample", "model": "previous-alias"})
    write_run(paths[1] / "unknown", [], {"system": "sample"})

    assert client.get("/api/runs/recorded?sheet=true").json()["model"] == "previous-alias"
    assert client.get("/api/runs/unknown?sheet=true").json()["model"] is None


def test_setup_masks_configured_credentials_used_in_labels(client: TestClient, paths: tuple[Path, Path]) -> None:
    dataset = paths[0].parent / "golden.jsonl"
    dataset.write_text(dataset.read_text().replace("fixture.test", f"host-{_SECRET}").replace('"hard"', '"token"'))
    response = client.get("/api/setup")
    assert response.status_code == 200
    assert _SECRET not in response.text
    assert response.json()["dataset"]["by_difficulty"]["token"] == 1
    assert response.json()["dataset"]["by_db_host"] == {"host-***": 2}


@pytest.mark.parametrize("in_run", [False, True])
def test_evaluate_imported_predictions_preserves_system_and_limits_prompt_lookup(
    client: TestClient, paths: tuple[Path, Path], in_run: bool,
) -> None:
    run = paths[1] / "imported"
    run.mkdir()
    path = (run if in_run else paths[1].parent) / "imported-prompt.md"
    path.write_bytes(b"synthetic imported prompt")
    (run / "predictions.jsonl").write_text(json.dumps({
        "id": "q1", "pred_sql": "SELECT 1", "system": "imported-system", "prompt_path": str(path),
    }) + "\n")
    post(client, "/api/runs/imported/evaluate")
    payload = await_state(client, "imported", "done")
    assert payload["job"]["system"] == "imported-system"
    expected = hashlib.sha256(b"synthetic imported prompt").hexdigest() if in_run else None
    assert payload["summary"]["meta"]["prompt_hash"] == expected


def test_gold_snapshot_queues_with_runs_and_streams_progress(
    paths: tuple[Path, Path], solver: Solver, tmp_path: Path,
) -> None:
    from nl2sql_bench.web.app import create_app

    solver.hold.set()
    app = create_app(
        *paths, system_factory=solver.open, executor_factory=executor,
        settings_path=tmp_path / "settings.json", snapshots_dir=tmp_path / "gold_snapshots",
    )
    with TestClient(app, base_url="http://localhost") as client:
        assert client.get("/api/gold").json()["snapshot"] is None
        assert client.post("/api/gold/snapshot").status_code == 403
        post(client, "/api/runs", _DATA)
        await_state(client, "run+one", "running")
        snapshot_job = post(client, "/api/gold/snapshot")
        assert snapshot_job["job_status"] == "queued"
        assert client.post("/api/gold/snapshot", headers=_HEADERS).status_code == 409
        solver.hold.clear()
        with client.stream("GET", f"/api/gold/events/{snapshot_job['job_id']}") as response:
            assert response.status_code == 200
            stream = response.read().decode()
            assert '"phase": "snapshot"' in stream and '"done": 2' in stream
            assert '"job_status": "done"' in stream

        status = client.get("/api/gold").json()
        assert status["snapshot"]["item_count"] == 2
        assert status["covered_ids"] == ["q1", "q/2"]
        assert "rows" not in status["snapshot"]
        verify = client.post("/api/gold/verify", headers=_HEADERS)
        assert verify.status_code == 200 and verify.json()["changed"] == []
        post(client, "/api/runs", {"system": "sample", "run_id": "with-snapshot"})
        await_state(client, "with-snapshot", "done")
        detail = client.get("/api/runs/with-snapshot/items/q1").json()
        assert detail["gold_from"] == "snapshot"
        assert detail["gold_preview"]["rows"] == [["1"]]
        comparison = client.get("/api/compare", params={"runs": "run+one,with-snapshot"}).json()
        assert comparison["snapshot_mismatch"] is True

        for include in ("false", "true"):
            response = client.get("/api/export", params={
                "runs": "with-snapshot", "format": "csv", "include_previews": include,
            })
            assert response.status_code == 200
            with ZipFile(BytesIO(response.content)) as archive:
                assert (b"gold_preview.rows" in archive.read("benchmark_results.csv")) == (include == "true")


def test_reports_and_ledger_are_available_after_web_evaluation(
    client: TestClient, paths: tuple[Path, Path],
) -> None:
    post(client, "/api/runs", {**_DATA, "ves_enabled": False})
    result = await_state(client, "run+one", "done")
    assert "r_ves" not in result["summary"]["metrics"]["overall"]
    assert result["reports"] == {"html": True, "markdown": True}
    assert "Benchmark Index" in client.get("/api/runs/run+one/report.html").text
    markdown = client.get("/api/runs/run+one/report.md")
    assert markdown.headers["content-type"].startswith("text/plain")
    assert "| R-VES | – |" in markdown.text
    post(client, "/api/runs/run+one/evaluate")
    result = await_state(client, "run+one", "done")
    assert "r_ves" not in result["summary"]["metrics"]["overall"]
    rows = client.get("/api/ledger").json()
    assert len(rows) == 1 and rows[0]["run_id"] == "run+one" and rows[0]["reeval"]

    runs = paths[1]
    outside = runs.parent / "outside.html"
    outside.write_text("sensitive fixture")
    (runs / "run+one" / "report.html").unlink()
    (runs / "run+one" / "report.html").symlink_to(outside)
    assert client.get("/api/runs/run+one/report.html").status_code == 400
    assert client.get("/api/runs/%2e%2e/report.html").status_code in {400, 404}
    assert client.get("/api/runs/run+one/%2e%2e%2foutside.html").status_code in {400, 404}


def test_report_failure_on_reevaluation_hides_stale_report_links(
    client: TestClient, paths: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    post(client, "/api/runs", _DATA)
    await_state(client, "run+one", "done")
    assert client.get("/api/runs/run+one/report.md").status_code == 200

    def fail(*args: object, **kwargs: object) -> None:
        raise OSError("synthetic failure")

    monkeypatch.setattr("nl2sql_bench.pipeline.evaluate.build_run_reports", fail)
    post(client, "/api/runs/run+one/evaluate")
    payload = await_state(client, "run+one", "done")
    assert payload["summary"]["report_warning"]
    assert payload["reports"] == {"html": False, "markdown": False}
    assert client.get("/api/runs/run+one/report.md").status_code == 404

    from nl2sql_bench.cli import main
    assert main(["report-run", str(paths[1] / "run+one")]) == 0
    assert client.get("/api/runs/run+one/report.md").status_code == 200
