import argparse
import asyncio
import json
import os
import re
import sys
from collections import Counter
from collections.abc import Sequence
from contextlib import ExitStack
from dataclasses import asdict, replace
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from nl2sql_bench.ch_settings import account_warnings, merge_clickhouse
from nl2sql_bench.config import (
    MCP_TRANSPORTS, Config, ConfigError, MCPConfig, SystemConfig, load_config, mask_secrets, require_resolved,
    secret_pattern,
)
from nl2sql_bench.dataset import filter_items, load_dataset, read_dataset
from nl2sql_bench.dataset_settings import dataset_summary, effective_dataset
from nl2sql_bench.executor.clickhouse import ClickHouseExecutor
from nl2sql_bench.executor.diagnostics import check_clickhouse
from nl2sql_bench.gold.editor import GoldenEditor
from nl2sql_bench.gold.snapshot import create_snapshot, load_current, verify_snapshot
from nl2sql_bench.judge_settings import JudgeSettings, read_judge_settings, select_cli_model
from nl2sql_bench.leakage import scan_traces
from nl2sql_bench.mcp_client import filter_tools, open_mcp
from nl2sql_bench.pipeline.evaluate import evaluate
from nl2sql_bench.pipeline.generate import generate
from nl2sql_bench.pipeline.judge import pinned_judge, run_judge
from nl2sql_bench.prompts import KINDS, PromptStore, lint_prompt, read_prompt, reference_date, write_prompt
from nl2sql_bench.pipeline.locking import acquire_prediction_lock
from nl2sql_bench.questions import preset_list, question_presets, resolve_questions
from nl2sql_bench.report.dashboard import build_dashboard
from nl2sql_bench.report.export import export_runs
from nl2sql_bench.report.ledger import LEDGER_NAME, read_ledger, write_ledger_csv
from nl2sql_bench.report.load import TRACK_MISMATCH_WARNING, Record, load_runs
from nl2sql_bench.report.single import build_run_reports
from nl2sql_bench.run_spec import benchmark_items, prepare_run
from nl2sql_bench.scoring.metrics import order_difficulties
from nl2sql_bench.scoring.paired import paired_compare
from nl2sql_bench.settings import DEFAULT_SETTINGS_PATH, SettingsStore, normalize_secret, token_summary
from nl2sql_bench.types import GoldenItem


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="nlb", description="Benchmark NL2SQL systems")
    commands = parser.add_subparsers(dest="command", required=True)

    validate = commands.add_parser("validate", help="Check the golden dataset")
    validate.add_argument("--config", required=True)
    validate.add_argument("--settings", default=DEFAULT_SETTINGS_PATH)
    validate.add_argument("--exec", dest="execute", action="store_true", help="Execute every gold SQL query")

    for command, help_text in (("generate", "Generate SQL predictions"), ("run", "Generate and score SQL predictions")):
        generate_command = commands.add_parser(command, help=help_text)
        generate_command.add_argument("--config", required=True)
        system = generate_command
        questions = generate_command
        if command == "run":
            system = generate_command.add_mutually_exclusive_group(required=True)
            system.add_argument("--model", help="Settings connection ID and model ID, as CONN/MODEL")
            questions = generate_command.add_mutually_exclusive_group()
            questions.add_argument("--preset", help="Question preset name")
            generate_command.add_argument("--mcp", help="Comma-separated MCP server IDs using their default tools")
        generate_command.add_argument("--settings", default=DEFAULT_SETTINGS_PATH)
        system.add_argument("--system", required=command == "generate")
        generate_command.add_argument("--run-id")
        generate_command.add_argument("--resume", action="store_true")
        generate_command.add_argument("--limit", type=int)
        generate_command.add_argument("--difficulty")
        questions.add_argument("--ids", help="Comma-separated question IDs")

    evaluate = commands.add_parser("evaluate", help="Score SQL predictions")
    evaluate.add_argument("--config", required=True)
    evaluate.add_argument("--run", required=True)
    evaluate.add_argument("--settings", default=DEFAULT_SETTINGS_PATH)

    judge = commands.add_parser("judge", help="Run the auxiliary LLM judge for an evaluated run")
    judge.add_argument("run_dir", type=Path)
    judge.add_argument("--model", help="Internal model ID or CONN/MODEL")
    judge.add_argument("--limit", type=int)
    judge.add_argument("--settings", default=DEFAULT_SETTINGS_PATH)

    check = commands.add_parser("ch-check", help="Check ClickHouse connections and sample gold SQL")
    check.add_argument("--config", required=True)
    check.add_argument("--settings", default=DEFAULT_SETTINGS_PATH)
    check.add_argument("--host", help="Check only this host")
    check.add_argument("--sample", default=3, type=int, help="Number of gold queries to check per host")

    mcp_tools = commands.add_parser("mcp-tools", help="Check an MCP server and list its tools")
    mcp_source = mcp_tools.add_mutually_exclusive_group(required=True)
    mcp_source.add_argument("--config", help="Use the MCP settings for a configured system")
    mcp_source.add_argument("--url", help="Probe this MCP endpoint directly")
    mcp_tools.add_argument("--system", help="System name for --config")
    mcp_tools.add_argument("--token-env", metavar="VAR", help="Read the Bearer token from this environment variable")
    mcp_tools.add_argument("--transport", choices=MCP_TRANSPORTS)
    mcp_tools.add_argument("--no-proxy", action="store_true", help="Ignore system HTTP proxy settings")

    mcp_import = commands.add_parser("mcp-import-opencode", help="Import OpenCode remote MCP servers")
    mcp_import.add_argument("path", nargs="?", help="OpenCode settings file, defaults to opencode.json or opencode.jsonc")
    mcp_import.add_argument("--settings", default=DEFAULT_SETTINGS_PATH)
    mcp_import.add_argument("--config", help="Seed a new settings file from this benchmark YAML first")

    report = commands.add_parser("report", help="Build an offline HTML dashboard")
    report.add_argument("--runs", nargs="+", required=True)
    report.add_argument("--out", required=True)

    report_run = commands.add_parser("report-run", help="Regenerate the reports for a completed run")
    report_run.add_argument("run_dir", type=Path)
    compare = commands.add_parser("compare", help="Compare paired execution accuracy for two evaluated runs")
    compare.add_argument("run_a", type=Path)
    compare.add_argument("run_b", type=Path)
    compare.add_argument("--seed", type=int, default=0)
    compare.add_argument("--json", action="store_true")
    leak = commands.add_parser("leak-scan", help="Scan stored tool responses for golden SQL")
    leak.add_argument("run_dir", type=Path)
    leak.add_argument("--config")
    leak.add_argument("--settings", default=DEFAULT_SETTINGS_PATH)
    ledger = commands.add_parser("ledger", help="List the latest evaluation for every run")
    ledger.add_argument("--runs-dir", type=Path, default=Path("runs"))
    ledger.add_argument("--csv", type=Path)

    export = commands.add_parser("export", help="Export scored predictions")
    export.add_argument("--runs", nargs="+", required=True)
    export.add_argument("--format", choices=("csv", "xlsx", "jsonl"), required=True)
    export.add_argument("--out", required=True)
    export.add_argument("--include-previews", action="store_true", help="Include database result samples")

    serve = commands.add_parser("serve", help="Serve the local benchmark web app")
    serve.add_argument("--config")
    serve.add_argument("--runs-dir", default="runs")
    serve.add_argument("--settings", default=DEFAULT_SETTINGS_PATH)
    serve.add_argument("--port", type=int, default=8765)

    dataset = commands.add_parser("dataset", help="Inspect or pin IDs in the effective golden dataset")
    dataset_commands = dataset.add_subparsers(dest="dataset_command", required=True)
    for action, help_text in (("show", "Show the active JSONL path and statistics"),
                              ("pin-ids", "Write the current automatic IDs to the JSONL file")):
        subcommand = dataset_commands.add_parser(action, help=help_text)
        subcommand.add_argument("--config")
        subcommand.add_argument("--settings", default=DEFAULT_SETTINGS_PATH)

    presets = commands.add_parser("presets", help="List question presets and their question counts")
    presets.add_argument("--config", required=True)
    presets.add_argument("--settings", default=DEFAULT_SETTINGS_PATH)

    prompts = commands.add_parser("prompts", help="List, inspect and manage prompt templates")
    prompt_commands = prompts.add_subparsers(dest="prompt_command", required=True)
    for action in ("list", "show", "export", "import", "lint"):
        command = prompt_commands.add_parser(action)
        command.add_argument("--settings", default=DEFAULT_SETTINGS_PATH)
        command.add_argument("--config", type=Path, help="Benchmark config for linting and credential masking")
        if action in {"show", "export", "lint"}:
            command.add_argument("ref")
        if action == "export":
            command.add_argument("-o", "--out", type=Path, required=True)
        if action == "import":
            command.add_argument("file", type=Path)
            command.add_argument("--name", required=True)
            command.add_argument("--kind", choices=KINDS, required=True)
        if action == "lint":
            command.add_argument("--kind", choices=KINDS)

    gold = commands.add_parser("gold", help="Manage gold result snapshots")
    gold_commands = gold.add_subparsers(dest="gold_command", required=True)
    snapshot = gold_commands.add_parser("snapshot", help="Create and activate a gold snapshot")
    snapshot.add_argument("--config", required=True)
    selection = snapshot.add_mutually_exclusive_group()
    selection.add_argument("--ids", help="Comma-separated question IDs")
    selection.add_argument("--preset", help="Question preset name")
    snapshot.add_argument("--settings", default=DEFAULT_SETTINGS_PATH)
    verify = gold_commands.add_parser("verify", help="Compare the active snapshot to live results")
    verify.add_argument("--config", required=True)
    verify.add_argument("--settings", default=DEFAULT_SETTINGS_PATH)
    status = gold_commands.add_parser("status", help="Show the active snapshot and its issues")
    status.add_argument("--config", help="Configuration for masking known credentials")
    status.add_argument("--settings", default=DEFAULT_SETTINGS_PATH)

    return parser


