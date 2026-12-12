from __future__ import annotations

import logging
import os
from collections.abc import Iterable, Sequence
from contextlib import closing
from functools import cache
from ipaddress import IPv6Address
from itertools import islice
from math import isfinite
from threading import Lock
from time import perf_counter
from typing import TYPE_CHECKING, Any, Protocol
from urllib.parse import parse_qsl, urlencode

import clickhouse_connect
from clickhouse_connect.driver.client import Client
from clickhouse_connect.driver.exceptions import Error, ProgrammingError
from clickhouse_connect.driver.httputil import check_env_proxy, default_pool_manager, get_proxy_manager
from clickhouse_connect.driver.query import QueryResult

from nl2sql_bench.config import ClickHouseConfig, ConfigError, mask_secrets, require_resolved, secret_pattern
from nl2sql_bench.executor.errors import error_details, execution_error, protect_driver_logs
from nl2sql_bench.executor.guard import SQLGuardError, guard_sql
from nl2sql_bench.types import ExecResult

if TYPE_CHECKING:
    from urllib3 import HTTPResponse, PoolManager

_LOGGER = logging.getLogger(__name__)
_READONLY_QUERY = "SELECT getSetting('readonly')"
_CONNECTION_QUERY = "SELECT version(), currentUser(), currentDatabase(), getSetting('readonly')"
_QUERY_CACHE_SETTING_ERRORS = {"UNKNOWN_SETTING", "READONLY", "SETTING_CONSTRAINT_VIOLATION"}
_HTTP_METADATA = {"database", "client_protocol_version", "query_id", "compress", "decompress"}


class Executor(Protocol):
    def execute(self, host: str, sql: str) -> ExecResult: ...


class _SettingsFreePool:
    """Keep driver-generated query settings off the wire, including during bootstrap."""

    def __init__(self, pool: PoolManager) -> None:
        self._pool = pool

    def request(self, method: str, url: str, **kwargs: Any) -> HTTPResponse:
        endpoint, _, query = url.partition("?")
        metadata = [(key, value) for key, value in parse_qsl(query, keep_blank_values=True) if key in _HTTP_METADATA]
        return self._pool.request(method, f"{endpoint}?{urlencode(metadata)}" if metadata else endpoint, **kwargs)

    def clear(self) -> None:
        self._pool.clear()


@cache
def _settings_free_pool(pool: PoolManager) -> _SettingsFreePool:
    # The driver tracks a connection age per pool, so reuse one wrapper per shared pool.
    return _SettingsFreePool(pool)


def _server_ms(summary: dict[str, object]) -> float | None:
    elapsed = summary.get("elapsed_ns")
    if type(elapsed) not in (int, float, str):
        return None
    try:
        ms = float(elapsed) / 1_000_000
    except (ValueError, OverflowError):
        return None
    return ms if isfinite(ms) and ms >= 0 else None


def _cache_setting_rejected(exc: BaseException) -> bool:
    if isinstance(exc, ProgrammingError) and str(exc) == "Setting use_query_cache is readonly":
        return True
    if not isinstance(exc, Error):
        return False
    if exc.code == 115 or exc.name == "UNKNOWN_SETTING":
        return True
    return "use_query_cache" in str(exc) and (exc.code in {164, 452} or exc.name in _QUERY_CACHE_SETTING_ERRORS)


