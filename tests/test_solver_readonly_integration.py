import subprocess
import time
from urllib.request import urlopen

import clickhouse_connect
import pytest
from clickhouse_connect.driver.exceptions import DatabaseError

from nl2sql_bench.config import ClickHouseConfig, ClickHouseProfile
from nl2sql_bench.executor.solver_sql import ExecLimits, SolverClickHouseExecutor


@pytest.mark.integration
def test_clickhouse_readonly_user_refuses_mutation_with_grant() -> None:
    """Run against a disposable Docker server and a synthetic table."""
    container = subprocess.check_output([
        "docker", "run", "--rm", "-d", "-p", "127.0.0.1::8123",
        "-e", "CLICKHOUSE_SKIP_USER_SETUP=1", "--ulimit", "nofile=262144:262144",
        "clickhouse/clickhouse-server:latest",
    ], text=True, timeout=120).strip()
    try:
        endpoint = subprocess.check_output(["docker", "port", container, "8123/tcp"], text=True, timeout=10).strip()
        port = int(endpoint.rsplit(":", 1)[1])
        deadline = time.monotonic() + 60
        while True:
            try:
                with urlopen(f"http://127.0.0.1:{port}/ping", timeout=1) as response:
                    assert response.read().strip() == b"Ok."
                break
            except OSError:
                if time.monotonic() >= deadline:
                    pytest.fail("Docker ClickHouse did not become ready")
                time.sleep(0.25)
        subprocess.run(["docker", "exec", container, "clickhouse-client", "--multiquery", "--query", """
            CREATE TABLE default.solver_test (id UInt64) ENGINE=MergeTree ORDER BY id;
            INSERT INTO default.solver_test VALUES (1), (2), (3);
            CREATE USER solver_test_user SETTINGS readonly = 1;
            GRANT SELECT, ALTER DELETE ON default.solver_test TO solver_test_user;
        """], check=True, timeout=30)
        executor = SolverClickHouseExecutor(ClickHouseConfig(default=ClickHouseProfile(
            port=port, username="solver_test_user", use_env_proxy=False, settings_mode="auto",
        )), ExecLimits(max_result_rows=2, preview_rows=1))
        preview = executor.execute("127.0.0.1", "SELECT id FROM solver_test ORDER BY id LIMIT 2")
        assert preview.ok and preview.row_count == 2 and preview.rows == [["1"]]
        assert executor.effective_modes() == {"127.0.0.1": "none"}
        assert executor.execute("127.0.0.1", "SELECT id FROM solver_test").error_category == "too_many_rows"
        for statement in ("DESCRIBE TABLE solver_test", "SHOW CREATE TABLE solver_test", "SHOW TABLES"):
            result = executor.execute("127.0.0.1", statement)
            assert result.ok, result.error
        # The database must refuse the mutation when a caller connects directly.
        with clickhouse_connect.get_client(host="127.0.0.1", port=port, username="solver_test_user") as client:
            with pytest.raises(DatabaseError, match=r"(?i)read[ -]?only") as error:
                client.command("ALTER TABLE default.solver_test DELETE WHERE id = 1")
            assert error.value.code == 164
            assert client.command("SELECT count() FROM default.solver_test") == 3
    finally:
        subprocess.run(["docker", "rm", "-f", container], stdout=subprocess.DEVNULL, check=True, timeout=30)
