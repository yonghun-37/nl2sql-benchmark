import argparse
import asyncio
import sys
from collections import Counter
from collections.abc import Sequence
from dataclasses import asdict

from nl2sql_bench.config import ConfigError, SystemConfig, load_config, mask_secrets, secret_pattern
from nl2sql_bench.dataset import load_dataset
from nl2sql_bench.executor.clickhouse import ClickHouseExecutor
from nl2sql_bench.pipeline.evaluate import evaluate
from nl2sql_bench.pipeline.generate import generate
from nl2sql_bench.report.dashboard import build_dashboard
from nl2sql_bench.report.export import export_runs
from nl2sql_bench.report.load import load_runs
from nl2sql_bench.scoring.metrics import order_difficulties
from nl2sql_bench.systems.base import open_system_mcp


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="nlb", description="Benchmark NL2SQL systems")
    commands = parser.add_subparsers(dest="command", required=True)

    validate = commands.add_parser("validate", help="Check the golden dataset")
    validate.add_argument("--config", required=True)
    validate.add_argument("--exec", dest="execute", action="store_true", help="Execute every gold SQL query")

    for command, help_text in (("generate", "Generate SQL predictions"), ("run", "Generate and score SQL predictions")):
        generate_command = commands.add_parser(command, help=help_text)
        generate_command.add_argument("--config", required=True)
        generate_command.add_argument("--system", required=True)
        generate_command.add_argument("--run-id")
        generate_command.add_argument("--resume", action="store_true")
        generate_command.add_argument("--limit", type=int)
        generate_command.add_argument("--difficulty")
        generate_command.add_argument("--ids", help="Comma-separated question IDs")

    evaluate = commands.add_parser("evaluate", help="Score SQL predictions")
    evaluate.add_argument("--config", required=True)
    evaluate.add_argument("--run", required=True)

    mcp_tools = commands.add_parser("mcp-tools", help="List the OpenMetadata tools exposed to a system")
    mcp_tools.add_argument("--config", required=True)
    mcp_tools.add_argument("--system", required=True)

    report = commands.add_parser("report", help="Build an offline HTML dashboard")
    report.add_argument("--runs", nargs="+", required=True)
    report.add_argument("--out", required=True)

    export = commands.add_parser("export", help="Export scored predictions")
    export.add_argument("--runs", nargs="+", required=True)
    export.add_argument("--format", choices=("csv", "xlsx", "jsonl"), required=True)
    export.add_argument("--out", required=True)

    serve = commands.add_parser("serve", help="Serve the local benchmark web app")
    serve.add_argument("--config", required=True)
    serve.add_argument("--runs-dir", default="runs")
    serve.add_argument("--port", type=int, default=8765)

    return parser


def _validate(config_path: str, execute: bool) -> int:
    try:
        config = load_config(config_path)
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


def _evaluate(config_path: str, run_dir: str) -> int:
    try:
        config = load_config(config_path)
        evaluate(config, run_dir, ClickHouseExecutor(config.clickhouse))
    except (OSError, ValueError) as exc:
        print(f"Evaluation failed. {exc}", file=sys.stderr)
        return 1
    print(f"Wrote results.jsonl and summary.json to {run_dir}")
    return 0


def _generate(args: argparse.Namespace) -> int:
    try:
        config = load_config(args.config)
        ids = [item_id.strip() for item_id in args.ids.split(",") if item_id.strip()] if args.ids is not None else None
        run_dir = asyncio.run(generate(
            config, args.system, run_id=args.run_id, resume=args.resume, limit=args.limit,
            difficulty=args.difficulty, ids=ids,
        ))
    except (OSError, ValueError) as exc:
        print(f"Generation failed. {exc}", file=sys.stderr)
        return 1

    print(f"Wrote predictions.jsonl to {run_dir}")
    if args.command == "run":
        return _evaluate(args.config, str(run_dir))
    return 0


async def _mcp_tool_names(system: SystemConfig) -> list[str]:
    async with open_system_mcp(system) as (_, tools, _):
        return [tool.name for tool in tools]


def _mcp_tools(config_path: str, system_name: str) -> int:
    try:
        config = load_config(config_path)
        systems = [system for system in config.systems if system.name == system_name]
        if len(systems) != 1:
            raise ConfigError(f"Expected one configured system named {system_name}")
        tools = asyncio.run(_mcp_tool_names(systems[0]))
    except (OSError, ValueError) as exc:
        print(f"MCP tool inspection failed. {exc}", file=sys.stderr)
        return 1
    redact = secret_pattern(asdict(config))
    for name in mask_secrets(tools, redact=redact):
        print(name)
    return 0


def _report(args: argparse.Namespace) -> int:
    try:
        runs = load_runs(args.runs)
        paths = [build_dashboard(runs, args.out)] if args.command == "report" else export_runs(
            runs, args.format, args.out,
        )
    except (OSError, ValueError) as exc:
        print(f"{args.command.capitalize()} failed. {exc}", file=sys.stderr)
        return 1
    for path in paths:
        print(f"Wrote {path}")
    return 0


def _serve(args: argparse.Namespace) -> int:
    import uvicorn

    from nl2sql_bench.web.app import create_app

    if not 1 <= args.port <= 65535:
        print("Port must be between 1 and 65535", file=sys.stderr)
        return 1
    try:
        app = create_app(args.config, args.runs_dir)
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
        return _validate(args.config, args.execute)
    if args.command == "evaluate":
        return _evaluate(args.config, args.run)
    if args.command in ("generate", "run"):
        return _generate(args)
    if args.command == "mcp-tools":
        return _mcp_tools(args.config, args.system)
    if args.command == "serve":
        return _serve(args)

    return _report(args)


if __name__ == "__main__":
    sys.exit(main())
