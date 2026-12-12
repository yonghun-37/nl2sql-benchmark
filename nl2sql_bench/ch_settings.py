from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass, replace
from typing import Any

from nl2sql_bench.config import (
    CLICKHOUSE_SETTINGS_MODES, ClickHouseConfig, ClickHouseProfile, ConfigError, require_resolved, resolve_env,
)


type ProfileValues = dict[str, str | int | bool]
type Record = dict[str, Any]


@dataclass
class SolverProfile(ClickHouseProfile):
    host: str | None = None


def profile_patch(value: object, *, partial: bool = False, solver: bool = False) -> dict[str, str | int | bool | None]:
    if not isinstance(value, dict):
        raise ConfigError("ClickHouse 프로필은 필드와 값의 매핑이어야 합니다")
    for field, setting in value.items():
        if field not in {"port", "username", "password", "database", "secure", "settings_mode", "use_env_proxy"} and (
            field != "host" or not solver
        ):
            raise ConfigError("알 수 없는 ClickHouse 프로필 필드입니다")
        if partial and setting is None:
            continue
        valid = False
        if field == "port":
            valid = type(setting) is int and 1 <= setting <= 65535
        elif field in {"secure", "use_env_proxy"}:
            valid = type(setting) is bool
        elif field == "settings_mode":
            valid = setting in CLICKHOUSE_SETTINGS_MODES
        elif isinstance(setting, str):
            valid = field == "password" or bool(setting.strip())
        if not valid:
            raise ConfigError(f"ClickHouse 프로필의 {field} 값을 확인하세요")
    return value


def read_profiles(value: object, *, solver: bool = False) -> tuple[ProfileValues, dict[str, ProfileValues]]:
    if not isinstance(value, dict) or set(value) - {"default", "hosts"}:
        raise ConfigError("ClickHouse 설정에는 default와 hosts만 사용할 수 있습니다")
    hosts = value.get("hosts", {})
    if not isinstance(hosts, dict) or any(not isinstance(host, str) or not host for host in hosts):
        raise ConfigError("ClickHouse 호스트별 프로필을 확인하세요")
    default = profile_patch(value.get("default", {}), solver=solver)
    profiles = {host: profile_patch(profile, solver=solver) for host, profile in hosts.items()}
    return default, profiles


def merge_clickhouse(yaml: ClickHouseConfig, value: object) -> ClickHouseConfig:
    raw_default, raw_hosts = read_profiles(value, solver=isinstance(yaml.default, SolverProfile))
    resolved = resolve_env({"default": raw_default, "hosts": raw_hosts})
    defaults = resolved["default"]
    hosts = {}
    sources = {}
    for host in yaml.hosts.keys() | raw_hosts.keys():
        saved = resolved["hosts"].get(host, {})
        inherited = {key: item for key, item in yaml.hosts.get(host, {}).items() if key not in defaults}
        hosts[host] = {**inherited, **saved}
        host_sources = {**dict.fromkeys(inherited, "YAML"), **dict.fromkeys(saved, "설정")}
        sources[host] = tuple(host_sources.items())
    default_sources = dict(yaml.default_sources)
    default_sources.update(dict.fromkeys(defaults, "설정"))
    return replace(
        yaml, default=replace(yaml.default, **defaults), hosts=hosts,
        default_sources=tuple(default_sources.items()), host_sources=sources,
    )


def public_clickhouse(yaml: ClickHouseConfig, value: object, counts: Mapping[str, int]) -> Record:
    solver = isinstance(yaml.default, SolverProfile)
    default, hosts = read_profiles(value, solver=solver)
    effective = merge_clickhouse(yaml, value)

    def safe(profile: ProfileValues) -> ProfileValues:
        return {key: item for key, item in profile.items() if key != "password"}

    def describe(host: str | None, overrides: ProfileValues) -> Record:
        profile = effective.default if host is None else effective.profile_for(host)
        sources = effective.profile_sources(host)
        password_source = sources.pop("password")
        result = {
            "values": safe(asdict(profile)), "overrides": safe(overrides),
            "sources": sources, "password_source": password_source,
            "password_set": bool(profile.password), "password_override": "password" in overrides,
            "warning": None if solver else effective.account_warning(host),
        }
        if solver:
            result["configured"] = solver_account_ready(effective, host)
            sources.setdefault("host", "문항 호스트")
        return result

    return {
        "default": describe(None, default),
        "hosts": {
            host: {**describe(host, hosts.get(host, {})), "count": counts.get(host, 0)}
            for host in sorted(counts.keys() | hosts.keys() | yaml.hosts.keys())
        },
    }


def account_warnings(config: ClickHouseConfig, hosts: Iterable[str]) -> dict[str, str]:
    return {host: warning for host in sorted(set(hosts)) if (warning := config.account_warning(host))}


def solver_account_ready(config: ClickHouseConfig, host: str | None) -> bool:
    if config.profile_sources(host)["username"] != "설정":
        return False
    try:
        require_resolved(config.default if host is None else config.profile_for(host))
    except ConfigError:
        return False
    return True


def require_solver_accounts(config: ClickHouseConfig, hosts: Iterable[str]) -> None:
    missing = sorted(host for host in set(hosts) if not solver_account_ready(config, host))
    if missing:
        raise ConfigError("문제 풀이용 계정의 설정을 확인하세요. 해당 호스트: " + ", ".join(missing))
