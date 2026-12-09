import os
import re
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field, fields, is_dataclass, replace
from pathlib import Path
from typing import Any

import yaml


_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_ENV_REFERENCE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
_SECRET_FIELDS = {"password", "api_key", "token"}


class ConfigError(ValueError):
    """A configuration could not be loaded."""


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
    path: str
    field_map: dict[str, str] = field(default_factory=dict)
    split: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.path, str) or not self.path.strip():
            raise ConfigError("dataset.path must be a non-empty string")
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


@dataclass
class ClickHouseConfig:
    default: ClickHouseProfile = field(default_factory=ClickHouseProfile)
    hosts: dict[str, dict[str, str | int | bool]] = field(default_factory=dict, repr=False)
    max_execution_time: int = 30
    max_result_rows: int = 100_000

    def profile_for(self, host: str) -> ClickHouseProfile:
        """Return the defaults with the host's overrides applied."""
        return replace(self.default, **self.hosts.get(host, {}))


@dataclass
class ScoringConfig:
    float_tol: float = 1e-6
    strict_order: str = "auto"
    difficulty_weights: dict[str, float] = field(
        default_factory=lambda: {"easy": 1, "medium": 2, "hard": 3}
    )


@dataclass
class LLMConfig:
    provider: str
    model: str
    base_url: str | None = None
    api_key: str | None = field(default=None, repr=False)
    temperature: float | None = None


@dataclass
class MCPConfig:
    url: str
    token: str | None = field(default=None, repr=False)
    tool_allowlist: list[str] | None = None
    tool_denylist: list[str] = field(default_factory=list)


@dataclass
class SystemConfig:
    name: str
    type: str
    llm: LLMConfig
    prompt: str | None = None
    mcp: MCPConfig | None = None
    max_steps: int = 15


@dataclass
class Config:
    dataset: DatasetConfig
    clickhouse: ClickHouseConfig = field(default_factory=ClickHouseConfig)
    scoring: ScoringConfig = field(default_factory=ScoringConfig)
    systems: list[SystemConfig] = field(default_factory=list)
    concurrency: int = 4

    def masked_dump(self) -> dict[str, Any]:
        """Return a copy suitable for writing to benchmark metadata."""
        return mask_secrets(asdict(self))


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


def mask_secrets(value: Any) -> Any:
    """Copy serialized metadata with credential fields redacted."""
    if isinstance(value, dict):
        return {
            key: "***"
            if isinstance(key, str) and key.lower() in _SECRET_FIELDS
            else mask_secrets(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [mask_secrets(item) for item in value]
    if isinstance(value, _UnresolvedEnv):
        return str(value)
    return value


def _load_clickhouse(
    default: dict[str, Any] | None = None, **options: Any
) -> ClickHouseConfig:
    profile = ClickHouseProfile(**default) if default is not None else ClickHouseProfile()
    config = ClickHouseConfig(default=profile, **options)
    if not isinstance(config.hosts, dict):
        raise ConfigError("clickhouse.hosts must map host names to profile overrides")
    for host in config.hosts:
        config.profile_for(host)
    return config


def _load_system(
    llm: dict[str, Any], mcp: dict[str, Any] | None = None, **options: Any
) -> SystemConfig:
    return SystemConfig(
        llm=LLMConfig(**llm),
        mcp=MCPConfig(**mcp) if mcp is not None else None,
        **options,
    )


def load_config(path: str | Path, *, env_file: str | Path | None = ".env") -> Config:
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

    if not isinstance(values, dict) or "dataset" not in values:
        raise ConfigError("Config must be a mapping with a dataset section")

    variables = _read_dotenv(Path(env_file)) if env_file is not None else {}
    variables.update(os.environ)
    sections = _substitute_env(values, variables)
    try:
        dataset = DatasetConfig(**sections.pop("dataset"))
        clickhouse = _load_clickhouse(**sections.pop("clickhouse", {}))
        scoring = ScoringConfig(**sections.pop("scoring", {}))
        system_sections = sections.pop("systems", [])
        if not isinstance(system_sections, list):
            raise ConfigError("systems must be a list")
        systems = [_load_system(**system) for system in system_sections]
        return Config(
            dataset=dataset, clickhouse=clickhouse, scoring=scoring, systems=systems, **sections
        )
    except TypeError:
        raise ConfigError(f"Invalid config structure in {path}") from None