def _with_clickhouse_settings(config: Config, store: SettingsStore) -> Config:
    return replace(config, clickhouse=merge_clickhouse(config.clickhouse, store.clickhouse()))


def _with_dataset_settings(config: Config, store: SettingsStore) -> Config:
    return replace(config, dataset=effective_dataset(config.dataset, store.dataset()))


def _dataset(args: argparse.Namespace) -> int:
    store = SettingsStore(args.settings, args.config)
    redact = None
    try:
        config = load_config(args.config, defer_dataset=True) if args.config else Config()
        redact = secret_pattern([asdict(config), *store.redaction_sources()])
        raw = store.dataset()
        dataset = effective_dataset(config.dataset, raw)
        if args.dataset_command == "pin-ids":
            editor = GoldenEditor(lambda: effective_dataset(config.dataset, store.dataset()),
                                  store.path.with_name("golden-edits.jsonl"), list(config.scoring.difficulty_weights))
            result = editor.pin_ids(redaction=lambda: redact)
            print(f"ID를 고정한 문항 {result['pinned_count']}개")
            return 0
        summary = dataset_summary(dataset.path, read_dataset(dataset.path, dataset.field_map))
    except (OSError, ConfigError) as exc:
        print(mask_secrets(str(exc), redact=redact), file=sys.stderr)
        return 1
    source = "설정" if raw["path"] else "YAML"
    print(mask_secrets(f"골든셋 경로: {dataset.path} ({source})", redact=redact))
    print(f"문항 수: {summary['item_count']}")
    missing = summary["missing_id_count"]
    print(f"ID가 없는 문항 {missing}개")
    if missing:
        print(f"ID가 없는 문항 {missing}개: 줄 번호로 ID를 만들고 있어 줄을 추가·삭제하면 다른 실행과 "
              "비교가 어긋납니다. nlb dataset pin-ids로 고정하세요.", file=sys.stderr)
    print(f"호스트 수: {summary['db_host_count']}")
    print(f"SHA-256: {summary['hash']}")
    for difficulty, count in summary["by_difficulty"].items():
        print(mask_secrets(f"  {difficulty}: {count}", redact=redact))
    for error in summary["errors"]:
        print(mask_secrets(error, redact=redact), file=sys.stderr)
    return int(bool(summary["error_count"]))


