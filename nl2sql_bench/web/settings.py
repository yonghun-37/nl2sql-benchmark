import asyncio
from collections import Counter
from collections.abc import Callable
from dataclasses import asdict, replace
from pathlib import Path

from fastapi import APIRouter, HTTPException, Response
from fastapi.responses import JSONResponse

from nl2sql_bench.ch_settings import SolverProfile, account_warnings, merge_clickhouse, public_clickhouse, solver_account_ready
from nl2sql_bench.config import ClickHouseConfig, Config, ConfigError, secret_pattern
from nl2sql_bench.dataset import DatasetUnavailable, dataset_fields, dataset_revision, load_dataset, read_dataset
from nl2sql_bench.dataset_settings import dataset_overrides, dataset_summary, effective_dataset, public_dataset
from nl2sql_bench.executor.clickhouse import ClickHouseExecutor
from nl2sql_bench.executor.diagnostics import check_clickhouse
from nl2sql_bench.executor.solver_sql import ExecLimits, SolverClickHouseExecutor
from nl2sql_bench.gold.editor import GoldenEditor, required_text
from nl2sql_bench.judge_settings import edit_judge_settings, judge_status
from nl2sql_bench.mcp_client import MCPError
from nl2sql_bench.mcp_registry import discover, server_config
from nl2sql_bench.model_registry import ModelRegistry
from nl2sql_bench.questions import parse_preset, preset_list, question_presets, resolve_questions
from nl2sql_bench.prompts import PromptStore, validate_reference_date
from nl2sql_bench.run_spec import benchmark_items
from nl2sql_bench.settings import (
    DEFAULTS, Record, SettingsStore, normalize_secret, public_entry, registry_entry, token_summary,
)
from nl2sql_bench.web.runs import select_run_questions
from nl2sql_bench.web.jobs import ExecutorFactory

type Reply = Callable[..., JSONResponse]


