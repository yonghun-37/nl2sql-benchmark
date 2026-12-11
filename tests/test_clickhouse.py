from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from pathlib import Path
from ssl import SSLError
from threading import Barrier
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from clickhouse_connect.driver._backend.httpcommon import build_http_error
from clickhouse_connect.driver.exceptions import DatabaseError, OperationalError, ProgrammingError
from clickhouse_connect.driver.query import QueryResult
from clickhouse_connect.driver.common import StreamContext
from urllib3 import HTTPResponse, PoolManager
from urllib3.exceptions import ProxyError

from nl2sql_bench.config import ClickHouseConfig, ClickHouseProfile, ConfigError, load_config
from nl2sql_bench.executor.clickhouse import ClickHouseExecutor


class FakeClient:
    def __init__(
        self, *, rows: list[tuple[int]] | None = None, error: Exception | None = None
    ) -> None:
        self.rows = [(1,)] if rows is None else rows
        self.error = error
        self.queries: list[str] = []
        self.settings: dict[str, object] = {}
        self.server_settings: dict[str, SimpleNamespace] = {}

    def set_client_setting(self, key: str, value: object) -> None:
        self.settings[key] = value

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
    settings = clients["192.0.2.1"].settings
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


@pytest.mark.parametrize(("readonly", "ok"), [(0, False), (1, True)])
def test_auto_checks_readonly_before_retrying(monkeypatch: pytest.MonkeyPatch, readonly: int, ok: bool) -> None:
    client = FakeClient(rows=[(readonly,)])
    sent = []

    class SettingsRejected(FakeClient):
        def set_client_setting(self, key: str, value: object) -> None:
            raise ProgrammingError("Setting max_execution_time is readonly")

    def connect(*, pool_mgr: object, **kwargs: object) -> FakeClient:
        send = hasattr(pool_mgr, "connection_from_url")
        sent.append(send)
        return SettingsRejected() if send else client

    monkeypatch.setattr("clickhouse_connect.get_client", connect)
    executor = ClickHouseExecutor(ClickHouseConfig())
    first = executor.execute("192.0.2.1", "SELECT 1")
    second = executor.execute("192.0.2.1", "SELECT 2")
    assert first.ok == second.ok == ok
    assert client.queries.count("SELECT getSetting('readonly')") == 1
    if ok:
        assert sent == [True, False]
        assert executor.effective_modes() == {"192.0.2.1": "none"}
    else:
        assert first.error_category == second.error_category == "readonly_settings"
        assert client.queries == ["SELECT getSetting('readonly')"]


def test_readonly_two_keeps_sending_limits_without_changing_readonly(monkeypatch: pytest.MonkeyPatch) -> None:
    class ReadonlyTwo(FakeClient):
        def set_client_setting(self, key: str, value: object) -> None:
            if key == "readonly":
                raise ProgrammingError("Setting readonly is readonly")
            super().set_client_setting(key, value)

    client = ReadonlyTwo()
    client.server_settings["readonly"] = SimpleNamespace(value="2")
    monkeypatch.setattr("clickhouse_connect.get_client", lambda **kwargs: client)
    executor = ClickHouseExecutor(ClickHouseConfig())
    assert executor.execute("test", "SELECT 1").ok
    assert executor.effective_modes() == {"test": "send"}
    assert client.settings["max_execution_time"] == 30
    assert client.settings["result_overflow_mode"] == "throw"
    assert "readonly" not in client.settings


def test_none_rejects_writable_account(monkeypatch: pytest.MonkeyPatch) -> None:
    client = FakeClient(rows=[(0,)])
    monkeypatch.setattr("clickhouse_connect.get_client", lambda **kwargs: client)
    executor = ClickHouseExecutor(ClickHouseConfig(default=ClickHouseProfile(settings_mode="none")))
    with pytest.raises(ConfigError, match="쓰기 가능 계정"):
        executor.execute("192.0.2.1", "SELECT 1")
    assert client.queries == ["SELECT getSetting('readonly')"]


def test_none_removes_driver_defaults_from_real_http_requests(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[str, dict[str, list[str]]]] = []

    def string(value: str) -> bytes:
        encoded = value.encode()
        return bytes([len(encoded)]) + encoded

    def request(method: str, url: str, *, body: bytes, preload_content: bool, **kwargs: object) -> HTTPResponse:
        query = body.decode()
        seen.append((query, parse_qs(urlsplit(url).query)))
        if query.startswith("SELECT version()"):
            response = b"25.8.1\tUTC\n"
        elif query.startswith("SELECT name, value, readonly"):
            response = (
                b"\x03\x02" + string("name") + string("String") + string("readonly") + string("date_time_input_format")
                + string("value") + string("String") + string("1") + string("basic")
                + string("readonly") + string("UInt8") + b"\x01\x00"
            )
        else:
            response = b"\x01\x01" + string("n") + string("UInt8") + b"\x01"
        return HTTPResponse(
            status=200, body=BytesIO(response), preload_content=preload_content, headers={"Content-Type": "text/plain"},
        )

    pool = PoolManager()
    monkeypatch.setattr(pool, "request", request)
    monkeypatch.setattr("nl2sql_bench.executor.clickhouse.default_pool_manager", lambda: pool)
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.invalid:8080")
    profile = ClickHouseProfile(settings_mode="none", use_env_proxy=False, database="fixture")
    executor = ClickHouseExecutor(ClickHouseConfig(default=profile))
    result = executor.execute("db.invalid", "SELECT 1")
    assert result.ok and list(result.rows) == [(1,)]
    assert not executor.proxy_in_effect("db.invalid")
    assert any(query.startswith("SELECT getSetting('readonly')") for query, _ in seen)
    assert any(query.startswith("SELECT 1\n") and params.get("database") == ["fixture"] for query, params in seen)
    assert all(set(params) <= {"database", "client_protocol_version", "query_id"} for _, params in seen)