def _ch_check(args: argparse.Namespace) -> int:
    try:
        if args.sample < 0:
            raise ConfigError("--sample must be non-negative")
        store = SettingsStore(args.settings, args.config)
        config = _with_dataset_settings(load_config(args.config, defer_dataset=True), store)
        config = _with_clickhouse_settings(config, store)
        items = benchmark_items(config)
        hosts = [args.host] if args.host is not None else sorted({item.db_host for item in items})
        failed = False
        for host in hosts:
            output, ok = check_clickhouse(config, host, items, args.sample)
            print(output)
            failed |= not ok
    except (OSError, ValueError) as exc:
        print(f"ClickHouse 점검 실패. {exc}", file=sys.stderr)
        return 1
    return int(failed)


def _warn_clickhouse_accounts(config: Config, items: Sequence[GoldenItem]) -> None:
    redact = secret_pattern(asdict(config))
    for host, warning in account_warnings(config.clickhouse, (item.db_host for item in items)).items():
        print(mask_secrets(f"{host} · {warning}", redact=redact), file=sys.stderr)


def _validate(config_path: str, execute: bool, settings_path: str) -> int:
    try:
        store = SettingsStore(settings_path, config_path)
        config = _with_dataset_settings(load_config(config_path, defer_dataset=True), store)
        if execute:
            config = _with_clickhouse_settings(config, store)
        items, errors = load_dataset(config.dataset.path, config.dataset.field_map)
    except (ConfigError, OSError) as exc:
        print(f"Validation failed. {exc}", file=sys.stderr)
        return 1

    print(f"Valid items: {len(items)}")
    print("By difficulty")
    counts = Counter(item.difficulty for item in items)
    for difficulty in order_difficulties(counts, config.scoring.difficulty_weights):
        print(f"  {difficulty}: {counts[difficulty]}")
    print("By db_host")
    for host, count in sorted(Counter(item.db_host for item in items).items()):
        print(f"  {host}: {count}")
    print(f"Errors: {len(errors)}")
    for error in errors:
        print(f"  {error}", file=sys.stderr)
    failures = 0
    if execute:
        try:
            executor = ClickHouseExecutor(config.clickhouse)
        except (OSError, ValueError) as exc:
            print(f"Validation failed. {exc}", file=sys.stderr)
            return 1
        for item in items:
            try:
                result = executor.execute(item.db_host, item.gold_sql)
            except ConfigError as exc:
                error = str(exc)
            else:
                if result.ok:
                    continue
                error = result.error or "Gold SQL execution failed"
            failures += 1
            print(f"  {item.id}: {error}", file=sys.stderr)
        print(f"Gold execution failures: {failures}")
    return 1 if errors or failures else 0


