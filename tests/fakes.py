from nl2sql_bench.types import ExecResult


class FakeExecutor:
    def __init__(self, results: dict[str, ExecResult]) -> None:
        self.results = results

    def execute(self, host: str, sql: str) -> ExecResult:
        return self.results[sql]