def test_transport_logs_do_not_include_credentials(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    password = "synthetic-transport-password"

    def request(*args: object, **kwargs: object) -> HTTPResponse:
        raise ProxyError("proxy could not connect", RuntimeError(password))

    pool = PoolManager()
    monkeypatch.setattr(pool, "request", request)
    monkeypatch.setattr("nl2sql_bench.executor.clickhouse.default_pool_manager", lambda: pool)
    profile = ClickHouseProfile(password=password, use_env_proxy=False)
    result = ClickHouseExecutor(ClickHouseConfig(default=profile)).execute("db.invalid", "SELECT 1")
    assert result.error_category == "connect"
    assert result.error and "proxy could not connect" in result.error and password not in result.error
    assert "Unexpected Http Driver Exception" in caplog.text
    assert password not in caplog.text


def test_auto_retries_query_errors_and_none_stops_after_the_first_excess_row(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    fetched = []

    class ReadonlyClient(FakeClient):
        def query_rows_stream(self, sql: str) -> StreamContext:
            def rows():
                for number in range(100):
                    fetched.append(number)
                    yield (number,)

            return StreamContext(QueryResult(column_names=("n",)), rows())

    def connect(*, pool_mgr: object, **kwargs: object) -> FakeClient:
        assert kwargs["send_receive_timeout"] == 5
        if hasattr(pool_mgr, "connection_from_url"):
            return FakeClient(error=DatabaseError("READONLY", code=164))
        return ReadonlyClient()

    monkeypatch.setattr("clickhouse_connect.get_client", connect)
    executor = ClickHouseExecutor(ClickHouseConfig(max_result_rows=2, max_execution_time=5))
    for _ in range(2):
        result = executor.execute("test", "SELECT 1")
        assert result.error_category == "too_many_rows"
    assert fetched == [0, 1, 2] * 2
    assert sum(record.levelname == "WARNING" for record in caplog.records) == 1


@pytest.mark.parametrize(
    ("error", "category"),
    [
        (TimeoutError("fake-private"), "timeout"),
        (OperationalError("fake-private", code=159), "timeout"),
        (DatabaseError("fake-private", code=158), "too_many_rows"),
        (DatabaseError("fake-private", code=396), "too_many_rows"),
        (DatabaseError("fake-private", code=123), "other"),
        (DatabaseError("fake-private", code=164), "readonly_settings"),
        (DatabaseError("fake-private", code=60), "unknown_table"),
        (DatabaseError("fake-private", code=81), "unknown_database"),
        (DatabaseError("fake-private", code=47), "unknown_column"),
        (DatabaseError("fake-private", code=62), "syntax"),
        (DatabaseError("fake-private", code=516), "auth"),
        (DatabaseError("fake-private", code=241), "memory"),
        (ConnectionRefusedError("fake-private"), "connect"),
        (SSLError("fake-private"), "tls"),
    ],
)
def test_executor_records_classified_driver_details(
    monkeypatch: pytest.MonkeyPatch, error: Exception, category: str
) -> None:
    monkeypatch.setattr("clickhouse_connect.get_client", lambda **kwargs: FakeClient(error=error))

    result = ClickHouseExecutor(ClickHouseConfig(default=ClickHouseProfile(settings_mode="send"))).execute(
        "192.0.2.1", "SELECT 1",
    )

    assert not result.ok
    assert result.error_type == ("timeout" if category == "timeout" else "pred_error")
    assert result.error_category == category
    assert result.error_code == getattr(error, "code", None)
    assert result.error and result.error.startswith(category + ": ") and "fake-private" in result.error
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
    assert result.error and "fake-private" in result.error


def test_error_message_masks_password_before_truncation(monkeypatch: pytest.MonkeyPatch) -> None:
    error = DatabaseError("failed with synthetic-password " + "x" * 550, code=60, name="UNKNOWN_TABLE")
    monkeypatch.setattr("clickhouse_connect.get_client", lambda **kwargs: FakeClient(error=error))
    result = ClickHouseExecutor(ClickHouseConfig(default=ClickHouseProfile(password="synthetic-password"))).execute(
        "host", "SELECT 1",
    )
    assert result.error_name == "UNKNOWN_TABLE"
    assert result.error and len(result.error) == 500 and result.error.startswith("unknown_table: failed with ***")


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

    class ClientWithoutQueryCache(FakeClient):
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
