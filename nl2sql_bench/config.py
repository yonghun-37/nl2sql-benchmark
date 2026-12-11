import os
import re
from collections.abc import Collection, Iterator, Mapping
from dataclasses import asdict, dataclass, field, fields, is_dataclass, replace
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit, urlunsplit

import yaml


_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_ENV_REFERENCE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
_SECRET_FIELDS = {"password", "api_key", "token", "access_token", "authorization"}
_URL_FIELDS = {"base_url", "url"}
MCP_TRANSPORTS = ("auto", "streamable_http", "sse")
CLICKHOUSE_SETTINGS_MODES = ("auto", "send", "none")
CLICKHOUSE_DEFAULT_ACCOUNT_WARNING = "ClickHouse 계정이 설정되지 않아 기본값(default/빈 비밀번호)으로 접속합니다"
type ClickHouseSources = tuple[tuple[str, str], ...]


class ConfigError(ValueError):
    """A configuration could not be loaded."""


def validate_mcp_transport(value: object) -> None:
    if value not in MCP_TRANSPORTS:
        raise ConfigError("mcp.transport must be auto, streamable_http, or sse")


class _UnresolvedEnv(str):
    missing: tuple[str, ...]

    def __new__(cls, value: str, missing: tuple[str, ...]) -> "_UnresolvedEnv":
        instance = super().__new__(cls, value)
        instance.missing = missing
        return instance

    def __getnewargs__(self) -> tuple[str, tuple[str, ...]]:
        return str(self), self.missing


def require_resolved(value: object) -> None:
    """Check the configuration values a consumer is about to use."""
    if isinstance(value, _UnresolvedEnv):
        variables = ", ".join(value.missing)
        label = "variable" if len(value.missing) == 1 else "variables"
        raise ConfigError(f"Missing environment {label} {variables}")
    if is_dataclass(value) and not isinstance(value, type):
        for attribute in fields(value):
            require_resolved(getattr(value, attribute.name))
    elif isinstance(value, Mapping):
        for item in value.values():
            require_resolved(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            require_resolved(item)


@dataclass
class DatasetConfig:
    path: str = ""
    field_map: dict[str, str] = field(default_factory=dict)
    split: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.path, str):
            raise ConfigError("dataset.path must be a string")
        if not isinstance(self.field_map, dict) or any(
            not isinstance(key, str) or not isinstance(value, str) or not value.strip()
            for key, value in self.field_map.items()
        ):
            raise ConfigError("dataset.field_map must map field names to non-empty strings")


@dataclass
class ClickHouseProfile:
    port: int = 8123
    username: str = "default"
    password: str = field(default="", repr=False)
    database: str = "default"
    secure: bool = False
    settings_mode: str = "auto"
    use_env_proxy: bool = True

    def __post_init__(self) -> None:
        if type(self.secure) is str and self.secure.lower() in {"true", "false"}:
            self.secure = self.secure.lower() == "true"
        if not isinstance(self.settings_mode, _UnresolvedEnv) and self.settings_mode not in CLICKHOUSE_SETTINGS_MODES:
            raise ConfigError("clickhouse.settings_mode must be auto, send, or none")
        if not isinstance(self.use_env_proxy, _UnresolvedEnv) and type(self.use_env_proxy) is not bool:
            raise ConfigError("clickhouse.use_env_proxy must be a boolean")


@dataclass
class ClickHouseConfig:
    default: ClickHouseProfile = field(default_factory=ClickHouseProfile)
    hosts: dict[str, dict[str, str | int | bool]] = field(default_factory=dict, repr=False)
    max_execution_time: int = 30
    max_result_rows: int = 100_000
    default_sources: ClickHouseSources = field(default=(), repr=False)
    host_sources: dict[str, ClickHouseSources] = field(default_factory=dict, repr=False)

    def profile_for(self, host: str) -> ClickHouseProfile:
        """Return the defaults with the host's overrides applied."""
        return replace(self.default, **self.hosts.get(host, {}))

    def profile_sources(self, host: str | None = None) -> dict[str, str]:
        sources = dict.fromkeys(_CLICKHOUSE_PROFILE_FIELDS, "기본값")
        sources.update(self.default_sources)
        if host is not None:
            sources.update(self.host_sources.get(host, ()))
        return sources

    def account_warning(self, host: str | None = None) -> str | None:
        profile = self.default if host is None else self.profile_for(host)
        sources = self.profile_sources(host)
        if profile.username == "default" and profile.password == "" and (
            sources["username"] == "기본값" or sources["password"] == "기본값"
        ):
            return CLICKHOUSE_DEFAULT_ACCOUNT_WARNING
        return None


