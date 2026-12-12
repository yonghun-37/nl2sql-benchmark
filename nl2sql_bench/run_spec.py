import re
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from math import isfinite
from typing import Any

from nl2sql_bench.ch_settings import SolverProfile, merge_clickhouse, require_solver_accounts
from nl2sql_bench.config import ClickHouseConfig, Config, ConfigError, DatasetConfig, LLMConfig, SystemConfig, mask_secrets
from nl2sql_bench.dataset import load_dataset
from nl2sql_bench.executor.solver_sql import ExecLimits
from nl2sql_bench.mcp_registry import MCPConnection, server_config, verify_servers
from nl2sql_bench.model_registry import resolve_connection
from nl2sql_bench.prompts import PromptStore
from nl2sql_bench.questions import QuestionSelection, question_presets, resolve_questions
from nl2sql_bench.settings import Record, SettingsStore, registry_entry, string_list
from nl2sql_bench.types import GoldenItem


@dataclass(frozen=True)
class ModelSelection:
    connection_id: str
    model_id: str
    params: Record


@dataclass(frozen=True)
class MCPSelection:
    server_id: str
    tools: list[str]


@dataclass(frozen=True)
class RunSpec:
    model: ModelSelection
    mcp: list[MCPSelection]
    prompt: str
    max_steps: int
    item_timeout_s: float
    questions: QuestionSelection
    exec_limits: ExecLimits | None = None

    @property
    def track(self) -> str:
        return "exec" if self.exec_limits is not None else "no_exec"

    def track_metadata(self) -> Record:
        return {"track": self.track, **({"exec_limits": asdict(self.exec_limits)} if self.exec_limits else {})}

    def snapshot(self) -> Record:
        return {
            "model": asdict(self.model), "mcp": [asdict(server) for server in self.mcp],
            "prompt": self.prompt, "max_steps": self.max_steps, "item_timeout_s": self.item_timeout_s,
            "questions": self.questions.snapshot(),
            **self.track_metadata(),
        }


@dataclass(frozen=True)
class PreparedRun:
    spec: RunSpec
    system: SystemConfig
    catalog_hashes: dict[str, str]
    mcp_servers: dict[str, MCPConnection]
    dataset: DatasetConfig
    solver_clickhouse: ClickHouseConfig | None = field(default=None, repr=False)

    def metadata(self, redact: re.Pattern[str] | None, *,
                 catalog_hashes: Mapping[str, str] | None = None) -> Record:
        metadata: Record = {
            "mcp_catalog_hashes": self.catalog_hashes if catalog_hashes is None else dict(catalog_hashes),
        }
        if self.mcp_servers:
            metadata["mcp_servers"] = {name: asdict(connection) for name, connection in self.mcp_servers.items()}
        safe = mask_secrets(
            metadata, redact=redact, redact_keys=True, label_maps={"mcp_catalog_hashes", "mcp_servers"},
        )
        spec = mask_secrets(self.spec.snapshot(), redact=redact, redact_keys=True)
        track = self.spec.track_metadata()
        return {**safe, "spec": {**spec, **track}, **track}


def benchmark_items(config: Config) -> list[GoldenItem]:
    items, errors = load_dataset(config.dataset.path, config.dataset.field_map)
    if errors:
        raise ConfigError(f"Golden dataset has {len(errors)} error(s). {errors[0]}")
    return items