class ClickHouseExecutor:
    _prepare_query = staticmethod(guard_sql)
    _require_readonly_in_none = True
    _execution_errors_first_line = False
    _stream_all_results = False

    def __init__(self, config: ClickHouseConfig, *, secret_sources: object = ()) -> None:
        require_resolved(config.max_execution_time)
        require_resolved(config.max_result_rows)
        self._max_execution_time = int(config.max_execution_time)
        self._timeout = self._max_execution_time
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
        proxy_urls = [os.environ.get(f"{scheme}_proxy") or os.environ.get(f"{scheme.upper()}_PROXY")
                      for scheme in ("http", "https")]
        self._redact = secret_pattern([
            {"password": config.default.password}, config.hosts, secret_sources,
            *({"url": url if "://" in url else f"http://{url}"} for url in proxy_urls if url),
        ])
        self._clients: dict[str, Client] = {}
        self._modes: dict[str, str] = {}
        self._fallback_checked: set[str] = set()
        self._cache_setting_rejected_hosts: set[str] = set()
        self._lock = Lock()

    def effective_modes(self) -> dict[str, str]:
        with self._lock:
            return dict(sorted(self._modes.items()))

    def _endpoint(self, host: str) -> str:
        return host

    def _proxy(self, host: str) -> str | None:
        profile = self._config.profile_for(host)
        require_resolved((profile.use_env_proxy, profile.secure, profile.port))
        if not profile.use_env_proxy:
            return None
        host = self._endpoint(host)
        if profile.secure and (proxy := check_env_proxy("https", host, profile.port)):
            return proxy if proxy.startswith("http") else f"https://{proxy}"
        return check_env_proxy("http", host, profile.port)

    def proxy_in_effect(self, host: str) -> bool:
        return bool(self._proxy(host))

    def _client_options(self) -> dict[str, int]:
        return {}

    def _new_client(self, host: str, *, send: bool) -> Client:
        profile = self._config.profile_for(host)
        require_resolved(profile)
        endpoint = self._endpoint(host)
        if ":" in endpoint:
            try:
                IPv6Address(endpoint.removeprefix("[").removesuffix("]"))
            except ValueError:
                raise ConnectionError("db_host must contain a host name or IP. Set the port in its profile.") from None
        if not endpoint or any(character in endpoint for character in "/@?#") or any(
            character.isspace() for character in endpoint
        ):
            raise ConnectionError("db_host must contain a host name or IP. Set the port in its profile.")
        proxy = self._proxy(host)
        pool = get_proxy_manager(endpoint, proxy) if proxy else default_pool_manager()
        client = clickhouse_connect.get_client(
            host=endpoint, port=profile.port, username=profile.username, password=profile.password,
            database=profile.database, secure=profile.secure, interface="https" if profile.secure else "http",
            autogenerate_session_id=False,
            send_receive_timeout=self._timeout, show_clickhouse_errors="scrub",
            pool_mgr=pool if send else _settings_free_pool(pool),
            **self._client_options(),
        )
        if send:
            try:
                readonly = client.server_settings.get("readonly")
                for key, value in self._settings.items():
                    # ClickHouse prevents readonly=2 accounts from changing readonly itself.
                    if key == "readonly" and readonly is not None and str(readonly.value) in {"1", "2"}:
                        continue
                    client.set_client_setting(key, value)
            except Exception:
                self._close(client)
                raise
        return client

    @staticmethod
    def _readonly(client: Client) -> bool:
        with closing(client.query(_READONLY_QUERY)) as result:
            row = result.first_row
            if row is None:
                raise ConfigError("ClickHouse 읽기 전용 설정을 확인할 수 없습니다")
            return int(row[0]) >= 1

    def _client(self, host: str) -> tuple[Client, str]:
        with self._lock:
            client = self._clients.get(host)
            if client is None:
                profile = self._config.profile_for(host)
                mode = "none" if profile.settings_mode == "none" else "send"
                self._modes[host] = mode
                client = self._new_client(host, send=mode == "send")
                if mode == "none" and self._require_readonly_in_none and not self._readonly(client):
                    self._close(client)
                    raise ConfigError("이 계정은 쓰기 가능 계정입니다. settings_mode=none은 읽기 전용 계정에서만 허용됩니다")
                self._clients[host] = client
            return client, self._modes[host]

    @staticmethod
    def _close(client: Client) -> None:
        close = getattr(client, "close", None)
        if close is not None:
            close()

    def _fallback(self, host: str, error: Exception) -> Client | None:
        if self._config.profile_for(host).settings_mode != "auto" or error_details(error)[0] != "readonly_settings":
            return None
        with self._lock:
            if self._modes.get(host) == "none":
                return self._clients.get(host)
            if host in self._fallback_checked:
                return None
            self._fallback_checked.add(host)
            probe = None
            try:
                probe = self._new_client(host, send=False)
                if not self._readonly(probe):
                    self._close(probe)
                    return None
            except Exception:
                if probe is not None:
                    self._close(probe)
                return None
            self._clients[host] = probe
            self._modes[host] = "none"
            _LOGGER.warning("ClickHouse %s: 읽기 전용 계정을 확인해 settings_mode=none으로 전환했습니다.",
                            mask_secrets(host, redact=self._redact))
            return probe

    def connection_probe(self, host: str) -> tuple[Sequence[object] | None, ExecResult | None, ExecResult | None]:
        """Run the identity and settings checks separately from the scored queries."""
        with protect_driver_logs(self._redact):
            return self._connection_probe(host)

    def _connection_probe(self, host: str) -> tuple[Sequence[object] | None, ExecResult | None, ExecResult | None]:
        try:
            client = self._new_client(host, send=False)
        except Exception as exc:
            return None, execution_error(exc, self._redact), None
        try:
            try:
                with closing(client.query(_CONNECTION_QUERY)) as result:
                    identity = result.first_row
                    if identity is None or len(identity) != 4:
                        raise ValueError("ClickHouse 연결 점검에 필요한 서버 정보를 받지 못했습니다")
            except Exception as exc:
                return None, execution_error(exc, self._redact), None
        finally:
            self._close(client)
        try:
            sending_client = self._new_client(host, send=True)
            try:
                with closing(sending_client.query("SELECT 1")) as result:
                    _ = result.first_row
            finally:
                self._close(sending_client)
        except Exception as exc:
            return identity, None, execution_error(exc, self._redact)
        return identity, None, None

    def _query(
        self, client: Client, host: str, query: str, mode: str, timed: bool, started: float,
    ) -> tuple[QueryResult, float]:
        if timed and mode == "send":
            with self._lock:
                disable_cache = host not in self._cache_setting_rejected_hosts
            if disable_cache:
                try:
                    return client.query(query, settings={"use_query_cache": 0}), started
                except Error as exc:
                    if not _cache_setting_rejected(exc):
                        raise
                    with self._lock:
                        self._cache_setting_rejected_hosts.add(host)
                    started = perf_counter()
        return client.query(query), started

    def _read(
        self, client: Client, host: str, query: str, mode: str, timed: bool, started: float,
    ) -> tuple[QueryResult, Sequence[Sequence[object]], int, float]:
        if (mode == "none" or self._stream_all_results) and hasattr(client, "query_rows_stream"):
            with client.query_rows_stream(query) as stream:
                result = stream.source
                rows, count = self._collect_rows(islice(stream, self._max_result_rows + 1))
            return result, rows, count, started
        result, started = self._query(client, host, query, mode, timed, started)
        with closing(result):
            rows = result.result_rows
            return result, rows, len(rows), started

    def _collect_rows(self, stream: Iterable[Sequence[object]]) -> tuple[Sequence[Sequence[object]], int]:
        rows = list(stream)
        return rows, len(rows)

    def execute(self, host: str, sql: str) -> ExecResult:
        with protect_driver_logs(self._redact):
            return self._execute(host, sql, timed=False)

    def execute_timed(self, host: str, sql: str) -> ExecResult:
        with protect_driver_logs(self._redact):
            return self._execute(host, sql, timed=True)

    def _execute(self, host: str, sql: str, *, timed: bool) -> ExecResult:
        started = perf_counter()

        def elapsed_ms() -> float:
            return (perf_counter() - started) * 1000

        try:
            query = self._prepare_query(sql)
        except SQLGuardError as exc:
            return execution_error(exc, self._redact, elapsed_ms(), first_line=self._execution_errors_first_line)

        try:
            mode = "send"
            try:
                client, mode = self._client(host)
                if timed:
                    started = perf_counter()
                result, rows, row_count, started = self._read(client, host, query, mode, timed, started)
            except ConfigError:
                raise
            except Exception as exc:
                fallback = self._fallback(host, exc) if mode == "send" else None
                if fallback is None:
                    raise
                if timed:
                    started = perf_counter()
                result, rows, row_count, started = self._read(fallback, host, query, "none", timed, started)
        except ConfigError:
            raise
        except Exception as exc:
            return execution_error(exc, self._redact, elapsed_ms(), first_line=self._execution_errors_first_line)

        if row_count > self._max_result_rows:
            return ExecResult(
                False, ms=elapsed_ms(), error="too_many_rows: ClickHouse exceeded max_result_rows",
                error_type="pred_error", error_category="too_many_rows",
            )
        return ExecResult(
            True, columns=result.column_names, rows=rows, ms=elapsed_ms(),
            column_types=tuple(column.name for column in result.column_types),
            server_ms=_server_ms(result.summary) if timed else None,
            row_count=row_count if row_count != len(rows) else None,
        )
