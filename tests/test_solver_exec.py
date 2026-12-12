import asyncio
import json
from collections.abc import Sequence
from contextlib import closing
from pathlib import Path
from threading import Event
from typing import Any

import pytest
from clickhouse_connect.driver.query import QueryResult
from fastapi.testclient import TestClient

from nl2sql_bench.config import LLMConfig
from nl2sql_bench.executor.guard import SQLGuardError
from nl2sql_bench.llm.base import LLMResponse, Message, ToolCall, ToolSpec
from nl2sql_bench.types import ExecResult, GenerationTrace, Question
from nl2sql_bench.web.app import create_app
from tests.test_web import await_state, paths  # pytest fixture


@pytest.mark.parametrize(("sql", "allowed"), [
    ("SELECT 1", True),
    ("  /* leading */ sElEcT x FROM db.t; -- trailing", True),
    ("WITH x AS (SELECT 1 AS n) SELECT n FROM x", True),
    ("SELECT * FROM numbers(4)", True),
    ("SELECT * FROM NuMbErS(4) n JOIN values('id UInt64', 1) v ON n.number = v.id", True),
    ("SELECT 'DELETE ; SETTINGS readonly=0' AS text", True),
    ("SELECT `settings` FROM t", True),
    ("EXPLAIN SELECT count() FROM t", True),
    ("DESCRIBE TABLE db.`test.table`", True),
    ("DESC db.t", True),
    ("SHOW TABLES", True),
    ("SHOW TABLES FROM db LIKE 'demo%'", True),
    ("SHOW TABLES FROM db NOT LIKE 'demo%' LIMIT 2", True),
    ("SHOW CREATE TABLE db.`test.table`", True),
    ("SELECT * FROM t UNION ALL SELECT * FROM t", True),
    ("SELECT * FROM t ARRAY JOIN a", True),
    ("SELECT * FROM (SELECT 1)", True),
    ("SELECT * FROM t AS a(c)", True),
    ("", False),
    ("SELECT FROM", False),
    ("SELECT 1; SELECT 2", False),
    ("SELECT 1; /* hidden */ DROP TABLE t", False),
    ("SELECT count() FROM t SETTINGS readonly=0", False),
    ("SELECT * FROM (SELECT 1 SeTTings readonly=0)", False),
    ("SELECT * FROM t INTO /* comment */ OUTFILE 'foo'", False),
    ("SELECT 1 FORMAT JSON", False),
    ("WITH x AS (DELETE FROM t WHERE x=1) SELECT 1", False),
    ("WITH x AS (INSERT INTO t SELECT 1) SELECT 1", False),
    ("WITH x AS (UPDATE t SET x=1) SELECT 1", False),
    ("ALTER TABLE t DELETE WHERE 1", False),
    ("CREATE TABLE t (a Int32) ENGINE = Memory", False),
    ("RENAME TABLE t TO y", False),
    ("OPTIMIZE TABLE t", False),
    ("SYSTEM FLUSH LOGS", False),
    ("KILL QUERY WHERE 1", False),
    ("GRANT ALL ON *.* TO demo", False),
    ("REVOKE SELECT ON t FROM demo", False),
    ("ATTACH TABLE t", False),
    ("DETACH TABLE t", False),
    ("TRUNCATE TABLE t", False),
    ("SET readonly=0", False),
    ("USE system", False),
    ("SHOW GRANTS", False),
    ("SHOW CREATE VIEW t", False),
    ("EXPLAIN INSERT INTO t SELECT 1", False),
    ("EXPLAIN SELECT * FROM url('example.invalid')", False),
    ("DESCRIBE TABLE file('demo')", False),
    ("SHOW CREATE TABLE file('demo')", False),
    ("SELECT * FROM (SELECT * FROM s3('demo'))", False),
    ("SELECT * FROM t JOIN remoteSecure('demo') ON 1=1", False),
    ("SELECT * FROM dictionary('demo')", False),
    ("SELECT * FROM `url`('demo')", False),
    ("SELECT * FROM foo('demo')", False),
    ("SELECT * FROM numbers(4) n JOIN numbers_mt(2) m ON 1=1", False),
    ("SELECT * FROM db.numbers(3)", False),
    ("SELECT * FROM system.query_log", True),
])
def test_solver_statement_policy(sql: str, allowed: bool) -> None:
    from nl2sql_bench.executor.solver_policy import prepare_solver_sql

    if allowed:
        assert prepare_solver_sql(sql)
    else:
        with pytest.raises(SQLGuardError):
            prepare_solver_sql(sql)


