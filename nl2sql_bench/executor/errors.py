import logging
import re
import socket
import ssl
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from re import Pattern

from clickhouse_connect.driver.exceptions import Error

from nl2sql_bench.config import mask_secrets
from nl2sql_bench.executor.guard import SQLGuardError
from nl2sql_bench.types import ExecResult


_CATEGORIES = {
    "auth": ({192, 193, 194, 516}, {"AUTHENTICATION_FAILED", "UNKNOWN_USER", "WRONG_PASSWORD", "REQUIRED_PASSWORD"}),
    "readonly_settings": ({164, 472}, {"READONLY", "READONLY_SETTING"}),
    "unknown_table": ({60}, {"UNKNOWN_TABLE"}),
    "unknown_database": ({81}, {"UNKNOWN_DATABASE"}),
    "unknown_column": ({47}, {"UNKNOWN_IDENTIFIER", "UNKNOWN_COLUMN"}),
    "syntax": ({62}, {"SYNTAX_ERROR"}),
    "timeout": ({159, 209}, {"TIMEOUT_EXCEEDED", "SOCKET_TIMEOUT"}),
    "too_many_rows": ({158, 396}, {"TOO_MANY_ROWS", "TOO_MANY_ROWS_OR_BYTES"}),
    "memory": ({241}, {"MEMORY_LIMIT_EXCEEDED"}),
    "connect": ({198, 210, 217}, {"DNS_ERROR", "NETWORK_ERROR", "CLIENT_HAS_CONNECTED_TO_WRONG_PORT"}),
}
_BODY_CODE = re.compile(r"\bCode:\s*(\d{1,9})\b", re.IGNORECASE)
_HTTP_STATUS = re.compile(r"\bHTTP (?:driver received HTTP )?status\s+(\d{3})\b", re.IGNORECASE)
_ERROR_NAME = re.compile(r"[A-Z][A-Z0-9_]{0,100}\Z")
_LOG_REDACTION: ContextVar[Pattern[str] | None] = ContextVar("clickhouse_log_redaction", default=None)


class _DriverLogFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        redact = _LOG_REDACTION.get()
        if redact is not None:
            record.msg = redact.sub("***", record.getMessage())
            record.args = ()
            # Exception tracebacks can contain raw server and proxy responses.
            record.exc_info = None
            record.exc_text = None
        return True


for _logger_name in (
    "clickhouse_connect.driver._backend.http_sync", "clickhouse_connect.driver._backend.orchestration",
    "clickhouse_connect.driver.httputil", "urllib3.connectionpool",
):
    logging.getLogger(_logger_name).addFilter(_DriverLogFilter())


@contextmanager
def protect_driver_logs(redact: Pattern[str] | None) -> Iterator[None]:
    token = _LOG_REDACTION.set(redact)
    try:
        yield
    finally:
        _LOG_REDACTION.reset(token)


def _causes(error: BaseException) -> Iterator[BaseException]:
    seen: set[int] = set()
    while id(error) not in seen:
        seen.add(id(error))
        yield error
        cause = error.__cause__ or (None if error.__suppress_context__ else error.__context__)
        if cause is None:
            break
        error = cause


def error_details(error: BaseException) -> tuple[str, int | None, str | None]:
    errors = list(_causes(error))
    driver_error = next((exc for exc in errors if isinstance(exc, Error) and (exc.code or exc.name)), None)
    messages = " ".join(str(exc) for exc in errors)
    match = _BODY_CODE.search(messages)
    code = driver_error.code if driver_error and driver_error.code is not None else int(match[1]) if match else None
    name = driver_error.name if driver_error and driver_error.name and _ERROR_NAME.fullmatch(driver_error.name) else None
    if isinstance(error, SQLGuardError):
        return "guard", None, None
    for category, (codes, names) in _CATEGORIES.items():
        if code in codes or name in names:
            return category, code, name

    message = messages.lower()
    http = _HTTP_STATUS.search(message)
    status = int(http[1]) if http else None
    if ("readonly" in message or "read-only" in message) and "setting" in message:
        category = "readonly_settings"
    elif status in {401, 403} or "authentication failed" in message:
        category = "auth"
    elif any(isinstance(exc, ssl.SSLError) for exc in errors) or any(
        marker in message for marker in ("ssl", "tls", "certificate verify")
    ):
        category = "tls"
    elif status in {408, 504} or any(isinstance(exc, TimeoutError) for exc in errors) or "timed out" in message:
        category = "timeout"
    elif status in {407, 502, 503} or any(isinstance(exc, (ConnectionError, socket.gaierror)) for exc in errors) or any(
        marker in message for marker in (
            "connection refused", "failed to establish a new connection", "getaddrinfo", "name or service not known",
            "no route to host", "unreachable", "proxy", "badstatusline", "bad status line", "connection reset",
            "remote end closed", "connection closed", "nodename nor servname", "temporary failure in name resolution",
            "db_host must", "native port", "port 9000 is for", "port 9440 is for",
        )
    ):
        category = "connect"
    else:
        category = "other"
    return category, code, name


def execution_error(
    error: BaseException, redact: Pattern[str] | None, ms: float = 0, *, first_line: bool = False,
) -> ExecResult:
    category, code, name = error_details(error)
    message = str(error)
    if message == "Error executing HTTP request" and error.__cause__ is not None:
        message = str(error.__cause__) or message
    message = mask_secrets(message or type(error).__name__, redact=redact)
    if first_line:
        message = next(iter(message.splitlines()), "")
    message = " ".join(message.split())
    return ExecResult(
        False, ms=ms, error=f"{category}: {message}"[:500],
        error_type="timeout" if category == "timeout" else "pred_error",
        error_code=code, error_name=mask_secrets(name, redact=redact), error_category=category,
    )
