from json import loads
from pathlib import Path
from typing import Any

import pytest
from clickhouse_connect.driver.exceptions import DatabaseError
from clickhouse_connect.driver.query import QueryResult

from nl2sql_bench.cli import main
from nl2sql_bench.config import ClickHouseConfig, ConfigError
from nl2sql_bench.types import ExecResult
from tests.fakes import FakeExecutor


def test_ch_check_uses_effective_profile_and_scrubs_diagnostics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    Path("config.yaml").write_text(
        "dataset: {path: golden.jsonl}\nclickhouse: {default: {password: synthetic-db-password}}\n"
    )
    Path("golden.jsonl").write_text(
        '{"id":"q1","question":"One","gold_sql":"SELECT missing","db_host":"local","difficulty":"easy"}\n'
        '{"id":"q2","question":"Two","gold_sql":"SELECT 2","db_host":"local","difficulty":"easy"}\n'
        '{"id":"q3","question":"Three","gold_sql":"SELECT 3","db_host":"elsewhere","difficulty":"easy"}\n'
    )

    class Client:
        server_settings: dict[str, object] = {}
        sends_settings = False

        def set_client_setting(self, key: str, value: object) -> None:
            self.sends_settings = True

        def query(self, sql: str, *, settings: dict[str, object] | None = None) -> QueryResult:
            if sql.startswith("SELECT version"):
                return QueryResult(result_set=[("25.8", "reader", "test", 1)])
            if settings or self.sends_settings:
                raise DatabaseError("Cannot modify settings in readonly mode", code=164)
            if sql == "SELECT getSetting('readonly')":
                return QueryResult(result_set=[(1,)])
            assert sql == "SELECT missing"
            raise DatabaseError("unknown table synthetic-db-password", code=60)

    def connect(**options: object) -> Client:
        assert options["host"] == "local"
        assert options["password"] == "synthetic-db-password"
        return Client()

    monkeypatch.setattr("clickhouse_connect.get_client", connect)
    assert main(["ch-check", "--config", "config.yaml", "--host", "local", "--sample", "1"]) == 1
    output = capsys.readouterr().out
    assert "settings_mode auto가 자동으로 전환합니다" in output
    assert "unknown_table" in output and "60" in output and "기본 DB" in output
    assert "unknown table ***" in output and "synthetic-db-password" not in output
    assert "q2" not in output and "elsewhere" not in output


def test_mcp_import_opencode_line_comments_references_and_collision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    source = Path("opencode.jsonc")
    source.write_text(
        r'''
{
  // Import remote MCP servers.
  "mcp": {
    "meta": {"type": "remote", "url": "https://tools.test/mcp//v1",
             "headers": {"authorization": "bearer   fixture-\nimported-token"}},
    "deferred": {"type": "remote", "url": "https://other.test/mcp",
                 "headers": {"Authorization": "Bearer {env:OPENCODE_TEST_TOKEN}"}}, // keep reference
    "local": {"type": "local", "command": ["fixture"]}
  }
}
''',
        encoding="utf-8",
    )
    assert main(["mcp-import-opencode"]) == 0
    output = capsys.readouterr()
    assert "meta" in output.out and "deferred" in output.out and "***" in output.out
    assert "fixture-imported-token" not in output.out + output.err
    settings_path = Path(".nlb/settings.json")
    servers = {entry["id"]: entry for entry in loads(settings_path.read_text())["mcp_servers"]}
    assert set(servers) == {"meta", "deferred"}
    assert servers["meta"]["url"] == "https://tools.test/mcp//v1"
    assert servers["meta"]["transport"] == "auto" and servers["meta"]["auth"] == "bearer"
    assert servers["meta"]["token"] == "fixture-imported-token"
    assert servers["deferred"]["token"] == "${OPENCODE_TEST_TOKEN}"

    updated = source.read_text().replace("tools.test", "changed.test")
    source.write_text(updated)
    assert main(["mcp-import-opencode", str(source)]) == 0
    assert "meta" in capsys.readouterr().out
    assert {entry["id"]: entry for entry in loads(settings_path.read_text())["mcp_servers"]} == servers