def test_run_sql_loop_restricts_host_budget_and_preview() -> None:
    from nl2sql_bench.executor.solver_sql import ExecLimits, SolverSQL
    from nl2sql_bench.systems.llm_only import LLMOnlySystem

    class Executor:
        def __init__(self) -> None:
            self.calls: list[tuple[str, str]] = []

        def execute(self, host: str, sql: str) -> ExecResult:
            self.calls.append((host, sql))
            if sql == "SELECT 2":
                return ExecResult(False, error_category="syntax", error="synthetic error\ninternal details")
            return ExecResult(True, ["text"] * 30, [["a" * 250] * 30, ["omitted"] * 30],
                              column_types=["String"] * 30, ms=4)

    class LLM:
        async def chat(self, messages: Sequence[Message], tools: Sequence[ToolSpec]) -> LLMResponse:
            assert [tool.name for tool in tools] == ["run_sql", "submit_sql"]
            step = sum(message.role == "tool" for message in messages)
            args = [
                {"sql": "SELECT 1", "db_host": "other.test"}, {"sql": "DROP TABLE demo"},
                {"sql": "SELECT 1"}, {"sql": "SELECT 2", "db_host": "demo.test"}, {"sql": "SELECT 3"}, {"sql": "SELECT 1"},
            ][step]
            tool = "submit_sql" if step == 5 else "run_sql"
            return LLMResponse(Message("assistant", None, [ToolCall(str(step), tool, args)]))

    executor = Executor()
    with closing(SolverSQL(executor, ExecLimits(max_sql_calls=2, preview_rows=1))) as solver:
        system = LLMOnlySystem("demo", LLM(), "{question}", solver=solver, max_steps=6)
        trace = GenerationTrace()
        prediction = asyncio.run(system.generate(Question("question", "demo.test", "easy"), trace=trace))
    assert prediction.pred_sql == "SELECT 1"
    assert executor.calls == [("demo.test", "SELECT 1"), ("demo.test", "SELECT 2")]
    assert trace.tool_calls_by_name == {"run_sql": 5, "submit_sql": 1}
    assert [entry.status for entry in trace.run_sql] == ["policy_block", "policy_block", "ok", "error", "budget"]
    preview = [msg.content for msg in trace.messages if msg.role == "tool"]
    assert preview[0].startswith("정책 차단:") and "호스트" in preview[0]
    assert preview[1].startswith("정책 차단:")
    assert len(preview[2]) <= 4000 and "총 2행" in preview[2] and "String" in preview[2]
    payload = json.loads(preview[2])
    assert payload["rows"][0][0] == "a" * 199 + "…" and trace.run_sql[2].preview_truncated
    assert "a" * 201 not in preview[2] and "omitted" not in preview[2]
    assert "syntax" in preview[3] and "synthetic error" in preview[3] and "internal details" not in preview[3]
    assert "실행 횟수 한도에 도달했습니다." in preview[4]


def test_mcp_exec_loop_counts_batched_requests_against_max_steps() -> None:
    from nl2sql_bench.executor.solver_sql import ExecLimits, SolverSQL
    from nl2sql_bench.systems.llm_mcp import LLMMCPSystem

    class LLM:
        async def chat(self, messages: Sequence[Message], tools: Sequence[ToolSpec]) -> LLMResponse:
            assert [tool.name for tool in tools] == ["lookup", "run_sql", "submit_sql"]
            assert "built-in run_sql" in messages[0].content
            return LLMResponse(Message("assistant", None, [
                ToolCall("1", "run_sql", {"sql": "DROP TABLE demo"}),
                ToolCall("2", "run_sql", {"sql": "SELECT 1"}),
                ToolCall("3", "run_sql", {"sql": "SELECT 2"}),
            ]))

    class MCP:
        async def call_tool(self, name: str, args: dict[str, Any]) -> str:
            pytest.fail("run_sql was routed to MCP")

    class Executor:
        def execute(self, host: str, sql: str) -> ExecResult:
            assert sql == "SELECT 1"
            return ExecResult(True, ("value",), [(1,)])

    trace = GenerationTrace()
    with closing(SolverSQL(Executor(), ExecLimits())) as solver:
        system = LLMMCPSystem("demo", LLM(), MCP(), "Use catalog metadata only.",
                             [ToolSpec("lookup", "Metadata lookup", {})], max_steps=2, solver=solver)
        result = asyncio.run(system.generate(Question("question", "demo.test", "easy"), trace=trace))
    assert result.status == "no_sql" and trace.stop_reason == "max_steps"
    assert [call.status for call in trace.run_sql] == ["policy_block", "ok"]


