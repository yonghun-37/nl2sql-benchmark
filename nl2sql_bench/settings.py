import json
import os
import re
from base64 import urlsafe_b64decode
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any, NoReturn
from urllib.parse import urlsplit

from nl2sql_bench.config import (
    ConfigError, load_config, mask_secrets, require_resolved, resolve_env, secret_pattern, validate_mcp_transport,
)
from nl2sql_bench.dataset_settings import DatasetOverrides, dataset_overrides

type Record = dict[str, Any]

DEFAULT_SETTINGS_PATH = Path(".nlb/settings.json")
DEFAULTS = {
    "temperature": 0, "max_tokens": None, "prompt_llm_only": "prompts/llm_only.md",
    "prompt_llm_mcp": "prompts/llm_mcp.md", "reference_date": "", "max_steps": 15, "item_timeout_s": 300,
}
_CONNECTION = {
    "name": "", "base_url": "", "api_key": "", "enabled": True, "model_ids": [],
    "prefix_id": "", "headers": {}, "use_env_proxy": True, "internal": False,
}
_SERVER = {
    "name": "", "url": "", "auth": "none", "token": "", "enabled": True,
    "default_tools": [], "tool_denylist": [], "transport": "auto", "use_env_proxy": True,
}
_REGISTRIES = {"connections": _CONNECTION, "mcp_servers": _SERVER}
_ENTRY_ID = re.compile(r"[A-Za-z0-9_-]+")
_ENV_REF = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
_HEADER_NAME = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
_BEARER_PREFIX = re.compile(r"^Bearer\s+", re.IGNORECASE)
_QUOTED_SECRET = re.compile(r"""(["'])(.*)\1""", re.DOTALL)
_TOKEN_CHARS = re.compile(r"[A-Za-z0-9._~+/=-]+")
_JWT_SHAPE = re.compile(r"[A-Za-z0-9_-]+\.([A-Za-z0-9_-]+)\.[A-Za-z0-9_-]+")
_JSONC_STRING_OR_COMMENT = re.compile(r'"(?:[^"\\]|\\.)*"|//[^\r\n]*')
_OPENCODE_ENV = re.compile(r"\{env:([A-Za-z_][A-Za-z0-9_]*)\}")


class SettingsEntryNotFound(ConfigError):
    """A requested registry entry does not exist."""


def normalize_secret(value: str, *, bearer: bool = True) -> str:
    """Clean a literal credential copied from another tool."""
    value = value.lstrip()
    outer = _QUOTED_SECRET.fullmatch(value.rstrip())
    if outer:
        value = outer[2].lstrip()
    if bearer:
        value = _BEARER_PREFIX.sub("", value)
    value = value.rstrip()
    if bearer and not outer and (inner := _QUOTED_SECRET.fullmatch(value)):
        value = inner[2].strip()
    if not any(char.isspace() for char in value):
        return value
    compact = re.sub(r"[ \r\n]", "", value)
    if _TOKEN_CHARS.fullmatch(compact):
        return compact
    raise ConfigError("토큰에 공백이나 줄바꿈이 섞여 있습니다")