def settings_routes(
    store: SettingsStore, config: Config, dataset_config: Callable[[], Config],
    directory: Callable[[str], Path], reply: Reply,
    executor_factory: ExecutorFactory, editor: GoldenEditor,
) -> APIRouter:
    router = APIRouter(prefix="/api")
    models = ModelRegistry(store)
    config_values = asdict(config)

    @router.get("/settings/dataset")
    def get_dataset() -> JSONResponse:
        return reply(public_dataset(config.dataset, store.dataset()))

    @router.put("/settings/dataset")
    def save_dataset(body: Record) -> JSONResponse:
        return reply(public_dataset(config.dataset, store.edit_dataset(body)))

    @router.post("/settings/dataset/check")
    def check_dataset(body: Record) -> JSONResponse:
        dataset = effective_dataset(config.dataset, dataset_overrides(body))
        contents = read_dataset(dataset.path, dataset.field_map)
        revision = dataset_revision(Path(dataset.path), dataset_fields(dataset.field_map), contents.mtime_ns, contents.digest)
        return reply({**dataset_summary(dataset.path, contents), "revision": revision})

    @router.post("/settings/dataset/pin-ids")
    def pin_ids(body: Record) -> JSONResponse:
        return reply(editor.pin_ids(
            required_text(body.get("revision"), "revision"),
            session=required_text(body.get("session", "settings"), "session"),
            redaction=lambda: secret_pattern([config_values, *store.redaction_sources()]),
        ))

    def host_counts() -> Counter[str]:
        try:
            dataset = dataset_config().dataset
            items, _ = load_dataset(dataset.path, dataset.field_map)
        except DatasetUnavailable:
            return Counter()
        return Counter(item.db_host for item in items)

    solver_defaults = ClickHouseConfig(default=SolverProfile())

    def profile_routes(path: str, reference: ClickHouseConfig, *, solver: bool = False) -> None:
        def response(raw: Record, counts: Counter[str]) -> JSONResponse:
            data = public_clickhouse(reference, raw, counts)
            if solver:
                data["limits"] = asdict(ExecLimits())
            return reply(data, *store.redaction_sources(raw))

        @router.get(path)
        def get_profiles() -> JSONResponse:
            return response(store.clickhouse(solver=solver), host_counts())

        @router.put(path)
        def save_profiles(body: Record) -> JSONResponse:
            raw = store.clickhouse(solver=solver)
            counts = host_counts()
            host = body.get("host")
            if host is not None and (
                not isinstance(host, str) or host not in counts.keys() | reference.hosts.keys() | raw.get("hosts", {}).keys()
            ):
                raise HTTPException(404, "골든셋 또는 프로필에서 ClickHouse 호스트를 찾을 수 없습니다")
            return response(store.edit_clickhouse(host, body.get("values"), solver=solver), counts)

    profile_routes("/settings/clickhouse", config.clickhouse)
    profile_routes("/settings/solver-clickhouse", solver_defaults, solver=True)

    @router.post("/settings/solver-clickhouse/check")
    def diagnose_solver_clickhouse(body: Record) -> JSONResponse:
        solver = merge_clickhouse(solver_defaults, store.clickhouse(solver=True))
        grader = merge_clickhouse(config.clickhouse, store.clickhouse())
        hosts = host_counts().keys() | solver.hosts.keys()
        host = body.get("host")
        if host is not None:
            if not isinstance(host, str) or host not in hosts:
                raise HTTPException(404, "골든셋 또는 프로필에서 ClickHouse 호스트를 찾을 수 없습니다")
            hosts = {host}
        elif not hosts and isinstance(solver.default, SolverProfile) and solver.default.host:
            hosts = {solver.default.host}
        executor = SolverClickHouseExecutor(solver, ExecLimits(), secret_sources=store.redaction_sources())
        checks = []
        output = []
        warnings = []
        for name in sorted(hosts):
            if solver_account_ready(solver, name):
                result = executor.check_account(name, grader.profile_for(name).username)
            else:
                result = {"ok": False, "error": "문제 풀이용 계정의 설정을 확인하세요."}
            checks.append({"host": name, **result})
            if result["ok"]:
                grants = "확인함" if result["grants_checked"] else "확인할 수 없음"
                output.append(f"{name} · SELECT 1 성공 · readonly={result['readonly']} · SHOW GRANTS {grants}")
            else:
                output.append(f"{name} · {result['error']}")
            warnings.extend(f"{name} · {warning}" for warning in result.get("warnings", []))
        return reply({"ok": bool(checks) and all(check["ok"] for check in checks),
                      "checks": checks, "output": "\n".join(output), "warnings": warnings})

    @router.post("/settings/clickhouse/check")
    def diagnose_clickhouse(body: Record) -> JSONResponse:
        effective = replace(dataset_config(), clickhouse=merge_clickhouse(config.clickhouse, store.clickhouse()))
        items = benchmark_items(effective)
        hosts = {item.db_host for item in items}
        host = body.get("host")
        if host is not None:
            if not isinstance(host, str) or (host not in hosts and host not in effective.clickhouse.hosts):
                raise HTTPException(404, "골든셋 또는 프로필에서 ClickHouse 호스트를 찾을 수 없습니다")
            hosts = {host}
        executor = executor_factory(effective.clickhouse)
        diagnostic_executor = executor if isinstance(executor, ClickHouseExecutor) else None
        result = [
            check_clickhouse(effective, name, items, 3, executor=diagnostic_executor)
            for name in sorted(hosts)
        ]
        return reply({"ok": bool(result) and all(ok for _, ok in result),
                      "output": "\n\n".join(output for output, _ in result)})

    def registry_routes(route: str, registry: str) -> None:
        path = f"/settings/{route}"

        def public(settings: Record, entry: Record) -> Record:
            pattern = secret_pattern([config_values, *store.redaction_sources(settings),
                                      *store.redaction_sources(entry)])
            return public_entry(entry, registry, pattern)

        @router.get(path)
        def list_entries() -> list[Record]:
            settings = store.load()
            return [public(settings, entry) for entry in settings[registry]]

        @router.get(f"{path}/{{entry_id}}")
        def get_entry(entry_id: str) -> Record:
            settings = store.load()
            return public(settings, registry_entry(settings, registry, entry_id))

        @router.post(path, status_code=201)
        def add_entry(body: Record) -> Record:
            entry = store.edit(registry, body)
            return public(store.load(), entry)

        @router.put(f"{path}/{{entry_id}}")
        def edit_entry(entry_id: str, body: Record) -> Record:
            entry = store.edit(registry, body, entry_id)
            return public(store.load(), entry)

        @router.delete(f"{path}/{{entry_id}}", status_code=204)
        def delete_entry(entry_id: str) -> Response:
            store.delete(registry, entry_id)
            return Response(status_code=204)

    registry_routes("connections", "connections")
    registry_routes("mcp", "mcp_servers")

    @router.get("/settings/judge")
    def get_judge_settings() -> JSONResponse:
        return reply(judge_status(store.load()))

    @router.put("/settings/judge")
    def put_judge_settings(body: Record) -> JSONResponse:
        return reply(edit_judge_settings(store, body))

    @router.get("/settings/defaults")
    def get_defaults() -> JSONResponse:
        defaults = store.load()["defaults"]
        return reply({key: defaults[key] for key in DEFAULTS})

    @router.put("/settings/defaults")
    def edit_defaults(body: Record) -> JSONResponse:
        if not body or body.keys() - {"reference_date", "prompt_llm_only", "prompt_llm_mcp"}:
            raise ConfigError("Invalid prompt defaults")
        if "reference_date" in body:
            body["reference_date"] = validate_reference_date(body["reference_date"])
        library = PromptStore(store.path.parent / "prompts")
        for kind in ("llm_only", "llm_mcp"):
            key = f"prompt_{kind}"
            if key in body:
                if not isinstance(body[key], str):
                    raise ConfigError("Invalid prompt reference")
                library.resolve(body[key], kind=kind)

        def edit(settings: Record) -> Record:
            settings["defaults"].update(body)
            return settings["defaults"]

        defaults = store.update(edit)
        return reply({key: defaults[key] for key in DEFAULTS})

    @router.post("/settings/connections/{entry_id}/verify")
    async def verify_connection(entry_id: str) -> JSONResponse:
        settings = store.load()
        result = await models.models(registry_entry(settings, "connections", entry_id), refresh=True)
        return reply(result, *store.redaction_sources(settings))

    @router.get("/models")
    async def model_list(refresh: bool = False, internal: bool = False) -> JSONResponse:
        settings = store.load()
        enabled = [entry for entry in settings["connections"] if entry["enabled"] and (not internal or entry["internal"])]
        catalogs = await asyncio.gather(*(models.models(entry, refresh=refresh) for entry in enabled))
        return reply({"connections": [
            {"id": entry["id"], "name": entry["name"], **catalog}
            for entry, catalog in zip(enabled, catalogs, strict=True)
        ]}, *store.redaction_sources(settings))

    @router.post("/settings/mcp/{entry_id}/verify")
    async def verify_mcp(entry_id: str) -> JSONResponse:
        settings = store.load()
        entry = registry_entry(settings, "mcp_servers", entry_id)
        sources = store.redaction_sources(settings)
        token_info = None
        try:
            mcp = server_config(store, entry)
            sources.append(asdict(mcp))
            if mcp.auth == "bearer" and mcp.token and (token := normalize_secret(mcp.token)):
                sources.append({"token": token})
                token_info = token_summary(token)
            catalog, connection = await discover(mcp)
        except (ConfigError, MCPError) as exc:
            return reply({"tools": [], "error": str(exc), "token_info": token_info}, *sources)
        return reply({
            "tools": [{"name": tool.name, "description": tool.description, "blocked": tool.name in catalog.blocked,
                       "reason": catalog.blocked.get(tool.name)} for tool in catalog.tools],
            "error": None,
            "token_info": token_info,
            **asdict(connection),
        }, *sources)

    @router.get("/questions/presets")
    def list_presets() -> JSONResponse:
        presets = question_presets(config.question_presets, store.load()["question_presets"])
        return reply(preset_list(benchmark_items(dataset_config()), presets))

    @router.post("/questions/resolve")
    def resolve(body: Record) -> JSONResponse:
        items = benchmark_items(dataset_config())
        presets = question_presets(config.question_presets, store.load()["question_presets"])
        resolved = resolve_questions(
            items, presets, body, run_selection=lambda kind, choice: select_run_questions(kind, choice, items, directory),
        )
        selected = set(resolved.ids)
        clickhouse = merge_clickhouse(config.clickhouse, store.clickhouse())
        hosts = {item.db_host for item in items if item.id in selected}
        warnings = account_warnings(clickhouse, hosts)
        return reply({**resolved.preview(), "clickhouse_warnings": warnings, "selected_hosts": sorted(hosts)})

    @router.post("/questions/presets", status_code=201)
    def save_preset(body: Record) -> JSONResponse:
        preset = parse_preset(body, "settings")
        data: Record = {"name": preset.name, "description": preset.description}
        data.update({"ids": preset.ids} if preset.ids is not None else {"rule": preset.rule})

        def save(settings: Record) -> None:
            question_presets(config.question_presets, [*settings["question_presets"], data])
            settings["question_presets"].append(data)

        store.update(save)
        return reply(data, status_code=201)

    @router.delete("/questions/presets/{name:path}", status_code=204)
    def delete_preset(name: str) -> Response:
        def delete(settings: Record) -> None:
            preset = question_presets(config.question_presets, settings["question_presets"]).get(name)
            if preset is None:
                raise HTTPException(404, "Question preset not found")
            if preset.source != "settings":
                raise HTTPException(409, "Only presets saved in settings can be deleted here")
            settings["question_presets"] = [
                entry for entry in settings["question_presets"] if entry["name"].strip() != name
            ]

        store.update(delete)
        return Response(status_code=204)

    return router