def test_cancelled_solver_call_keeps_its_worker_occupied() -> None:
    from nl2sql_bench.executor.solver_sql import ExecLimits, SolverSQL

    first_started, first_release, second_started = Event(), Event(), Event()

    class Executor:
        def execute(self, host: str, sql: str) -> ExecResult:
            if sql == "SELECT 1":
                first_started.set()
                assert first_release.wait(2)
            else:
                second_started.set()
            return ExecResult(True, ("value",), [(1,)])

    async def run() -> None:
        with closing(SolverSQL(Executor(), ExecLimits(), concurrency=1)) as solver:
            first = asyncio.create_task(solver.call(ToolCall("1", "run_sql", {"sql": "SELECT 1"}), "host", GenerationTrace()))
            try:
                assert await asyncio.to_thread(first_started.wait, 1)
                first.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await first
                second = asyncio.create_task(solver.call(
                    ToolCall("2", "run_sql", {"sql": "SELECT 2"}), "host", GenerationTrace(),
                ))
                await asyncio.sleep(0)
                assert not await asyncio.to_thread(second_started.wait, 0.05)
            finally:
                first_release.set()
            assert "총 1행" in await second

    asyncio.run(run())


def test_solver_probe_warns_for_shared_username_even_without_grants(monkeypatch: pytest.MonkeyPatch) -> None:
    from nl2sql_bench.config import ClickHouseConfig, ClickHouseProfile
    from nl2sql_bench.executor.solver_sql import ExecLimits, SolverClickHouseExecutor

    class Client:
        def query(self, sql: str) -> QueryResult:
            if sql == "SHOW GRANTS":
                raise PermissionError("GRANT information is unavailable")
            return QueryResult(result_set=[(1 if sql == "SELECT 1" else 0,)])

        def close(self) -> None:
            pass

    executor = SolverClickHouseExecutor(ClickHouseConfig(default=ClickHouseProfile(username="same_user")), ExecLimits())
    monkeypatch.setattr(executor, "_new_client", lambda host, *, send: Client())
    result = executor.check_account("demo.test", "same_user")
    assert result["ok"] and result["grants_checked"] is False
    assert result["warnings"] == ["풀이용 계정과 채점용 계정의 사용자 이름이 같습니다."]