def token_summary(token: str) -> str:
    """Describe the normalized token using unverified JWT payload claims."""
    length = f"토큰 {len(token)}자"
    match = _JWT_SHAPE.fullmatch(token)
    if match is None:
        return f"{length} · JWT 아님"
    facts = [length, "JWT"]
    payload = match[1]
    try:
        claims = json.loads(urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except (ValueError, RecursionError):
        return " · ".join(facts)
    if not isinstance(claims, dict):
        return " · ".join(facts)
    if type(exp := claims.get("exp")) in (int, float):
        try:
            expires = datetime.fromtimestamp(exp, UTC)
            local_time = expires.astimezone().strftime("%Y-%m-%d %H:%M")
        except (ValueError, OverflowError, OSError):
            pass
        else:
            expired = " (만료됨)" if expires <= datetime.now(UTC) else ""
            facts.append(f"만료 {local_time}{expired}")
    for name in ("sub", "iss"):
        if isinstance(claim := claims.get(name), str) and claim:
            text = "".join(char if char.isprintable() else " " for char in claim)
            facts.append(f"{name}={text.replace(token, '***')}")
    return " · ".join(facts)


def _reject_constant(_: str) -> NoReturn:
    raise ValueError("Non-finite numbers are invalid in settings")


def _private_directory(path: Path) -> None:
    if not path.exists():
        _private_directory(path.parent)
        path.mkdir(mode=0o700, exist_ok=True)


@contextmanager
def _write_lock(path: Path) -> Iterator[None]:
    _private_directory(path.parent)
    descriptor = os.open(path.with_name(f"{path.name}.lock"), os.O_CREAT | os.O_RDWR, 0o600)
    with os.fdopen(descriptor, "r+b"):
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(descriptor, msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield


def _write_settings(path: Path, data: Record) -> None:
    output = NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, prefix=f".{path.name}.", suffix=".tmp", delete=False,
    )
    staged = Path(output.name)
    try:
        with output:
            json.dump(data, output, ensure_ascii=True, allow_nan=False, indent=2)
            output.write("\n")
            output.flush()
            os.fsync(output.fileno())
        staged.replace(path)
    finally:
        staged.unlink(missing_ok=True)


def _next_id(entries: list[Record], name: str) -> str:
    base = re.sub(r"[^a-z0-9_-]+", "-", name.lower()).strip("-") or "entry"
    existing = {entry["id"] for entry in entries}
    entry_id = base
    suffix = 2
    while entry_id in existing:
        entry_id = f"{base}-{suffix}"
        suffix += 1
    return entry_id


def _import_settings(config_path: Path | None) -> Record:
    systems = load_config(config_path, resolve=False, defer_dataset=True).systems if config_path is not None else []
    connections: list[Record] = []
    servers: list[Record] = []

    def add(entries: list[Record], registry: str, fields: Record, name: str) -> None:
        entry = {**_REGISTRIES[registry], **fields, "id": _next_id(entries, name), "name": name}
        try:
            _validate_entry(entry, registry)
        except ConfigError:
            # Legacy configurations can use URLs and values the registry cannot store.
            return
        entries.append(entry)

    for system in systems:
        if not isinstance(system.name, str) or not system.name.strip():
            continue
        llm, mcp = system.llm, system.mcp
        if llm.provider == "openai_compat" and llm.base_url:
            fields = {
                "base_url": llm.base_url, "api_key": llm.api_key or "", "headers": llm.headers,
                "use_env_proxy": llm.use_env_proxy,
            }
            if not any(all(entry[key] == value for key, value in fields.items()) for entry in connections):
                add(connections, "connections", fields, system.name)
        if mcp is not None:
            fields = {
                "url": mcp.url, "token": mcp.token or "", "auth": mcp.auth if mcp.token else "none",
                "tool_denylist": mcp.tool_denylist, "transport": mcp.transport, "use_env_proxy": mcp.use_env_proxy,
            }
            entry = next(
                (entry for entry in servers if all(entry[key] == value for key, value in fields.items())), None,
            )
            try:
                allowed = string_list(mcp.tool_allowlist if mcp.tool_allowlist is not None else [], "tool_allowlist")
                denied = string_list(mcp.tool_denylist, "tool_denylist")
            except ConfigError:
                continue
            default_tools = [tool for tool in allowed if tool not in denied]
            if entry is None:
                add(servers, "mcp_servers", {**fields, "default_tools": default_tools}, system.name)
            else:
                entry["default_tools"] = list(dict.fromkeys([*entry["default_tools"], *default_tools]))
    return {
        "version": 1, "connections": connections, "mcp_servers": servers, "defaults": DEFAULTS.copy(),
        "question_presets": [], "dataset": dataset_overrides({}),
    }


def string_list(value: object, label: str) -> list[str]:
    if not isinstance(value, list) or any(not isinstance(item, str) or not item.strip() for item in value):
        raise ConfigError(f"{label} must be a list of non-empty strings")
    return list(dict.fromkeys(value))


def registry_entry(settings: Record, registry: str, entry_id: str) -> Record:
    for entry in settings[registry]:
        if entry["id"] == entry_id:
            return entry
    raise SettingsEntryNotFound("Settings entry not found")


def validate_url(value: str, field: str) -> None:
    try:
        url = urlsplit(value)
        valid = url.scheme in {"http", "https"} and url.hostname and not url.fragment
        url.port  # Validate an explicit port.
    except ValueError:
        valid = False
    if not valid or any(char.isspace() for char in value):
        raise ConfigError(f"{field} must be an HTTP or HTTPS URL")
    if mask_secrets({field: value})[field] != value:
        raise ConfigError(f"{field} must exclude credentials")


def _validate_entry(entry: Record, registry: str) -> None:
    for key, value in _REGISTRIES[registry].items():
        if type(entry.get(key)) is not type(value):
            raise ConfigError(f"Invalid settings field {key}")
        if isinstance(value, list):
            entry[key] = string_list(entry[key], key)
    if not entry["name"].strip():
        raise ConfigError("name must be a non-empty string")
    if not isinstance(entry["id"], str) or not _ENTRY_ID.fullmatch(entry["id"]):
        raise ConfigError("id may contain only letters, digits, hyphens, and underscores")
    url_field = "base_url" if registry == "connections" else "url"
    if not _ENV_REF.search(entry[url_field]):
        validate_url(entry[url_field], url_field)
    if registry == "connections":
        for name, value in entry["headers"].items():
            if not _HEADER_NAME.fullmatch(name) or not isinstance(value, str) or "\r" in value or "\n" in value:
                raise ConfigError("headers must map valid HTTP header names to single-line strings")
    else:
        if entry["auth"] not in {"none", "bearer"}:
            raise ConfigError("auth must be none or bearer")
        validate_mcp_transport(entry["transport"])


def public_entry(entry: Record, registry: str, redact: re.Pattern[str] | None) -> Record:
    """Return credential status without exposing the stored values."""
    key = "api_key" if registry == "connections" else "token"

    def status(value: str) -> Record:
        match = _ENV_REF.fullmatch(value)
        return {"set": bool(value), "env": mask_secrets(match[1], redact=redact) if match else None}

    fields = (_REGISTRIES[registry].keys() | {"id"}) - {key, "headers", "tool_denylist"}
    public = mask_secrets({name: entry[name] for name in sorted(fields)}, redact=redact)
    public[key] = status(entry[key])
    if registry == "connections":
        public["headers"] = {mask_secrets(name, redact=redact): status(value) for name, value in entry["headers"].items()}
    return public


class SettingsStore:
    def __init__(self, path: str | Path, config_path: str | Path | None) -> None:
        self.path = Path(path).absolute()
        self.config_path = Path(config_path).absolute() if config_path is not None else None

    def read(self) -> Record:
        """Read an existing settings file without initializing it."""
        try:
            content = self.path.read_text(encoding="utf-8")
            data = json.loads(content, parse_constant=_reject_constant) if content.strip() else {}
        except (ValueError, RecursionError):
            raise ConfigError("Settings file contains invalid JSON") from None
        if data == {}:
            data = {"version": 1}
        if not isinstance(data, dict) or type(data.get("version")) is not int or data["version"] != 1:
            raise ConfigError("Unsupported settings version. Expected version 1.")
        for key, defaults in _REGISTRIES.items():
            entries = data.get(key, [])
            if not isinstance(entries, list) or any(not isinstance(entry, dict) for entry in entries):
                raise ConfigError(f"{key} must be a list of objects")
            data[key] = [{**defaults, "id": None, **entry} for entry in entries]
            for entry in data[key]:
                _validate_entry(entry, key)
            if len({entry["id"] for entry in data[key]}) != len(data[key]):
                raise ConfigError(f"{key} contains duplicate IDs")
        defaults = data.get("defaults", {})
        presets = data.get("question_presets", [])
        if not isinstance(defaults, dict) or not isinstance(presets, list):
            raise ConfigError("Invalid settings defaults or question_presets")
        data["defaults"] = {**DEFAULTS, **defaults}
        data["question_presets"] = presets
        return data

    def load(self) -> Record:
        try:
            return self.read()
        except FileNotFoundError:
            with _write_lock(self.path):
                try:
                    return self.read()
                except FileNotFoundError:
                    data = _import_settings(self.config_path)
                    _write_settings(self.path, data)
                    return data

    def update[T](self, change: Callable[[Record], T]) -> T:
        with _write_lock(self.path):
            try:
                data = self.read()
            except FileNotFoundError:
                data = _import_settings(self.config_path)
            result = change(data)
            _write_settings(self.path, data)
            return result

    def clickhouse(self, *, solver: bool = False) -> Record:
        """Read connection overrides without initializing settings for CLI-only users."""
        from nl2sql_bench.ch_settings import read_profiles

        try:
            value = self.read().get("solver_clickhouse" if solver else "clickhouse", {})
        except FileNotFoundError:
            return {}
        read_profiles(value, solver=solver)
        return value

    def dataset(self) -> DatasetOverrides:
        try:
            return dataset_overrides(self.read().get("dataset", {}))
        except FileNotFoundError:
            return dataset_overrides({})

    def edit_dataset(self, value: object) -> DatasetOverrides:
        overrides = dataset_overrides(value)

        def edit(data: Record) -> DatasetOverrides:
            data["dataset"] = overrides
            return overrides

        return self.update(edit)

    def edit_clickhouse(self, host: str | None, values: object, *, solver: bool = False) -> Record:
        from nl2sql_bench.ch_settings import profile_patch, read_profiles

        patch = profile_patch(values, partial=True, solver=solver)
        key = "solver_clickhouse" if solver else "clickhouse"

        def edit(data: Record) -> Record:
            default, hosts = read_profiles(data.get(key, {}), solver=solver)
            profile = default if host is None else hosts.setdefault(host, {})
            for field, value in patch.items():
                if value is None:
                    profile.pop(field, None)
                else:
                    profile[field] = value
            if host is not None and not profile:
                hosts.pop(host)
            data[key] = {"default": default, "hosts": hosts}
            return data[key]

        return self.update(edit)

    def resolve(self, value: Record) -> Record:
        resolved = resolve_env(value)
        require_resolved(resolved)
        for field in ("api_key", "token"):
            if field in resolved:
                resolved[field] = normalize_secret(resolved[field], bearer=field == "token")
        return resolved

    def redaction_sources(self, settings: Record | None = None) -> list[Record]:
        try:
            raw = self.read() if settings is None else settings
        except (OSError, ConfigError):
            return []
        try:
            resolved = resolve_env(raw)
        except ConfigError:
            return [raw]
        normalized: list[Record] = []
        for registry, key in (("connections", "api_key"), ("mcp_servers", "token")):
            for entry in resolved.get(registry, []):
                value = entry.get(key)
                if not isinstance(value, str):
                    continue
                try:
                    require_resolved(value)
                    normalized.append({key: normalize_secret(value, bearer=key == "token")})
                except ConfigError:
                    continue
        return [raw, resolved, *normalized]

    def edit(self, registry: str, body: Record, entry_id: str | None = None) -> Record:
        defaults = _REGISTRIES[registry]
        # Imported deny rules are preserved when editing server defaults.
        editable = defaults.keys() - {"tool_denylist"}
        if body.keys() - editable - {"id"}:
            raise ConfigError("Unexpected settings fields")
        if "id" in body and not isinstance(body["id"], str):
            raise ConfigError("id must be a string")
        secret = "api_key" if registry == "connections" else "token"

        def change(data: Record) -> Record:
            entries = data[registry]
            if entry_id is None:
                if not isinstance(name := body.get("name"), str):
                    raise ConfigError("name must be a non-empty string")
                key = body.get("id", _next_id(entries, name))
                if any(entry["id"] == key for entry in entries):
                    raise ConfigError("Settings ID already exists")
                entry = {**defaults, "id": key}
            else:
                entry = registry_entry(data, registry, entry_id)
                if body.get("id", entry_id) != entry_id:
                    raise ConfigError("Settings IDs cannot be changed")
            patch = {key: value for key, value in body.items() if key != "id"}
            if isinstance(value := patch.get(secret), str) and not _ENV_REF.search(value):
                patch[secret] = normalize_secret(value, bearer=secret == "token")
            if patch.get(secret) == "":
                patch.pop(secret)
            if registry == "connections" and isinstance(headers := patch.get("headers"), dict):
                stored = {key.lower(): value for key, value in entry["headers"].items()}
                patch["headers"] = {
                    key: stored.get(key.lower(), "") if value == "" else value for key, value in headers.items()
                }
            updated = {**entry, **patch}
            _validate_entry(updated, registry)
            if entry_id is None:
                entries.append(updated)
            else:
                entries[entries.index(entry)] = updated
            return updated

        return self.update(change)

    def delete(self, registry: str, entry_id: str) -> None:
        self.update(lambda data: data[registry].remove(registry_entry(data, registry, entry_id)))

    def import_opencode(self, path: Path) -> list[str]:
        try:
            text = path.read_text(encoding="utf-8")
            if path.suffix == ".jsonc":
                text = _JSONC_STRING_OR_COMMENT.sub(
                    lambda match: "" if match[0].startswith("//") else match[0], text,
                )
            data = json.loads(text, parse_constant=_reject_constant)
        except (OSError, ValueError, RecursionError):
            raise ConfigError("OpenCode 설정 파일을 읽을 수 없거나 JSON 형식이 올바르지 않습니다") from None
        if not isinstance(data, dict) or not isinstance(servers := data.get("mcp", {}), dict):
            raise ConfigError("OpenCode의 mcp 설정은 객체여야 합니다")

        def add(settings: Record) -> list[str]:
            entries = settings["mcp_servers"]
            existing = {entry["id"] for entry in entries}
            results: list[tuple[str, str]] = []
            for name, server in servers.items():
                if not isinstance(server, dict) or server.get("type") != "remote":
                    continue
                if name in existing:
                    results.append((name, "이미 존재함"))
                    continue
                headers = server.get("headers", {})
                if not isinstance(headers, dict):
                    raise ConfigError("OpenCode의 MCP headers 설정은 객체여야 합니다")
                authorization = next((value for key, value in headers.items() if key.lower() == "authorization"), "")
                if not isinstance(authorization, str):
                    raise ConfigError("OpenCode의 Authorization 값은 문자열이어야 합니다")
                token = normalize_secret(authorization)
                if match := _OPENCODE_ENV.fullmatch(token):
                    token = "${" + match[1] + "}"
                entry = {
                    **_SERVER, "id": name, "name": name, "url": server.get("url"), "token": token,
                    "auth": "bearer" if token else "none",
                }
                _validate_entry(entry, "mcp_servers")
                entries.append(entry)
                results.append((name, "가져옴 · 토큰 ***" if token else "가져옴 · 인증 없음"))
            redact = secret_pattern([data, *self.redaction_sources(settings)])
            return [f"{mask_secrets(name, redact=redact)} · {message}" for name, message in results]

        return self.update(add)