def _name(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{label} must be a non-empty string")
    return value.strip()


def _record(value: Any, fields: set[str], label: str) -> Record:
    if not isinstance(value, dict) or value.keys() - fields:
        raise ConfigError(f"Invalid {label} fields")
    return value


def _number(value: Any, label: str) -> float:
    if type(value) not in (int, float):
        raise ConfigError(f"{label} must be a finite number")
    try:
        if isfinite(value):
            return float(value)
    except OverflowError:
        pass
    raise ConfigError(f"{label} must be a finite number")


async def prepare_run(
    config: Config, store: SettingsStore, body: Record, run_name: object = None, *,
    question_limit: int | None = None,
) -> PreparedRun:
    """Validate a run spec, resolve its exact scope and check its live MCP catalogs."""
    _record(body, {"model", "mcp", "prompt", "max_steps", "item_timeout_s", "questions", "track", "exec_limits"}, "run spec")
    settings = store.load()
    track = body.get("track", "no_exec")
    if track not in ("no_exec", "exec") or (track == "no_exec" and "exec_limits" in body):
        raise ConfigError("실행 트랙 또는 제한 설정을 확인하세요.")
    exec_limits = ExecLimits.parse(body.get("exec_limits", {})) if track == "exec" else None
    defaults = settings["defaults"]
    model = _record(body.get("model"), {"connection_id", "model_id", "params"}, "model")
    connection_id = _name(model.get("connection_id"), "connection_id")
    model_id = _name(model.get("model_id"), "model_id")
    connection = registry_entry(settings, "connections", connection_id)
    if not connection["enabled"]:
        raise ConfigError("Model connection is disabled")
    connection = resolve_connection(store, connection)
    if connection["model_ids"] and model_id not in connection["model_ids"]:
        raise ConfigError("Model is excluded by the connection model filter")
    params = {
        "temperature": defaults["temperature"], "max_tokens": defaults["max_tokens"],
        **_record(model.get("params", {}), {"temperature", "max_tokens", "seed"}, "model params"),
    }
    temperature = params["temperature"]
    if temperature is not None and not 0 <= _number(temperature, "temperature") <= 2:
        raise ConfigError("temperature must be between 0 and 2")
    max_tokens = params["max_tokens"]
    if max_tokens is not None and (type(max_tokens) is not int or max_tokens <= 0):
        raise ConfigError("max_tokens must be a positive integer")
    if params.get("seed") is not None and type(params["seed"]) is not int:
        raise ConfigError("seed must be an integer")

    entries = body.get("mcp", [])
    if not isinstance(entries, list):
        raise ConfigError("mcp must be a list of server selections")
    selections: list[MCPSelection] = []
    servers = {}
    for entry in entries:
        selection = _record(entry, {"server_id", "tools"}, "MCP selection")
        server_id = _name(selection.get("server_id"), "server_id")
        if server_id in servers:
            raise ConfigError("MCP servers must be selected once each")
        server = registry_entry(settings, "mcp_servers", server_id)
        if not server["enabled"]:
            raise ConfigError(f"MCP server {server_id} is disabled")
        tools = string_list(selection.get("tools", server["default_tools"]), "tools")
        servers[server_id] = server_config(store, server, tools)
        selections.append(MCPSelection(server_id, tools))

    system_type = "llm_mcp" if servers else "llm_only"
    prompt = _name(body.get("prompt", defaults[f"prompt_{system_type}"]), "prompt")
    PromptStore(store.path.parent / "prompts").resolve(prompt, kind=system_type)
    max_steps = body.get("max_steps", defaults["max_steps"])
    if type(max_steps) is not int or max_steps <= 0:
        raise ConfigError("max_steps must be a positive integer")
    timeout = _number(body.get("item_timeout_s", defaults["item_timeout_s"]), "item_timeout_s")
    if timeout <= 0:
        raise ConfigError("item_timeout_s must be positive")
    display_model = f"{connection['prefix_id']}/{model_id}" if connection["prefix_id"] else model_id
    name = _name(run_name, "run_name") if run_name is not None else "+".join([display_model, *servers])

    items = benchmark_items(config)
    presets = question_presets(config.question_presets, settings["question_presets"])
    questions = body.get("questions", {})
    if not isinstance(questions, dict):
        raise ConfigError("questions must be an object")
    selected = resolve_questions(items, presets, questions, resolved=True, limit=question_limit)
    if selected.unknown_ids:
        raise ConfigError(f"Unknown question IDs: {', '.join(selected.unknown_ids)}")
    if not selected.ids:
        raise ConfigError("Select at least one question")

    solver_clickhouse = None
    if exec_limits is not None:
        solver_clickhouse = merge_clickhouse(ClickHouseConfig(default=SolverProfile()), settings.get("solver_clickhouse", {}))
        selected_ids = set(selected.ids)
        require_solver_accounts(solver_clickhouse, (item.db_host for item in items if item.id in selected_ids))
    spec = RunSpec(ModelSelection(connection_id, model_id, params), selections, prompt, max_steps, timeout,
                   selected, exec_limits)
    system = SystemConfig(
        name=name, type=system_type, prompt=prompt, max_steps=max_steps, item_timeout_s=timeout,
        llm=LLMConfig(
            provider="openai_compat", model=model_id, base_url=connection["base_url"], api_key=connection["api_key"],
            temperature=temperature, extra={key: params[key] for key in ("max_tokens", "seed") if params.get(key) is not None},
            headers=connection["headers"], api_key_optional=True, use_env_proxy=connection["use_env_proxy"],
        ),
        mcp_servers=servers,
    )
    hashes, connections = await verify_servers(servers)
    return PreparedRun(spec, system, hashes, connections, config.dataset, solver_clickhouse)