def test_exec_web_run_isolates_credentials_and_keeps_paired_stats(
    paths: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    config, runs = paths
    settings = tmp_path / "settings.json"
    gold_sql = "SELECT 1 AS a_very_long_synthetic_column_alias"
    dataset = tmp_path / "golden.jsonl"
    dataset.write_text(dataset.read_text().replace('"SELECT 1"', json.dumps(gold_sql)))
    solver_secret = "synthetic-solver-password"
    grader_secret = "synthetic-grader-password"
    monkeypatch.setenv("NL2SQL_TEST_SOLVER_PASSWORD", solver_secret)
    queries: list[tuple[str, str]] = []
    connections: list[tuple[str, dict[str, Any]]] = []

    class Client:
        server_settings: dict[str, object] = {}

        def __init__(self, username: str) -> None:
            self.username = username
            self.settings: dict[str, int | str] = {}

        def query(self, sql: str) -> QueryResult:
            queries.append((self.username, sql))
            if sql == "SHOW GRANTS":
                return QueryResult(result_set=[("GRANT SELECT, INSERT ON demo.* TO solve_me",)])
            if sql == "SELECT getSetting('readonly')":
                return QueryResult(result_set=[(0,)])
            if sql == "SELECT saved_sql FROM catalog":
                assert self.settings == {
                    "max_execution_time": 4, "max_result_rows": 10_000, "timeout_overflow_mode": "throw",
                    "result_overflow_mode": "throw", "wait_end_of_query": 1,
                    "max_rows_to_read": 500, "max_bytes_to_read": 1024,
                }
                return QueryResult(result_set=[("note -- marker", gold_sql), (solver_secret, "")],
                                   column_names=("note", "sample"))
            return QueryResult(result_set=[(1,)], column_names=("value",))

        def set_client_setting(self, key: str, value: int | str) -> None:
            self.settings[key] = value

        def close(self) -> None:
            pass

    def connect(host: str, **options: Any) -> Client:
        connections.append((host, options))
        return Client(options["username"])

    class LLM:
        def __init__(self, config: LLMConfig) -> None:
            pass

        async def __aenter__(self) -> "LLM":
            return self

        async def __aexit__(self, *exc: object) -> None:
            pass

        async def chat(self, messages: Sequence[Message], tools: Sequence[ToolSpec] = ()) -> LLMResponse:
            if not tools:
                return LLMResponse(Message("assistant", "SELECT 1"))
            step = sum(message.role == "tool" for message in messages)
            assert all(solver_secret not in (message.content or "") for message in messages)
            if not step:
                assert all(gold_sql not in (message.content or "") for message in messages)
            tool, sql = [("run_sql", "SELECT saved_sql FROM catalog"),
                         ("run_sql", "DROP TABLE demo"), ("submit_sql", "SELECT 1")][step]
            return LLMResponse(Message("assistant", None, [ToolCall(str(step), tool, {"sql": sql})]))

    monkeypatch.setattr("clickhouse_connect.get_client", connect)
    monkeypatch.setattr("nl2sql_bench.systems.base.OpenAICompatClient", LLM)
    app = create_app(config, runs, settings_path=settings)
    headers = {"X-NLB": "1"}
    solver_route = "/api/settings/solver-clickhouse"
    spec: dict[str, Any] = {
        "model": {"connection_id": "fixture", "model_id": "demo"},
        "questions": {"ids": ["q1"]}, "track": "exec",
        "exec_limits": {"max_execution_time": 4, "max_rows_to_read": 500, "max_bytes_to_read": 1024},
    }
    with TestClient(app, base_url="http://localhost", headers=headers) as client:
        assert client.post("/api/settings/connections", json={
            "id": "fixture", "name": "Fixture", "base_url": "https://fixture.test/v1",
        }).status_code == 201
        assert client.put("/api/settings/clickhouse", json={
            "values": {"username": "grader", "password": grader_secret},
        }).status_code == 200
        assert client.post("/api/runs", json={"spec": spec}).status_code == 400
        response = client.put(solver_route, json={
            "values": {"username": "solve_me", "password": "${NL2SQL_TEST_SOLVER_PASSWORD}", "host": "solver.test"},
        })
        assert response.status_code == 200
        response = client.put(solver_route, json={"host": "fixture.test", "values": {"port": 9001}})
        assert response.status_code == 200
        assert solver_secret not in response.text and "NL2SQL_TEST_SOLVER_PASSWORD" not in response.text
        profiles = client.get(solver_route).json()
        assert profiles["hosts"]["fixture.test"]["configured"] and profiles["default"]["password_set"]
        assert profiles["hosts"]["fixture.test"]["values"]["port"] == 9001
        assert json.loads(settings.read_bytes())["solver_clickhouse"]["default"]["password"] == "${NL2SQL_TEST_SOLVER_PASSWORD}"
        diagnostics = client.post(solver_route + "/check", json={"host": "fixture.test"}).json()
        assert diagnostics["ok"] and diagnostics["checks"][0]["readonly"] == 0
        assert "SELECT 또는 SHOW 이외" in diagnostics["warnings"][0]
        assert client.post("/api/runs", json={"spec": spec, "run_id": "exec", "ves_enabled": False}).status_code == 202
        detail = await_state(client, "exec", "done")
        baseline = {key: value for key, value in spec.items() if key not in {"track", "exec_limits"}}
        assert client.post("/api/runs", json={"spec": baseline, "run_id": "baseline", "ves_enabled": False}).status_code == 202
        await_state(client, "baseline", "done")
        assert detail["job"]["track"] == "exec"
        assert '"track":"exec"' in client.get("/api/runs/exec/events").text.replace(" ", "")
        assert detail["run_meta"]["exec_limits"]["max_execution_time"] == 4
        assert detail["summary"]["metrics"]["overall"]["run_sql_calls_mean"] == 2
        assert detail["summary"]["metrics"]["overall"]["run_sql_policy_blocks"] == 1
        assert detail["summary"]["metrics"]["overall"]["ex"] == 1
        assert detail["leakage_hits"][0]["tool_name"] == "run_sql"
        assert detail["run_meta"]["solver_clickhouse_settings_modes"] == {"fixture.test": "send"}
        item = client.get("/api/runs/exec/items/q1").json()
        sql, blocked, *_ = item["trace"]["tool_calls"]
        assert sql["status"] == "ok" and sql["row_count"] == 2 and sql["elapsed_ms"] >= 0
        assert gold_sql in sql["result"] and solver_secret not in sql["result"]
        assert blocked["status"] == "policy_block" and blocked["result"].startswith("정책 차단:")
        comparison = client.get("/api/compare", params={"runs": "exec,baseline"}).json()
        assert "순위 비교로 쓰지 마세요" in comparison["track_warning"]
        assert comparison["paired"]["both"] == 1
        assert {row["track"] for row in client.get("/api/runs").json()} == {"exec", "no_exec"}
        assert {row["track"] for row in client.get("/api/ledger").json()} == {"exec", "no_exec"}
    for host, options in connections:
        if options["username"] == "solve_me":
            assert host == "solver.test" and options["password"] == solver_secret and options["port"] == 9001
            assert options["send_receive_timeout"] in {9, 15}
        else:
            assert host == "fixture.test" and options["username"] == "grader" and options["password"] == grader_secret
    assert ("solve_me", "SELECT saved_sql FROM catalog") in queries
    assert ("solve_me", gold_sql) not in queries
    assert ("grader", "SELECT saved_sql FROM catalog") not in queries
    for path in (runs / "exec").rglob("*"):
        if path.is_file():
            content = path.read_text()
            assert solver_secret not in content and grader_secret not in content
    assert "실행 허용" in (runs / "exec" / "report.html").read_text()
    assert r"run\_sql 정책 차단 | 1" in (runs / "exec" / "report.md").read_text()