def _evaluate(config_path: str, run_dir: str, settings_path: str) -> int:
    try:
        store = SettingsStore(settings_path, config_path)
        config = _with_dataset_settings(load_config(config_path, defer_dataset=True), store)
        config = _with_clickhouse_settings(config, store)
        summary = evaluate(config, run_dir, ClickHouseExecutor(config.clickhouse))
    except (OSError, ValueError) as exc:
        print(f"Evaluation failed. {exc}", file=sys.stderr)
        return 1
    print(f"Wrote results.jsonl and summary.json to {run_dir}")
    gold_errors = summary["metrics"]["overall"]["gold_errors"]
    if gold_errors:
        print(f"채점 불가(정답 실행 실패) {gold_errors}문항")
    try:
        metadata = json.loads((Path(run_dir) / "run_meta.json").read_bytes())
        options = pinned_judge(metadata)
    except (OSError, ValueError):
        print("저장된 LLM 판정 설정을 읽을 수 없습니다.", file=sys.stderr)
        return 1
    if options.enabled:
        return _judge(Path(run_dir), store, options=options, redaction_sources=[asdict(config)])
    return 0


def _judge(
    directory: Path, store: SettingsStore, *, model: str | None = None, limit: int | None = None,
    options: JudgeSettings | None = None, redaction_sources: Sequence[object] = (),
) -> int:
    async def judge() -> Record:
        selected = options
        if selected is None:
            selected = await select_cli_model(store, model) if model else read_judge_settings(store)
        return await run_judge(directory, store, selected, limit=limit, redaction_sources=redaction_sources,
                               on_warning=lambda warning: print(warning, file=sys.stderr))

    try:
        result = asyncio.run(judge())
    except KeyboardInterrupt:
        print("LLM 판정을 취소했습니다.", file=sys.stderr)
        return 130
    except (OSError, ValueError) as exc:
        detail = mask_secrets(str(exc), redact=secret_pattern([*store.redaction_sources(), *redaction_sources]))
        print(f"LLM 판정에 실패했습니다. {detail}", file=sys.stderr)
        return 1
    print(f"LLM 판정 {result['judged_count']}문항. {directory / 'judge.jsonl'}")
    if result["report_warning"]:
        print(result["report_warning"], file=sys.stderr)
    return 0


def _generate(args: argparse.Namespace) -> int:
    store = None
    config = None
    try:
        store = SettingsStore(args.settings, args.config)
        config = _with_dataset_settings(load_config(args.config, defer_dataset=True), store)
        if args.command == "run":
            config = _with_clickhouse_settings(config, store)
        if args.command == "run" and args.model is not None:
            assert store is not None
            run_dir = asyncio.run(_generate_from_spec(args, config, store))
        else:
            if args.command == "run" and (args.mcp is not None or args.preset is not None):
                raise ConfigError("--mcp and --preset require --model")
            ids = (
                [item_id.strip() for item_id in args.ids.split(",") if item_id.strip()]
                if args.ids is not None else None
            )
            if args.command == "run":
                _warn_clickhouse_accounts(config, filter_items(
                    benchmark_items(config), ids=ids, difficulty=args.difficulty, limit=args.limit,
                ))
            run_dir = asyncio.run(generate(
                config, args.system, run_id=args.run_id, resume=args.resume, limit=args.limit,
                difficulty=args.difficulty, ids=ids, settings_store=store,
            ))
    except (OSError, ValueError) as exc:
        sources = [asdict(config)] if config is not None else []
        if store is not None:
            sources.extend(store.redaction_sources())
        detail = mask_secrets(str(exc), redact=secret_pattern(sources))
        print(f"Generation failed. {detail}", file=sys.stderr)
        return 1

    print(f"Wrote predictions.jsonl to {run_dir}")
    if args.command == "run":
        return _evaluate(args.config, str(run_dir), args.settings)
    return 0