def test_validate_example_without_service_credentials(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(Path(__file__).resolve().parents[1])
    for name in ("CH_USER", "CH_PASSWORD", "LITELLM_BASE_URL", "LITELLM_API_KEY", "OM_MCP_URL", "OM_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr("nl2sql_bench.config._read_dotenv", lambda path: {})

    assert main(["validate", "--config", "configs/example.yaml"]) == 0
    output = capsys.readouterr()
    assert "Valid items: 12" in output.out
    assert "By difficulty\n  easy: 4\n  medium: 4\n  hard: 4\n" in output.out
    assert "Errors: 0" in output.out
    assert output.err == ""


def test_validate_reports_unresolved_dataset_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("NLB_TEST_GOLDEN_PATH", raising=False)
    Path("config.yaml").write_text("dataset: {path: '${NLB_TEST_GOLDEN_PATH}'}\n", encoding="utf-8")

    assert main(["validate", "--config", "config.yaml"]) == 1
    assert "Missing environment variable NLB_TEST_GOLDEN_PATH" in capsys.readouterr().err


def test_validate_reports_invalid_difficulty_weights(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    dataset = tmp_path / "golden.jsonl"
    dataset.touch()
    config = tmp_path / "config.yaml"
    config.write_text(f"dataset: {{path: {dataset}}}\nscoring: {{difficulty_weights: null}}\n", encoding="utf-8")

    assert main(["validate", "--config", str(config)]) == 1
    assert "scoring.difficulty_weights must be a mapping" in capsys.readouterr().err


def test_validate_reports_counts_and_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    Path("config.yaml").write_text("dataset: {path: golden.jsonl}\n", encoding="utf-8")
    row = (
        '{"question":"How many?","gold_sql":"SELECT 1","db_host":"192.0.2.1","difficulty":"easy"}\n'
    )
    dataset = Path("golden.jsonl")
    dataset.write_text(row, encoding="utf-8")
    args = ["validate", "--config", "config.yaml"]

    assert main(args) == 0
    stdout, stderr = capsys.readouterr()
    assert stdout.splitlines() == [
        "Valid items: 1", "By difficulty", "  easy: 1", "By db_host", "  192.0.2.1: 1", "Errors: 0"
    ]
    assert stderr == ""

    dataset.write_text(row + "not-json\n", encoding="utf-8")
    assert main(args) == 1
    stdout, stderr = capsys.readouterr()
    assert "Errors: 1" in stdout
    assert "line 2: invalid JSON" in stderr


@pytest.mark.parametrize("profile_error", [False, True])
def test_validate_exec_reports_each_gold_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    profile_error: bool,
) -> None:
    monkeypatch.chdir(tmp_path)
    Path("config.yaml").write_text("dataset: {path: golden.jsonl}\n")
    Path("golden.jsonl").write_text(
        '{"id":"bad","question":"Missing?","gold_sql":"SELECT missing","db_host":"a","difficulty":"easy"}\n'
        '{"id":"ok","question":"One?","gold_sql":"SELECT 1","db_host":"a","difficulty":"easy"}\n'
    )
    calls: list[tuple[str, str]] = []

    class RecordingExecutor(FakeExecutor):
        def execute(self, host: str, sql: str) -> ExecResult:
            calls.append((host, sql))
            if profile_error and sql == "SELECT missing":
                raise ConfigError("missing host profile credentials")
            return super().execute(host, sql)

    def make_executor(config: ClickHouseConfig) -> FakeExecutor:
        return RecordingExecutor({
            "SELECT missing": ExecResult(False, error="unknown column"),
            "SELECT 1": ExecResult(True),
        })

    monkeypatch.setattr("nl2sql_bench.cli.ClickHouseExecutor", make_executor, raising=False)
    assert main(["validate", "--config", "config.yaml", "--exec"]) == 1
    assert calls == [("a", "SELECT missing"), ("a", "SELECT 1")]
    output = capsys.readouterr()
    assert "Gold execution failures: 1" in output.out
    expected_error = "missing host profile credentials" if profile_error else "unknown column"
    assert f"bad: {expected_error}" in output.err


def test_evaluate_cli_writes_summary_for_external_predictions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    Path("config.yaml").write_text("dataset: {path: golden.jsonl}\n")
    Path("golden.jsonl").write_text(
        '{"id":"q1","question":"One?","gold_sql":"SELECT 1","db_host":"a","difficulty":"easy"}\n'
    )
    run_dir = Path("runs/external")
    run_dir.mkdir(parents=True)
    (run_dir / "predictions.jsonl").write_text('{"id":"q1","pred_sql":"SELECT 1"}\n')

    def make_executor(config: ClickHouseConfig) -> FakeExecutor:
        return FakeExecutor({"SELECT 1": ExecResult(True, ("answer",), ((1,),))})

    monkeypatch.setattr("nl2sql_bench.cli.ClickHouseExecutor", make_executor, raising=False)
    assert main(["evaluate", "--config", "config.yaml", "--run", str(run_dir)]) == 0
    summary = loads((run_dir / "summary.json").read_text())
    assert summary["meta"]["run_id"] == "external"
    assert summary["metrics"]["overall"]["ex"] == 1


@pytest.mark.parametrize(
    "args",
    [
        ["report", "--runs", "runs/one", "runs/two", "--out", "reports/dashboard.html"],
        ["export", "--runs", "runs/sample", "--format", "jsonl", "--out", "reports/raw.jsonl"],
    ],
)
def test_reporting_commands_require_evaluated_runs(
    args: list[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    assert main(args) == 1
    assert "summary.json" in capsys.readouterr().err
    assert not Path("reports").exists()


@pytest.mark.parametrize("port", [None, 9000])
def test_serve_prints_url_and_binds_to_loopback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str], port: int | None,
) -> None:
    config = tmp_path / "config.yaml"
    config.write_text("dataset: {path: golden.jsonl}\n")
    options: dict[str, Any] = {}

    def run(app: Any, **kwargs: Any) -> None:
        options.update(kwargs)
        assert any(route.path == "/api/setup" for route in app.routes)

    monkeypatch.setattr("uvicorn.run", run)
    args = ["serve", "--config", str(config), "--runs-dir", str(tmp_path / "runs"),
            "--settings", str(tmp_path / ".nlb" / "settings.json")]
    if port is not None:
        args.extend(["--port", str(port)])
    assert main(args) == 0
    assert options["host"] == "127.0.0.1"
    assert options["port"] == (port or 8765)
    assert f"http://127.0.0.1:{port or 8765}" in capsys.readouterr().out


def test_gold_snapshot_cli_selects_ids_and_presets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    Path("config.yaml").write_text(
        "dataset: {path: golden.jsonl}\nquestion_presets: [{name: small, ids: [q2]}]\n"
    )
    Path("golden.jsonl").write_text(
        '{"id":"q1","question":"One","gold_sql":"SELECT 1","db_host":"local","difficulty":"easy"}\n'
        '{"id":"q2","question":"Two","gold_sql":"SELECT 2","db_host":"local","difficulty":"easy"}\n'
    )
    fake = FakeExecutor({"SELECT 1": ExecResult(True, ("n",), [(1,)])})
    monkeypatch.setattr("nl2sql_bench.cli.ClickHouseExecutor", lambda _: fake)
    assert main(["gold", "status"]) == 0
    assert "No active gold snapshot" in capsys.readouterr().out
    assert main(["gold", "snapshot", "--config", "config.yaml", "--ids", "q1"]) == 0
    manifest = next(Path("gold_snapshots").glob("*/manifest.json"))
    assert [row["id"] for row in loads(manifest.read_text())["items"]] == ["q1"]
    assert main(["gold", "verify", "--config", "config.yaml"]) == 0
    fake.results["SELECT 2"] = ExecResult(True, ("n",), [(2,)])
    assert main(["gold", "snapshot", "--config", "config.yaml", "--preset", "small"]) == 0
    current = Path("gold_snapshots/current").read_text().strip()
    manifest = Path("gold_snapshots") / current / "manifest.json"
    assert [row["id"] for row in loads(manifest.read_text())["items"]] == ["q2"]
    fake.results["SELECT 2"] = ExecResult(True, ("n",), [(3,)])
    assert main(["gold", "verify", "--config", "config.yaml"]) == 1
    assert "q2: result_changed" in capsys.readouterr().out
