import argparse
import asyncio
import sys
from collections import Counter
from collections.abc import Sequence

from nl2sql_bench.config import ConfigError, load_config
from nl2sql_bench.dataset import load_dataset
from nl2sql_bench.executor.clickhouse import ClickHouseExecutor
from nl2sql_bench.pipeline.evaluate import evaluate
from nl2sql_bench.pipeline.generate import generate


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

    report = commands.add_parser("report", help="Build an offline HTML dashboard")
    report.add_argument("--runs", nargs="+", required=True)
    report.add_argument("--out", required=True)

    export = commands.add_parser("export", help="Export scored predictions")
    export.add_argument("--runs", nargs="+", required=True)
    export.add_argument("--format", choices=("csv", "xlsx", "jsonl"), required=True)
    export.add_argument("--out", required=True)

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
    for difficulty, count in sorted(Counter(item.difficulty for item in items).items()):
        print(f"  {difficulty}: {count}")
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


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if args.command == "validate":
        return _validate(args.config, args.execute)
    if args.command == "evaluate":
        return _evaluate(args.config, args.run)
    if args.command in ("generate", "run"):
        return _generate(args)

    print("not implemented yet")
    return 2


if __name__ == "__main__":
    sys.exit(main())