async def _generate_from_spec(args: argparse.Namespace, config: Config, store: SettingsStore) -> Path:
    connection_id, _, model_id = args.model.partition("/")
    if not connection_id or not model_id:
        raise ConfigError("--model must use CONN/MODEL")
    if args.limit is not None and args.limit < 0:
        raise ConfigError("--limit must be non-negative")
    if args.resume and args.run_id is None:
        raise ConfigError("--resume requires --run-id")
    servers = [] if args.mcp is None else [{"server_id": server.strip()} for server in args.mcp.split(",")]
    questions = {}
    if args.preset is not None:
        questions["preset"] = args.preset
    if args.ids is not None:
        questions["ids"] = args.ids
    if args.difficulty is not None:
        questions["difficulty"] = [args.difficulty]
    spec = {"model": {"connection_id": connection_id, "model_id": model_id}, "mcp": servers, "questions": questions}
    if args.resume:
        run_id = args.run_id
        if run_id in {".", "..", ""} or any(char in run_id for char in ("/", "\\", "\0")):
            raise ConfigError("run_id must be a single non-empty directory name")
        try:
            previous = json.loads((Path("runs") / run_id / "run_meta.json").read_bytes())
        except FileNotFoundError:
            previous = {}
        saved_prompt = previous.get("prompt")
        if isinstance(saved_prompt, dict) and isinstance(saved_prompt.get("ref"), str):
            spec["prompt"] = saved_prompt["ref"]
    run = await prepare_run(config, store, spec, question_limit=args.limit)
    _warn_clickhouse_accounts(config, filter_items(benchmark_items(config), ids=run.spec.questions.ids))
    prefix = re.sub(r"[^A-Za-z0-9._+-]+", "-", run.system.name)[:64]
    run_id = args.run_id if args.run_id is not None else f"{prefix}-{datetime.now(UTC):%Y%m%d-%H%M%S}-{uuid4().hex[:8]}"
    redact = secret_pattern([asdict(config), asdict(run.system), *store.redaction_sources()])
    if any(mask_secrets(value, redact=redact) != value for value in (run.system.name, run_id)):
        raise ConfigError("Choose a run name and ID that do not contain credentials")
    return await generate(config, run.system.name, run_id=run_id, resume=args.resume, prepared=run, settings_store=store)


def _prompts(args: argparse.Namespace) -> int:
    store = SettingsStore(args.settings, args.config)
    library = PromptStore(store.path.parent / "prompts")
    action = args.prompt_command
    redact = secret_pattern(store.redaction_sources())
    try:
        config_path = args.config
        if config_path is None:
            config_path = next((path for path in map(Path, ("configs/local.yaml", "configs/example.yaml"))
                                if path.is_file()), None)
        config = load_config(config_path, defer_dataset=True) if config_path is not None else Config()
        redact = secret_pattern([asdict(config), *store.redaction_sources()])
        if action == "list":
            for entry in library.list():
                suffix = f" (v{entry['latest_version']})" if not entry["builtin"] else ""
                badge = " · 유출 의심" if entry.get("leakage_suspected") else ""
                print(mask_secrets(f"{entry['path']}\t{entry['name']}{suffix}\t{entry['kind']}{badge}", redact=redact))
            return 0
        items = []
        if action in {"import", "lint"} and (config.dataset.path or store.dataset()["path"]):
            items = benchmark_items(_with_dataset_settings(config, store))
        date = reference_date(store) if action in {"import", "lint"} else ""
        if action == "import":
            entry = library.save(
                {"name": args.name, "kind": args.kind, "text": read_prompt(args.file)},
                items=items, reference_date=date, redact=redact,
            )
            print(f"{entry['path']}@{entry['latest_version']}")
            if entry["leakage_suspected"]:
                print("유출 의심")
            return 0
        if action == "lint" and not args.ref.startswith("user:") and Path(args.ref).is_file():
            template = library.resolve(args.ref, allow_file=True)
        else:
            template = library.resolve(args.ref)
        if action == "lint":
            issues = lint_prompt(template.text, args.kind or template.kind, items, date)
            for issue in issues:
                print(mask_secrets(f"{issue.severity} · {issue.message}", redact=redact))
            return int(any(issue.severity == "error" for issue in issues))
        if redact and redact.search(template.text):
            raise ConfigError("프롬프트에 저장된 인증 정보가 포함되어 있습니다.")
        if action == "export":
            write_prompt(args.out, template.text)
        else:
            sys.stdout.write(template.text)
        return 0
    except (OSError, ValueError) as exc:
        print(mask_secrets(str(exc), redact=redact), file=sys.stderr)
        return 1


