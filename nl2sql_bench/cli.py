import argparse
import sys
from collections import Counter
from collections.abc import Sequence

from nl2sql_bench.config import ConfigError, load_config
from nl2sql_bench.dataset import load_dataset


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="nlb", description="Benchmark NL2SQL systems")
    commands = parser.add_subparsers(dest="command", required=True)

    validate = commands.add_parser("validate", help="Check the golden dataset schema")
    validate.add_argument("--config", required=True)

    generate = commands.add_parser("generate", help="Generate SQL predictions")
    generate.add_argument("--config", required=True)
    generate.add_argument("--system", required=True)
    generate.add_argument("--run-id")
    generate.add_argument("--resume", action="store_true")
    generate.add_argument("--limit", type=int)
    generate.add_argument("--difficulty")
    generate.add_argument("--ids", help="Comma-separated question IDs")

    evaluate = commands.add_parser("evaluate", help="Score SQL predictions")
    evaluate.add_argument("--config", required=True)
    evaluate.add_argument("--run", required=True)

    run = commands.add_parser("run", help="Generate and score SQL predictions")
    run.add_argument("--config", required=True)
    run.add_argument("--system", required=True)

    report = commands.add_parser("report", help="Build an offline HTML dashboard")
    report.add_argument("--runs", nargs="+", required=True)
    report.add_argument("--out", required=True)

    export = commands.add_parser("export", help="Export scored predictions")
    export.add_argument("--runs", nargs="+", required=True)
    export.add_argument("--format", choices=("csv", "xlsx", "jsonl"), required=True)
    export.add_argument("--out", required=True)

    return parser


def _validate(config_path: str) -> int:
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
    return 1 if errors else 0


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if args.command == "validate":
        return _validate(args.config)

    print("not implemented yet")
    return 2


if __name__ == "__main__":
    sys.exit(main())
