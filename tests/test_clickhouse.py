from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest
from clickhouse_connect.driver._backend.httpcommon import build_http_error
from clickhouse_connect.driver.exceptions import DatabaseError, OperationalError, ProgrammingError
from clickhouse_connect.driver.query import QueryResult

from nl2sql_bench.config import ClickHouseConfig, ConfigError, load_config
from nl2sql_bench.executor.clickhouse import ClickHouseExecutor


class FakeClient:
    def __init__(
        self, *, rows: list[tuple[int]] | None = None, error: Exception | None = None
    ) -> None:
        self.rows = [(1,)] if rows is None else rows
        self.error = error
        self.queries: list[str] = []

    def query(self, sql: str) -> QueryResult:
        self.queries.append(sql)
        if self.error is not None:
            raise self.error
        return QueryResult(result_set=self.rows, column_names=("n",))


def test_executor_applies_settings_and_reuses_clients_by_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clients: dict[str, FakeClient] = {}
    options: dict[str, dict[str, object]] = {}

    def connect(host: str, **kwargs: object) -> FakeClient:
        assert host not in clients
        options[host] = kwargs
        clients[host] = FakeClient()
        return clients[host]

    monkeypatch.setattr("clickhouse_connect.get_client", connect)
    executor = ClickHouseExecutor(
        ClickHouseConfig(
            hosts={"192.0.2.1": {"database": "sample"}},
            max_execution_time=12,
            max_result_rows=50,
        )
    )

    workers = Barrier(4)

    def execute(index: int) -> bool:
        workers.wait(timeout=5)
        return executor.execute("192.0.2.1", "SELECT 1").ok

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert all(pool.map(execute, range(4)))

    result = executor.execute("192.0.2.2", "/* note */ SELECT 1; -- end")
    assert result.ok
    assert list(result.columns) == ["n"]
    assert list(result.rows) == [(1,)]
    assert result.ms >= 0
    assert clients["192.0.2.1"].queries == ["SELECT 1"] * 4
    assert clients["192.0.2.2"].queries == ["SELECT 1"]
    assert options["192.0.2.1"]["database"] == "sample"
    assert options["192.0.2.2"]["database"] == "default"
    assert options["192.0.2.1"]["autogenerate_session_id"] is False
    settings = options["192.0.2.1"]["settings"]
    assert isinstance(settings, dict)
    assert settings["readonly"] == 1
    assert settings["max_execution_time"] == 12
    assert settings["max_result_rows"] == 50
    assert settings["result_overflow_mode"] == "throw"


def test_executor_rejects_disallowed_queries_before_connecting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unexpected_connect(**kwargs: object) -> FakeClient:
        pytest.fail("The guard should reject disallowed SQL before opening a connection")

    monkeypatch.setattr("clickhouse_connect.get_client", unexpected_connect)
    result = ClickHouseExecutor(ClickHouseConfig()).execute("192.0.2.1", "SELECT 1; SELECT 2")

    assert not result.ok
    assert result.error_type == "pred_error"
    assert result.error


def test_executor_checks_only_selected_profile_for_missing_variables(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("NLB_TEST_CH_USER", raising=False)
    monkeypatch.delenv("NLB_TEST_UNRELATED_HOST", raising=False)
    path = tmp_path / "config.yaml"
    path.write_text(
        """
dataset: {path: golden.jsonl}
clickhouse:
  default: {username: '${NLB_TEST_CH_USER}'}
  hosts:
    '192.0.2.1': {username: local}
    '192.0.2.2': {username: '${NLB_TEST_UNRELATED_HOST}'}
""",
        encoding="utf-8",
    )
    monkeypatch.setattr("clickhouse_connect.get_client", lambda **kwargs: FakeClient())
    executor = ClickHouseExecutor(load_config(path, env_file=None).clickhouse)

    assert executor.execute("192.0.2.1", "SELECT 1").ok
    with pytest.raises(ConfigError, match="Missing environment variable NLB_TEST_CH_USER"):
        executor.execute("192.0.2.3", "SELECT 1")
    with pytest.raises(ConfigError, match="Missing environment variable NLB_TEST_UNRELATED_HOST"):
        executor.execute("192.0.2.2", "SELECT 1")


def test_executor_explains_when_server_profile_blocks_required_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def connect(**kwargs: object) -> FakeClient:
        raise ProgrammingError("Setting max_execution_time is readonly")

    monkeypatch.setattr("clickhouse_connect.get_client", connect)
    executor = ClickHouseExecutor(ClickHouseConfig())

    with pytest.raises(ConfigError, match="read-only setting max_execution_time"):
        executor.execute("192.0.2.1", "SELECT 1")


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (TimeoutError("fake-private"), "timeout"),
        (OperationalError("fake-private", code=159), "timeout"),
        (DatabaseError("fake-private", code=158), "pred_error"),
        (DatabaseError("fake-private", code=62), "pred_error"),
    ],
)
def test_executor_records_query_failures_without_driver_details(
    monkeypatch: pytest.MonkeyPatch, error: Exception, expected: str
) -> None:
    monkeypatch.setattr("clickhouse_connect.get_client", lambda **kwargs: FakeClient(error=error))

    result = ClickHouseExecutor(ClickHouseConfig()).execute("192.0.2.1", "SELECT 1")

    assert not result.ok
    assert result.error_type == expected
    assert result.error and "fake-private" not in result.error
    assert not result.rows


@pytest.mark.parametrize(
    ("status", "body"),
    [(500, "Code: 159. DB::Exception: fake-private (TIMEOUT_EXCEEDED)"), (504, "fake-private")],
)
def test_executor_recognizes_server_timeout_without_exception_header(
    monkeypatch: pytest.MonkeyPatch, status: int, body: str
) -> None:
    def connect(*, show_clickhouse_errors: bool | str, **kwargs: object) -> FakeClient:
        error = build_http_error(
            status,
            None,
            body,
            show_clickhouse_errors,
            "https://database.example.test",
            False,
        )
        return FakeClient(error=error)

    monkeypatch.setattr("clickhouse_connect.get_client", connect)
    result = ClickHouseExecutor(ClickHouseConfig()).execute("192.0.2.1", "SELECT 1")

    assert not result.ok
    assert result.error_type == "timeout"
    assert result.error and "fake-private" not in result.error


def test_executor_reports_overflow_instead_of_returning_extra_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = FakeClient(rows=[(1,), (2,)])
    monkeypatch.setattr("clickhouse_connect.get_client", lambda **kwargs: client)
    result = ClickHouseExecutor(ClickHouseConfig(max_result_rows=1)).execute("192.0.2.1", "SELECT 1")

    assert not result.ok
    assert result.error_type == "pred_error"
    assert result.error and "max_result_rows" in result.error
    assert not result.rows


def test_timing_extracts_server_clock_and_falls_back_when_cache_setting_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, int] | None] = []

    class ClientWithoutQueryCache:
        def query(self, sql: str, settings: dict[str, int] | None = None) -> QueryResult:
            calls.append(settings)
            if settings:
                raise DatabaseError("unknown setting", code=115)
            return QueryResult(result_set=[(1,)], column_names=("n",), summary={"elapsed_ns": "2500000"})

    monkeypatch.setattr("clickhouse_connect.get_client", lambda **kwargs: ClientWithoutQueryCache())
    executor = ClickHouseExecutor(ClickHouseConfig())
    assert executor.execute_timed("a", "SELECT 1").server_ms == 2.5
    assert executor.execute_timed("a", "SELECT 1").server_ms == 2.5
    assert calls == [{"use_query_cache": 0}, None, None]
