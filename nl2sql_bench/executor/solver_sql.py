import asyncio
import json
from collections.abc import Callable, Iterable, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import dataclass, fields, replace
from re import Pattern, split
from threading import TIMEOUT_MAX
from time import perf_counter

from nl2sql_bench.config import ClickHouseConfig, ConfigError, mask_secrets
from nl2sql_bench.executor.clickhouse import ClickHouseExecutor, Executor
from nl2sql_bench.executor.errors import execution_error, protect_driver_logs
from nl2sql_bench.executor.guard import SQLGuardError
from nl2sql_bench.executor.solver_policy import prepare_solver_sql
from nl2sql_bench.llm.base import ToolCall, ToolSpec
from nl2sql_bench.scoring.preview import preview_cell
from nl2sql_bench.types import ExecResult, GenerationTrace, SQLToolTrace

RUN_SQL = ToolSpec(
    "run_sql", "Run a read-only ClickHouse query on the question's host. Returns a limited result preview. "
    "Use submit_sql to submit the final query.",
    {
        "type": "object",
        "properties": {"sql": {"type": "string"}, "db_host": {"type": "string"}},
        "required": ["sql"],
        "additionalProperties": False,
    },
)
_RESPONSE_LIMIT = 4_000


@dataclass(frozen=True)
class ExecLimits:
    max_sql_calls: int = 5
    preview_rows: int = 20
    max_execution_time: int = 10
    max_result_rows: int = 10_000
    max_rows_to_read: int = 0
    max_bytes_to_read: int = 0

    @classmethod
    def parse(cls, value: object) -> "ExecLimits":
        if not isinstance(value, dict) or value.keys() - {field.name for field in fields(cls)}:
            raise ConfigError("실행 허용 트랙의 제한 설정을 확인하세요.")
        for key, limit in value.items():
            minimum = 0 if key in {"max_rows_to_read", "max_bytes_to_read"} else 1
            maximum = int(TIMEOUT_MAX) - 5 if key == "max_execution_time" else 2**63 - 6
            if type(limit) is not int or not minimum <= limit <= maximum:
                raise ConfigError(f"{key} 값은 {minimum}에서 {maximum} 사이의 정수여야 합니다.")
        return cls(**value)


class SolverClickHouseExecutor(ClickHouseExecutor):
    _prepare_query = staticmethod(prepare_solver_sql)
    _require_readonly_in_none = False
    _execution_errors_first_line = True
    _stream_all_results = True

    def __init__(self, config: ClickHouseConfig, limits: ExecLimits, *, secret_sources: object = ()) -> None:
        super().__init__(replace(config, max_execution_time=limits.max_execution_time,
                                 max_result_rows=limits.max_result_rows), secret_sources=secret_sources)
        del self._settings["readonly"]
        self._timeout = limits.max_execution_time + 5
        self._preview_rows = limits.preview_rows
        for key, value in (("max_rows_to_read", limits.max_rows_to_read), ("max_bytes_to_read", limits.max_bytes_to_read)):
            if value:
                self._settings[key] = value

    def _endpoint(self, host: str) -> str:
        return getattr(self._config.profile_for(host), "host", None) or host

    def _client_options(self) -> dict[str, int]:
        return {"connect_timeout": self._timeout, "query_retries": 0}

    def _collect_rows(self, stream: Iterable[Sequence[object]]) -> tuple[Sequence[Sequence[object]], int]:
        preview = []
        remaining = _RESPONSE_LIMIT
        count = 0
        for count, row in enumerate(stream, start=1):
            if count <= self._preview_rows and remaining >= 2:
                cells = _fit_json_values((preview_cell(value, self._redact) for value in row), remaining)
                preview.append(cells)
                remaining -= len(_json(cells)) + 2
        return preview, count

    def check_account(self, host: str, grader_username: str) -> dict[str, object]:
        with protect_driver_logs(self._redact):
            warnings = []
            profile = self._config.profile_for(host)
            if profile.username == grader_username:
                warnings.append("풀이용 계정과 채점용 계정의 사용자 이름이 같습니다.")
            try:
                client = self._new_client(host, send=False)
                try:
                    with closing(client.query("SELECT 1")) as result:
                        if not result.first_row or result.first_row[0] != 1:
                            raise ValueError("SELECT 1 결과를 확인할 수 없습니다.")
                    with closing(client.query("SELECT getSetting('readonly')")) as result:
                        readonly = int(result.first_row[0])
                    try:
                        with closing(client.query("SHOW GRANTS")) as result:
                            if readonly == 0 and any(_writable_grant(str(row[0])) for row in result.result_rows):
                                warnings.append("readonly가 0이며 SELECT 또는 SHOW 이외의 권한이 있습니다.")
                        grants_checked = True
                    except Exception:
                        grants_checked = False
                finally:
                    self._close(client)
            except Exception as exc:
                return {"ok": False, "warnings": warnings, "error": execution_error(exc, self._redact).error}
            return {"ok": True, "readonly": readonly, "grants_checked": grants_checked, "warnings": warnings}