def _presets(args: argparse.Namespace) -> int:
    try:
        store = SettingsStore(args.settings, args.config)
        config = _with_dataset_settings(load_config(args.config, defer_dataset=True), store)
        settings = store.load()
        presets = question_presets(config.question_presets, settings["question_presets"])
        rows = preset_list(benchmark_items(config), presets)
    except (OSError, ValueError) as exc:
        print(f"Could not list question presets. {exc}", file=sys.stderr)
        return 1
    redact = secret_pattern([asdict(config), *store.redaction_sources(settings)])
    for row in rows:
        print(f"{mask_secrets(row['name'], redact=redact)}: {row['count']}")
    return 0


async def _mcp_tool_names(config: MCPConfig, redact: re.Pattern[str] | None) -> list[str]:
    def print_attempt(label: str, url: str, result: str) -> None:
        print(f"{label} · {mask_secrets(url, redact=redact)} · {result}", flush=True)

    async with open_mcp(config, on_attempt=print_attempt) as client:
        tools, hidden = filter_tools(await client.list_tools(), config)
        return [tool.name for tool in tools] + [f"{name} (hidden)" for name in hidden]


def _mcp_tools(args: argparse.Namespace) -> int:
    config: Config | None = None
    redact: re.Pattern[str] | None = None
    try:
        if args.config:
            if not args.system:
                raise ConfigError("--config requires --system")
            config = load_config(args.config, defer_dataset=True)
            systems = [system for system in config.systems if system.name == args.system]
            if len(systems) != 1:
                raise ConfigError("Expected one configured system matching --system")
            mcp = systems[0].mcp
            if systems[0].type != "llm_mcp" or mcp is None:
                raise ConfigError("The system must be llm_mcp and have an mcp configuration")
        else:
            if args.system:
                raise ConfigError("--system is only available with --config")
            mcp = MCPConfig(args.url, auth="none")
        if args.token_env:
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", args.token_env):
                raise ConfigError("--token-env requires an environment variable name")
            token = os.environ.get(args.token_env)
            if not token or not token.strip():
                raise ConfigError(f"Missing environment variable {args.token_env}")
            mcp = replace(mcp, token=token, auth="bearer")
        mcp = replace(mcp, transport=args.transport or mcp.transport,
                      use_env_proxy=mcp.use_env_proxy and not args.no_proxy)
        token = None
        if mcp.auth == "bearer" and isinstance(mcp.token, str):
            require_resolved(mcp.token)
            token = normalize_secret(mcp.token)
        redact = secret_pattern([asdict(config) if config is not None else {}, asdict(mcp), {"token": token}])
        if token:
            print(mask_secrets(token_summary(token), redact=redact), flush=True)
        tools = asyncio.run(_mcp_tool_names(mcp, redact))
    except (OSError, ValueError) as exc:
        print(f"MCP tool inspection failed. {mask_secrets(str(exc), redact=redact)}", file=sys.stderr)
        return 1
    for name in mask_secrets(tools, redact=redact):
        print(name)
    return 0


def _mcp_import_opencode(args: argparse.Namespace) -> int:
    path = Path(args.path) if args.path else next(
        (candidate for candidate in (Path("opencode.json"), Path("opencode.jsonc")) if candidate.is_file()),
        Path("opencode.json"),
    )
    try:
        results = SettingsStore(args.settings, args.config).import_opencode(path)
    except (OSError, ConfigError) as exc:
        print(f"OpenCode MCP 가져오기 실패. {exc}", file=sys.stderr)
        return 1
    for result in results:
        print(result)
    return 0


def _print_snapshot(manifest: Record) -> None:
    print(
        f"Active snapshot: {manifest['snapshot_id']} ({manifest['created_at']})\n"
        f"Items: {manifest['item_count']} · succeeded: {manifest['success_count']} · "
        f"failed: {manifest['failure_count']} · with warnings: {manifest['warning_count']}"
    )
    for item in manifest["items"]:
        if not item["ok"]:
            print(f"  {item['id']}: {item['error'] or 'execution failed'}")
        if item["warnings"]:
            print(f"  {item['id']}: {', '.join(item['warnings'])}")