_CLICKHOUSE_PROFILE_FIELDS = tuple(attribute.name for attribute in fields(ClickHouseProfile))


@dataclass
class VESConfig:
    enabled: bool = True
    repeats: int = 3

    def __post_init__(self) -> None:
        if type(self.enabled) is not bool:
            raise ConfigError("scoring.ves.enabled must be a boolean")
        if type(self.repeats) is not int or not 1 <= self.repeats <= 10:
            raise ConfigError("scoring.ves.repeats must be an integer between 1 and 10")


@dataclass
class ScoringConfig:
    float_tol: float = 1e-6
    strict_order: str = "auto"
    difficulty_weights: dict[str, float] = field(
        default_factory=lambda: {"easy": 1, "medium": 2, "hard": 3}
    )

    gold_source: str = "auto"
    ves: VESConfig = field(default_factory=VESConfig)

    def __post_init__(self) -> None:
        if not isinstance(self.difficulty_weights, Mapping):
            raise ConfigError("scoring.difficulty_weights must be a mapping")


@dataclass
class LLMConfig:
    provider: str
    model: str
    base_url: str | None = None
    api_key: str | None = field(default=None, repr=False)
    temperature: float | None = None
    extra: dict[str, Any] = field(default_factory=dict, repr=False)
    headers: dict[str, str] = field(default_factory=dict, repr=False)
    api_key_optional: bool = False
    use_env_proxy: bool = True

    def __post_init__(self) -> None:
        if type(self.use_env_proxy) is not bool:
            raise ConfigError("llm.use_env_proxy must be a boolean")


@dataclass
class MCPConfig:
    url: str
    token: str | None = field(default=None, repr=False)
    tool_allowlist: list[str] | None = None
    tool_denylist: list[str] = field(default_factory=list)
    auth: str = "bearer"
    transport: str = "auto"
    use_env_proxy: bool = True

    def __post_init__(self) -> None:
        validate_mcp_transport(self.transport)
        if type(self.use_env_proxy) is not bool:
            raise ConfigError("mcp.use_env_proxy must be a boolean")


@dataclass
class SystemConfig:
    name: str
    type: str
    llm: LLMConfig
    prompt: str | None = None
    mcp: MCPConfig | None = None
    max_steps: int = 15
    schema_file: str | None = None
    item_timeout_s: float = 300
    mcp_servers: dict[str, MCPConfig] = field(default_factory=dict)
    _prompt_text: str | None = field(default=None, init=False, repr=False)
    _reference_date: str = field(default="", init=False, repr=False)


@dataclass
class TraceConfig:
    max_chars: int = 20_000


@dataclass
class Config:
    dataset: DatasetConfig = field(default_factory=DatasetConfig)
    clickhouse: ClickHouseConfig = field(default_factory=ClickHouseConfig)
    scoring: ScoringConfig = field(default_factory=ScoringConfig)
    systems: list[SystemConfig] = field(default_factory=list)
    concurrency: int = 4
    trace: TraceConfig = field(default_factory=TraceConfig)
    question_presets: list[dict[str, Any]] = field(default_factory=list)

    def masked_dump(self) -> dict[str, Any]:
        """Return a copy suitable for writing to benchmark metadata."""
        values = asdict(self)
        values["clickhouse"].pop("default_sources")
        values["clickhouse"].pop("host_sources")
        for system in values["systems"]:
            del system["_prompt_text"], system["_reference_date"]
        return mask_secrets(values, redact=secret_pattern(values))