def _writable_grant(grant: str) -> bool:
    grant = grant.upper()
    prefix, on, _ = grant.partition(" ON ")
    if not on or not prefix.startswith("GRANT "):
        return False
    actions = split(r",\s*(?![^()]*\))", prefix.removeprefix("GRANT "))
    return " WITH GRANT OPTION" in grant or any(
        action.partition("(")[0].split()[0] not in {"SELECT", "SHOW", "USAGE"}
        for action in actions if action.strip()
    )


def _shorten(value: str, limit: int) -> str:
    return value if len(value) <= limit else value[:limit - 1] + "…"


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False)


def _fit_json_values[T](values: Iterable[T], limit: int) -> list[T]:
    kept = []
    remaining = limit - 2
    for value in values:
        length = len(_json(value))
        if length > remaining:
            break
        kept.append(value)
        remaining -= length + 2
    return kept


class SolverSQL:
    def __init__(
        self, executor: Executor, limits: ExecLimits, redact: Pattern[str] | None = None, *, concurrency: int = 4,
    ) -> None:
        self.executor = executor
        self.limits = limits
        self._redact = redact
        self._workers = ThreadPoolExecutor(max_workers=concurrency)

    def close(self) -> None:
        self._workers.shutdown(wait=False, cancel_futures=True)

    def effective_modes(self) -> dict[str, str]:
        modes: Callable[[], dict[str, str]] | None = getattr(self.executor, "effective_modes", None)
        return modes() if modes else {}

    async def call(self, tool: ToolCall, host: str, trace: GenerationTrace) -> str:
        args = tool.arguments
        try:
            if "db_host" in args and args["db_host"] != host:
                raise SQLGuardError("문항에 지정된 호스트만 조회할 수 있습니다.")
            if not isinstance(sql := args.get("sql"), str):
                raise SQLGuardError("sql은 문자열이어야 합니다.")
            query = prepare_solver_sql(sql)
        except SQLGuardError as exc:
            trace.run_sql.append(SQLToolTrace(tool.id, "policy_block"))
            return f"정책 차단: {exc}"
        executions = sum(entry.status in {"ok", "error"} for entry in trace.run_sql)
        if executions >= self.limits.max_sql_calls:
            trace.run_sql.append(SQLToolTrace(tool.id, "budget"))
            return "실행 횟수 한도에 도달했습니다. 최종 SQL을 제출하세요."
        started = perf_counter()
        try:
            result = await asyncio.get_running_loop().run_in_executor(self._workers, self.executor.execute, host, query)
        except asyncio.CancelledError:
            trace.run_sql.append(SQLToolTrace(tool.id, "error", elapsed_ms=(perf_counter() - started) * 1000))
            raise
        except Exception as exc:
            result = execution_error(exc, self._redact, (perf_counter() - started) * 1000, first_line=True)
        if not result.ok:
            trace.run_sql.append(SQLToolTrace(tool.id, "error", elapsed_ms=result.ms))
            category = result.error_category or result.error_type or "other"
            lines = mask_secrets(result.error or "", redact=self._redact).splitlines()
            first_line = lines[0].removeprefix(f"{category}: ") if lines else ""
            return _shorten(f"{category}: {first_line}", _RESPONSE_LIMIT)

        row_count = result.row_count if result.row_count is not None else len(result.rows)
        preview, truncated = self._preview(result, row_count)
        trace.run_sql.append(SQLToolTrace(tool.id, "ok", row_count, result.ms, truncated))
        return preview

    def _preview(self, result: ExecResult, row_count: int) -> tuple[str, bool]:
        truncated = row_count > len(result.rows) or row_count > self.limits.preview_rows

        def cell(value: object) -> str | None:
            nonlocal truncated
            text = preview_cell(value, self._redact)
            truncated |= text is not None and text.endswith("…")
            return text

        columns = _fit_json_values((
            {"name": cell(name), "type": cell(result.column_types[index]) if index < len(result.column_types) else None}
            for index, name in enumerate(result.columns)
        ), _RESPONSE_LIMIT // 3)
        truncated |= len(columns) < len(result.columns)
        rows: list[list[str | None]] = []
        payload = {"columns": columns, "rows": rows, "summary": f"총 {row_count}행"}
        remaining = _RESPONSE_LIMIT - len(_json(payload))
        for row in result.rows[:self.limits.preview_rows]:
            if remaining < 2:
                truncated = True
                break
            values = _fit_json_values(map(cell, row[:len(columns)]), remaining)
            truncated |= len(values) < len(result.columns)
            rows.append(values)
            remaining -= len(_json(values)) + 2
        return _json(payload), truncated
