from threading import Lock
from time import perf_counter
from typing import Protocol

import clickhouse_connect
from clickhouse_connect.driver.client import Client
from clickhouse_connect.driver.exceptions import Error, ProgrammingError

from nl2sql_bench.config import ClickHouseConfig, ConfigError, require_resolved
from nl2sql_bench.executor.guard import SQLGuardError, guard_sql
from nl2sql_bench.types import ExecResult


_TIMEOUT_CODES = {159, 209}
_TIMEOUT_NAMES = {"TIMEOUT_EXCEEDED", "SOCKET_TIMEOUT"}
_HTTP_TIMEOUT_MESSAGES = ("HTTP driver received HTTP status 408", "HTTP driver received HTTP status 504")


class Executor(Protocol):
    def execute(self, host: str, sql: str) -> ExecResult: ...


def _is_timeout(error: BaseException) -> bool:
    current: BaseException | None = error
    while current is not None:
        if isinstance(current, TimeoutError):
            return True
        if isinstance(current, Error):
            if current.code is not None:
                return current.code in _TIMEOUT_CODES
            if current.name is not None:
                return current.name in _TIMEOUT_NAMES
            if str(current).startswith(_HTTP_TIMEOUT_MESSAGES):
                return True
        if "timed out" in str(current).lower():
            return True
        current = current.__cause__
    return False


class ClickHouseExecutor:
    def __init__(self, config: ClickHouseConfig) -> None:
        require_resolved(config.max_execution_time)
        require_resolved(config.max_result_rows)
        self._max_execution_time = int(config.max_execution_time)
        self._max_result_rows = int(config.max_result_rows)
        if self._max_execution_time <= 0 or self._max_result_rows <= 0:
            raise ConfigError("ClickHouse execution time and result row limits must be positive")
        self._settings = {
            "readonly": 1,
            "max_execution_time": self._max_execution_time,
            "timeout_overflow_mode": "throw",
            "max_result_rows": self._max_result_rows,
            "result_overflow_mode": "throw",
            "wait_end_of_query": 1,
        }
        self._config = config
        self._clients: dict[str, Client] = {}
        self._lock = Lock()

    def _client(self, host: str) -> Client:
        with self._lock:
            client = self._clients.get(host)
            if client is None:
                profile = self._config.profile_for(host)
                require_resolved(profile)
                try:
                    client = clickhouse_connect.get_client(
                        host=host,
                        port=profile.port,
                        username=profile.username,
                        password=profile.password,
                        database=profile.database,
                        secure=profile.secure,
                        autogenerate_session_id=False,
                        send_receive_timeout=self._max_execution_time,
                        show_clickhouse_errors="scrub",
                        settings=self._settings.copy(),
                    )
                except ProgrammingError as exc:
                    for name, value in self._settings.items():
                        if str(exc) == f"Setting {name} is readonly":
                            raise ConfigError(
                                f"ClickHouse read-only setting {name} must match the benchmark value {value}"
                            ) from None
                    raise
                self._clients[host] = client
            return client

    def execute(self, host: str, sql: str) -> ExecResult:
        started = perf_counter()

        def elapsed_ms() -> float:
            return (perf_counter() - started) * 1000

        try:
            query = guard_sql(sql)
        except SQLGuardError as exc:
            return ExecResult(False, ms=elapsed_ms(), error=str(exc), error_type="pred_error")

        try:
            result = self._client(host).query(query)
            rows = result.result_rows
        except ConfigError:
            raise
        except Exception as exc:
            if _is_timeout(exc):
                return ExecResult(
                    False, ms=elapsed_ms(), error="ClickHouse execution timed out", error_type="timeout"
                )
            code = f" (code {exc.code})" if isinstance(exc, Error) and exc.code is not None else ""
            return ExecResult(
                False, ms=elapsed_ms(), error=f"ClickHouse execution failed{code}", error_type="pred_error"
            )

        if len(rows) > self._max_result_rows:
            return ExecResult(
                False, ms=elapsed_ms(), error="ClickHouse exceeded max_result_rows", error_type="pred_error"
            )
        return ExecResult(
            True, columns=result.column_names, rows=rows, ms=elapsed_ms(),
            column_types=tuple(column.name for column in result.column_types),
        )