def _read_dotenv(path: Path) -> dict[str, str]:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeError):
        raise ConfigError(f"Could not read environment file {path}") from None

    variables: dict[str, str] = {}
    for line_number, line in enumerate(lines, start=1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        name, separator, value = line.removeprefix("export ").partition("=")
        name = name.strip()
        if not separator or not _ENV_NAME.fullmatch(name):
            raise ConfigError(f"Invalid environment assignment on line {line_number} in {path}")
        value = value.strip()
        if value.startswith(("'", '"')):
            value, closing_quote, trailing = value[1:].partition(value[0])
            if not closing_quote or (trailing.strip() and not trailing.lstrip().startswith("#")):
                raise ConfigError(f"Invalid quoted value on line {line_number} in {path}")
        else:
            value = re.split(r"(?:^|\s)#", value, maxsplit=1)[0].rstrip()
        variables[name] = value
    return variables


def _substitute_env(value: Any, variables: dict[str, str]) -> Any:
    if isinstance(value, str):
        missing: dict[str, None] = {}

        def resolve(match: re.Match[str]) -> str:
            name = match.group(1)
            if name in variables:
                return variables[name]
            missing[name] = None
            return match.group(0)

        substituted = _ENV_REFERENCE.sub(resolve, value)
        return _UnresolvedEnv(substituted, tuple(missing)) if missing else substituted
    if isinstance(value, dict):
        return {key: _substitute_env(item, variables) for key, item in value.items()}
    if isinstance(value, list):
        return [_substitute_env(item, variables) for item in value]
    return value


def _secret_values(value: object) -> Iterator[str]:
    """Yield resolved credentials that may also appear in free-form text."""
    if isinstance(value, dict):
        for key, item in value.items():
            field_name = key.lower() if isinstance(key, str) else ""
            if field_name == "headers" and isinstance(item, Mapping):
                for name, header in item.items():
                    if not isinstance(header, str) or not header or isinstance(header, _UnresolvedEnv) or header == "***":
                        continue
                    yield header
                    if isinstance(name, str) and name.lower() == "authorization":
                        scheme, _, credential = header.partition(" ")
                        if scheme.lower() in {"bearer", "basic"} and credential.strip():
                            yield credential.strip()
            elif isinstance(item, str) and not isinstance(item, _UnresolvedEnv):
                if field_name in _SECRET_FIELDS and item:
                    if item != "***":
                        yield item
                elif field_name in _URL_FIELDS:
                    try:
                        url = urlsplit(item)
                    except ValueError:
                        continue
                    if url.password:
                        yield url.password
                        yield unquote(url.password)
                    for name, token in parse_qsl(url.query):
                        if name.lower() in _SECRET_FIELDS and token:
                            yield token
            else:
                yield from _secret_values(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _secret_values(item)


def secret_pattern(value: object) -> re.Pattern[str] | None:
    secrets = sorted(set(_secret_values(value)), key=len, reverse=True)
    return re.compile("|".join(map(re.escape, secrets))) if secrets else None


def _mask_url(value: str) -> str:
    try:
        url = urlsplit(value)
    except ValueError:
        return "***"
    query = parse_qsl(url.query, keep_blank_values=True)
    if not url.username and not url.password and not any(key.lower() in _SECRET_FIELDS for key, _ in query):
        return value
    masked_query = urlencode([(key, "***" if key.lower() in _SECRET_FIELDS else item) for key, item in query])
    return urlunsplit(url._replace(netloc=url.netloc.rsplit("@", 1)[-1], query=masked_query))


def mask_secrets(
    value: Any, *, redact: re.Pattern[str] | None = None, redact_keys: bool = False,
    label_maps: Collection[str] = (), mask_fields: bool = True,
) -> Any:
    """Copy serialized metadata with credential fields redacted."""
    def mask(item: Any, *, labels: bool = False) -> Any:
        if isinstance(item, dict):
            masked = {}
            for key, child in item.items():
                field_name = key.lower() if mask_fields and not labels and isinstance(key, str) else ""
                if field_name in _SECRET_FIELDS:
                    masked[key] = "***"
                    continue
                if field_name == "headers" and isinstance(child, dict):
                    masked[key] = {
                        redact.sub("***", name) if redact_keys and redact and isinstance(name, str) else name: "***"
                        for name in child
                    }
                    continue
                if field_name in _URL_FIELDS and isinstance(child, str):
                    child = _mask_url(child)
                name = redact.sub("***", key) if redact_keys and redact and isinstance(key, str) else key
                masked[name] = mask(child, labels=field_name in label_maps)
            return masked
        if isinstance(item, (list, tuple)):
            return [mask(child) for child in item]
        if isinstance(item, str):
            return redact.sub("***", item) if redact else str(item)
        return item

    return mask(value)


def _load_clickhouse(default: dict[str, Any] | None = None, **options: Any) -> ClickHouseConfig:
    defaults = {key: options.pop(key) for key in ("settings_mode", "use_env_proxy") if key in options}
    defaults.update({} if default is None else default)
    profile = ClickHouseProfile(**defaults)
    config = ClickHouseConfig(default=profile, **options)
    if not isinstance(config.hosts, dict):
        raise ConfigError("clickhouse.hosts must map host names to profile overrides")
    config.default_sources = tuple((key, "YAML") for key in defaults)
    for host, overrides in config.hosts.items():
        config.profile_for(host)
        config.host_sources[host] = tuple((key, "YAML") for key in overrides)
    return config


def _load_system(
    llm: dict[str, Any], mcp: dict[str, Any] | None = None, *, resolve: bool, **options: Any
) -> SystemConfig:
    from nl2sql_bench.settings import normalize_secret

    for section, key in ((llm, "api_key"), (mcp, "token")):
        if not isinstance(section, dict):
            continue
        value = section.get(key)
        if isinstance(value, str) and not isinstance(value, _UnresolvedEnv) and (
            resolve or not _ENV_REFERENCE.search(value)
        ):
            section[key] = normalize_secret(value, bearer=key == "token")
    return SystemConfig(
        llm=LLMConfig(**llm),
        mcp=MCPConfig(**mcp) if mcp is not None else None,
        **options,
    )


def resolve_env(value: Any, *, env_file: str | Path | None = ".env") -> Any:
    variables = _read_dotenv(Path(env_file)) if env_file is not None else {}
    variables.update(os.environ)
    return _substitute_env(value, variables)


def load_config(
    path: str | Path, *, env_file: str | Path | None = ".env", resolve: bool = True,
    defer_dataset: bool = False,
) -> Config:
    """Load YAML with optional dotenv defaults overridden by the process environment."""
    try:
        values = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    except yaml.MarkedYAMLError as exc:
        location = f" on line {exc.problem_mark.line + 1}" if exc.problem_mark else ""
        raise ConfigError(f"Invalid YAML{location} in {path}") from None
    except yaml.YAMLError:
        raise ConfigError(f"Invalid YAML in {path}") from None
    except (OSError, UnicodeError):
        raise ConfigError(f"Could not read config file {path}") from None

    if not isinstance(values, dict) or ("dataset" not in values and not defer_dataset):
        raise ConfigError("Config must be a mapping with a dataset section")

    raw_dataset = values.pop("dataset", {}) if defer_dataset else None
    sections = resolve_env(values, env_file=env_file) if resolve else values
    try:
        dataset = DatasetConfig(**(raw_dataset if defer_dataset else sections.pop("dataset")))
        clickhouse = _load_clickhouse(**sections.pop("clickhouse", {}))
        scoring_options = sections.pop("scoring", {})
        scoring = ScoringConfig(**{**scoring_options, "ves": VESConfig(**scoring_options.get("ves", {}))})
        trace = TraceConfig(**sections.pop("trace", {}))
        system_sections = sections.pop("systems", [])
        if not isinstance(system_sections, list):
            raise ConfigError("systems must be a list")
        systems = [_load_system(**system, resolve=resolve) for system in system_sections]
        presets = sections.get("question_presets", [])
        if not isinstance(presets, list) or any(not isinstance(preset, dict) for preset in presets):
            raise ConfigError("question_presets must be a list of objects")
        return Config(
            dataset=dataset, clickhouse=clickhouse, scoring=scoring, systems=systems, trace=trace,
            **sections,
        )
    except TypeError:
        raise ConfigError(f"Invalid config structure in {path}") from None