def _gold(args: argparse.Namespace) -> int:
    config = None
    try:
        store = SettingsStore(args.settings, args.config)
        if args.config is not None:
            config = _with_clickhouse_settings(load_config(args.config, defer_dataset=True), store)
        redact = secret_pattern(asdict(config)) if config is not None else None
        if args.gold_command == "status":
            snapshot = load_current()
            if snapshot is None:
                print("No active gold snapshot")
            else:
                _print_snapshot(mask_secrets(snapshot.manifest, redact=redact))
            return 0
        assert config is not None
        config = _with_dataset_settings(config, store)
        executor = ClickHouseExecutor(config.clickhouse)
        if args.gold_command == "verify":
            report = mask_secrets(verify_snapshot(config, executor), redact=redact)
            print(f"Snapshot {report['snapshot_id']}: checked {report['checked']}, changed {len(report['changed'])}")
            for item in report["changed"]:
                print(f"  {item['id']}: {item['reason']}")
            return 1 if report["changed"] else 0

        ids = None
        if args.preset is not None or args.ids is not None:
            saved = store.load()["question_presets"] if args.preset else []
            presets = question_presets(config.question_presets, saved)
            questions = resolve_questions(benchmark_items(config), presets, {"ids": args.ids, "preset": args.preset})
            if questions.unknown_ids:
                raise ConfigError("Snapshot selection contains unknown question IDs")
            ids = questions.ids
        _print_snapshot(mask_secrets(create_snapshot(config, executor, ids=ids), redact=redact))
    except (OSError, ValueError) as exc:
        redact = secret_pattern(asdict(config)) if config is not None else None
        print(f"Gold snapshot command failed. {mask_secrets(str(exc), redact=redact)}", file=sys.stderr)
        return 1
    return 0


def _report(args: argparse.Namespace) -> int:
    try:
        runs = load_runs(args.runs)
        paths = [build_dashboard(runs, args.out)] if args.command == "report" else export_runs(
            runs, args.format, args.out, include_previews=args.include_previews,
        )
    except (OSError, ValueError) as exc:
        print(f"{args.command.capitalize()} failed. {exc}", file=sys.stderr)
        return 1
    for path in paths:
        print(f"Wrote {path}")
    return 0


def _report_run(directory: Path) -> int:
    try:
        with ExitStack() as stack:
            try:
                predictions = stack.enter_context((directory / "predictions.jsonl").open("rb"))
            except FileNotFoundError:
                pass  # Older archived runs can contain only evaluation outputs.
            else:
                acquire_prediction_lock(predictions)
            for path in build_run_reports(directory):
                print(f"Wrote {path}")
    except (OSError, ValueError) as exc:
        print(f"Report regeneration failed. {exc}", file=sys.stderr)
        return 1
    return 0


def _compare(args: argparse.Namespace) -> int:
    paths = [Path("runs") / path if path.parent == Path(".") and not path.is_dir() else path
             for path in (args.run_a, args.run_b)]
    try:
        a, b = load_runs(paths)
    except (OSError, ValueError) as exc:
        print(f"채점 결과를 읽을 수 없습니다. {exc}", file=sys.stderr)
        return 1
    result = paired_compare(a.results, b.results, seed=args.seed)
    payload = mask_secrets(asdict(result), redact=a.report_redact, mask_fields=False)
    payload = mask_secrets(payload, redact=b.report_redact, mask_fields=False)
    if a.meta["track"] != b.meta["track"]:
        payload["track_warning"] = TRACK_MISMATCH_WARNING
    if args.json:
        print(json.dumps(payload, ensure_ascii=False))
        return 0
    print(f"짝 비교 · A {a.run_id} · B {b.run_id}")
    if payload.get("track_warning"):
        print(payload["track_warning"])
    print(f"A만 정답 {result.a_only} · B만 정답 {result.b_only} · 둘 다 정답 {result.both} · 둘 다 오답 {result.neither}")
    print(f"n = {result.n} · 제외 {result.excluded}문항")
    if result.delta is not None and result.ci_low is not None and result.ci_high is not None:
        print(f"EX A {result.ex_a:.1%} · B {result.ex_b:.1%}")
        print(f"ΔEX {result.delta * 100:+.1f}%p (95% 구간 {result.ci_low * 100:+.1f} ~ {result.ci_high * 100:+.1f})")
    else:
        print("ΔEX —")
    p = result.mcnemar_p
    probability = "—" if p is None else f"{p:.3g}" if p < 0.001 else f"{p:.3f}"
    print(f"McNemar p = {probability}")
    if result.n < 30 or result.a_only + result.b_only < 10:
        print("표본이 작아 차이를 단정하기 어렵습니다")
    for label, key in (("A만 정답", "a_only_ids"), ("B만 정답", "b_only_ids")):
        print(f"{label} ID · {', '.join(payload[key]) or '—'}")
    return 0


