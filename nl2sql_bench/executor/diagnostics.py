from collections.abc import Sequence
from dataclasses import asdict

from nl2sql_bench.config import Config, ConfigError, mask_secrets, secret_pattern
from nl2sql_bench.executor.clickhouse import ClickHouseExecutor
from nl2sql_bench.executor.errors import execution_error
from nl2sql_bench.types import ExecResult, GoldenItem


_HINTS = {
    "connect": "IP·포트와 연결을 확인하세요. HTTP 포트는 8123, TLS는 8443입니다. "
               "9000과 9440은 네이티브 포트입니다. 프록시를 쓰면 NO_PROXY에 DB IP를 추가하세요.",
    "tls": "포트와 secure 설정, 서버 인증서의 호스트 이름과 인증서 신뢰 설정을 확인하세요.",
    "auth": "사용자와 비밀번호를 확인하세요 (CH_USER, CH_PASSWORD 또는 ClickHouse 연결 프로필).",
    "readonly_settings": "읽기 전용 계정이라 쿼리 설정을 바꿀 수 없습니다. "
                         "settings_mode auto가 자동으로 전환합니다. 읽기 전용 계정은 none도 사용할 수 있습니다.",
    "unknown_table": "기본 DB와 테이블 이름을 확인하세요. hosts 프로필의 database를 골든 SQL에 맞추세요.",
    "unknown_database": "기본 DB 이름을 확인하세요. hosts 프로필의 database를 골든 SQL에 맞추세요.",
    "unknown_column": "SQL 컬럼 이름을 확인하세요. 정답 SQL이면 골든셋을 확인하세요.",
    "syntax": "SQL 문법을 확인하세요. 정답 SQL이면 골든셋을 확인하세요.",
    "timeout": "DB 응답과 실행 시간을 확인하세요 (max_execution_time).",
    "too_many_rows": "쿼리 결과 행 수와 max_result_rows 설정을 확인하세요.",
    "memory": "ClickHouse 쿼리와 메모리 제한을 확인하세요.",
    "guard": "단일 읽기 전용 SELECT 또는 WITH 쿼리인지 확인하세요.",
    "other": "ClickHouse 연결 설정과 서버 메시지를 확인하세요.",
}


def _failure(result: ExecResult) -> str:
    code = f" (코드 {result.error_code})" if result.error_code is not None else ""
    name = f" {result.error_name}" if result.error_name else ""
    return f"실패{code}{name} · {result.error} · {_HINTS.get(result.error_category or 'other', _HINTS['other'])}"


def check_clickhouse(
    config: Config, host: str, items: Sequence[GoldenItem], sample: int, *, executor: ClickHouseExecutor | None = None,
) -> tuple[str, bool]:
    sources = asdict(config)
    redact = secret_pattern(sources)
    if executor is None:
        executor = ClickHouseExecutor(config.clickhouse, secret_sources=sources)
    profile = config.clickhouse.profile_for(host)
    display_host = mask_secrets({"url": host if "://" in host else f"//{host}"})["url"].removeprefix("//")
    try:
        proxy = "사용" if executor.proxy_in_effect(host) else "미사용"
    except ConfigError:
        proxy = "확인할 수 없음"
    lines = [
        f"[{display_host}]",
        f"  호스트 {display_host} · 포트 {profile.port} · TLS {'켜짐' if profile.secure else '꺼짐'}"
        f" · 사용자 {profile.username} · DB {profile.database} · 프록시 {proxy}",
    ]
    if warning := config.clickhouse.account_warning(host):
        lines.append(f"  {warning}")
    identity, connection_error, settings_error = executor.connection_probe(host)
    selected = [item for item in items if item.db_host == host][:sample]
    if connection_error is not None:
        lines.extend([
            f"  연결 {_failure(connection_error)}",
            f"  요약 · 연결 실패 · 설정 및 정답 SQL {len(selected)}개 점검 생략",
        ])
        return mask_secrets("\n".join(lines), redact=redact), False

    assert identity is not None
    version, user, database, readonly = identity
    lines.append(f"  연결 성공 · 버전 {version} · 사용자 {user} · DB {database} · readonly={readonly}")
    lines.append(f"  설정 전송 {'성공' if settings_error is None else _failure(settings_error)}")
    readonly_account = str(readonly).isdigit() and int(str(readonly)) >= 1
    settings_ok = settings_error is None or (
        settings_error.error_category == "readonly_settings" and readonly_account and profile.settings_mode in {"auto", "none"}
    )
    if profile.settings_mode == "none" and not readonly_account:
        settings_ok = False
        lines.append("  settings_mode=none은 읽기 전용 계정에서만 허용됩니다.")

    success_count = 0
    for item in selected:
        try:
            result = executor.execute(host, item.gold_sql)
        except ConfigError as exc:
            result = execution_error(exc, redact)
        if result.ok:
            success_count += 1
        lines.append(f"  정답 {item.id} · {'성공' if result.ok else _failure(result)}")
    mode = executor.effective_modes().get(host)
    mode_summary = f" · 유효 모드 {mode}" if mode else ""
    failed = len(selected) - success_count
    lines.append(f"  요약 · 연결 성공 · 정답 성공 {success_count}개 / 실패 {failed}개{mode_summary}")
    return mask_secrets("\n".join(lines), redact=redact), settings_ok and not failed