def _leak_scan(args: argparse.Namespace) -> int:
    redact = None
    try:
        config = load_config(args.config, defer_dataset=True) if args.config else Config()
        store = SettingsStore(args.settings, args.config)
        redact = secret_pattern([asdict(config), *store.redaction_sources()])
        if not args.run_dir.is_dir():
            raise ConfigError(f"실행 폴더를 찾을 수 없습니다. {args.run_dir}")
        items = benchmark_items(_with_dataset_settings(config, store))
        path = args.run_dir / "summary.json"
        summary = json.loads(path.read_bytes()) if path.is_file() else {}
        meta = summary.get("meta", {})
        trace_limit = meta.get("config", {}).get("trace", {}).get("max_chars", config.trace.max_chars)
        scan = scan_traces(args.run_dir, items, trace_limit=trace_limit,
                           system_type=meta.get("system_type"), redact=redact)
    except (OSError, ValueError) as exc:
        print(mask_secrets(str(exc), redact=redact), file=sys.stderr)
        return 1
    print(f"검사한 트레이스 {scan.checked_traces}개 · 정답 SQL 일치 {len(scan.hits)}건 · "
          f"잘린 트레이스 {scan.truncated_traces}개")
    for hit in scan.hits:
        print(json.dumps(asdict(hit), ensure_ascii=False))
    return 0


def _ledger(args: argparse.Namespace) -> int:
    try:
        path = args.runs_dir / LEDGER_NAME
        rows = read_ledger(path)
        if args.csv is not None:
            if args.csv.resolve() == path.resolve():
                raise ValueError("Choose a CSV output path other than the ledger")
            write_ledger_csv(rows, args.csv, runs_dir=args.runs_dir)
            print(f"Wrote {args.csv}")
            return 0
    except (OSError, ValueError) as exc:
        print(f"Ledger failed. {exc}", file=sys.stderr)
        return 1
    if not rows:
        print("No completed evaluations in the ledger.")
        return 0

    def score(value: float | None, *, rate: bool = False) -> str:
        return "–" if value is None else f"{value:.1%}" if rate else f"{value:.1f}"

    table = [("Run", "Finished (UTC)", "System", "Items", "Index", "EX", "R-VES", "Valid SQL", "p50 ms", "Tools",
              "Track", "Prompt leakage")]
    table.extend((
        row["run_id"], row["finished_at"], row.get("system") or "–", str(row.get("items", "–")),
        score(row.get("benchmark_index")), score(row.get("ex"), rate=True), score(row.get("r_ves")),
        score(row.get("valid_sql_rate"), rate=True), score(row.get("latency_p50_ms")), score(row.get("tool_calls_mean")),
        "실행 허용" if row.get("track") == "exec" else "–",
        "유출 의심" if row.get("prompt_leakage_suspected") else "–",
    ) for row in rows)
    widths = [max(map(len, column)) for column in zip(*table, strict=True)]
    for row in table:
        print("  ".join(value.ljust(width) for value, width in zip(row, widths, strict=True)).rstrip())
    return 0


def _serve(args: argparse.Namespace) -> int:
    import uvicorn

    from nl2sql_bench.web.app import create_app

    if not 1 <= args.port <= 65535:
        print("Port must be between 1 and 65535", file=sys.stderr)
        return 1
    try:
        store = SettingsStore(args.settings, args.config)
        app = create_app(args.config, args.runs_dir, settings_path=args.settings)
        store.load()
    except (ConfigError, OSError) as exc:
        print(f"Could not start the web app. {exc}", file=sys.stderr)
        return 1
    host = "127.0.0.1"
    print(f"http://{host}:{args.port}", flush=True)
    uvicorn.run(app, host=host, port=args.port, workers=1, proxy_headers=False, access_log=False)
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if args.command == "validate":
        return _validate(args.config, args.execute, args.settings)
    if args.command == "evaluate":
        return _evaluate(args.config, args.run, args.settings)
    if args.command == "judge":
        return _judge(args.run_dir, SettingsStore(args.settings, None), model=args.model, limit=args.limit)
    if args.command == "ch-check":
        return _ch_check(args)
    if args.command in ("generate", "run"):
        return _generate(args)
    if args.command == "mcp-tools":
        return _mcp_tools(args)
    if args.command == "mcp-import-opencode":
        return _mcp_import_opencode(args)
    if args.command == "serve":
        return _serve(args)
    if args.command == "dataset":
        return _dataset(args)
    if args.command == "compare":
        return _compare(args)
    if args.command == "leak-scan":
        return _leak_scan(args)
    if args.command == "prompts":
        return _prompts(args)
    if args.command == "presets":
        return _presets(args)
    if args.command == "gold":
        return _gold(args)
    if args.command == "report-run":
        return _report_run(args.run_dir)
    if args.command == "ledger":
        return _ledger(args)

    return _report(args)


if __name__ == "__main__":
    sys.exit(main())
