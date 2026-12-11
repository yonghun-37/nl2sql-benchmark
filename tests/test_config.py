import os
from pathlib import Path

import pytest

from nl2sql_bench.config import ConfigError, load_config, require_resolved


def test_env_substitution_and_dotenv_precedence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("NLB_TEST_ROOT", "other: # directory")
    monkeypatch.delenv("NLB_TEST_DATASET", raising=False)
    Path(".env").write_text(
        "# local defaults\nNLB_TEST_ROOT=ignored\n\nexport NLB_TEST_DATASET='gold #1' # comment\n",
        encoding="utf-8",
    )
    path = Path("config.yaml")
    path.write_text(
        "dataset:\n  path: ${NLB_TEST_ROOT}/${NLB_TEST_DATASET}.jsonl\n", encoding="utf-8"
    )

    config = load_config(path)

    assert config.dataset.path == "other: # directory/gold #1.jsonl"
    assert "NLB_TEST_DATASET" not in os.environ
    unresolved = load_config(path, env_file=None)
    assert unresolved.dataset.path == "other: # directory/${NLB_TEST_DATASET}.jsonl"
    with pytest.raises(ConfigError, match="Missing environment variable NLB_TEST_DATASET"):
        require_resolved(unresolved.dataset.path)


def test_only_missing_references_are_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NLB_TEST_TOKEN", "literal-${NLB_TEST_LITERAL}")
    monkeypatch.delenv("NLB_TEST_MCP_URL", raising=False)
    path = tmp_path / "config.yaml"
    path.write_text(
        """
dataset: {path: golden.jsonl}
systems:
  - name: sample
    type: llm_mcp
    llm: {provider: openai_compat, model: sample, api_key: '${NLB_TEST_TOKEN}'}
    mcp: {url: 'https://${NLB_TEST_MCP_URL}/mcp'}
""",
        encoding="utf-8",
    )

    config = load_config(path, env_file=None)

    require_resolved(config.systems[0].llm)
    assert config.systems[0].llm.use_env_proxy is True
    assert config.systems[0].mcp and config.systems[0].mcp.transport == "auto"
    assert config.systems[0].mcp.use_env_proxy is True
    assert config.masked_dump()["systems"][0]["mcp"]["url"] == "https://${NLB_TEST_MCP_URL}/mcp"
    with pytest.raises(ConfigError, match="Missing environment variable NLB_TEST_MCP_URL"):
        require_resolved(config.systems[0].mcp)


def test_masked_dump_covers_default_and_nested_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NLB_TEST_API_KEY", 'fake-key:[#]"quoted"')
    path = tmp_path / "config.yaml"
    path.write_text(
        """
dataset: {path: golden.jsonl, split: test}
clickhouse:
  default: {username: bench, password: fake-default, port: 9000}
  hosts:
    "192.0.2.10": {database: sample, password: fake-override}
systems:
  - name: sample
    type: llm_mcp
    llm: {provider: openai_compat, model: sample, api_key: "${NLB_TEST_API_KEY}"}
    mcp:
      url: "https://metadata.example.test/mcp"
      token: fake-token
      tool_allowlist: [get_table]
      tool_denylist: [execute_query]
""",
        encoding="utf-8",
    )

    config = load_config(path, env_file=None)
    masked = config.masked_dump()

    assert masked["clickhouse"]["default"]["password"] == "***"
    assert masked["clickhouse"]["hosts"]["192.0.2.10"]["password"] == "***"
    assert masked["systems"][0]["llm"]["api_key"] == "***"
    assert masked["systems"][0]["mcp"]["token"] == "***"
    assert masked["systems"][0]["llm"]["model"] == "sample"
    assert masked["systems"][0]["mcp"]["tool_allowlist"] == ["get_table"]
    assert masked["systems"][0]["mcp"]["tool_denylist"] == ["execute_query"]
    assert config.dataset.split == "test"
    assert config.systems[0].llm.api_key == 'fake-key:[#]"quoted"'

    override = config.clickhouse.profile_for("192.0.2.10")
    assert (override.database, override.password, override.port, override.username) == (
        "sample",
        "fake-override",
        9000,
        "bench",
    )
    assert config.clickhouse.profile_for("192.0.2.11").password == "fake-default"


def test_yaml_normalizes_credentials_after_resolving_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("NLB_HYGIENE_TOKEN", "fixture-\nlong-token")
    config_file = tmp_path / "config.yaml"
    config_file.write_text(
        "dataset: {path: unused}\nsystems:\n"
        '  - name: hygiene\n    type: llm_mcp\n'
        '    llm: {provider: openai_compat, model: sample, api_key: \'"fixture-api-key"\'}\n'
        "    mcp: {url: 'https://metadata.example/mcp', token: 'bearer   ${NLB_HYGIENE_TOKEN}'}\n",
        encoding="utf-8",
    )

    resolved = load_config(config_file, env_file=None).systems[0]
    assert resolved.llm.api_key == "fixture-api-key"
    assert resolved.mcp and resolved.mcp.token == "fixture-long-token"
    raw = load_config(config_file, resolve=False).systems[0]
    assert raw.mcp and raw.mcp.token == "bearer   ${NLB_HYGIENE_TOKEN}"
    monkeypatch.delenv("NLB_HYGIENE_TOKEN")
    missing = load_config(config_file, env_file=None).systems[0]
    with pytest.raises(ConfigError, match="Missing environment variable NLB_HYGIENE_TOKEN"):
        require_resolved(missing.mcp)


def test_invalid_yaml_error_excludes_source_values(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text("dataset: {path: golden.jsonl, password: fake-private [}\n", encoding="utf-8")

    with pytest.raises(ConfigError, match="Invalid YAML on line 1") as error:
        load_config(path, env_file=None)

    assert "fake-private" not in str(error.value)


def test_mcp_transport_and_proxy_configuration(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    template = (
        "dataset: {path: golden.jsonl}\nsystems:\n"
        "  - name: sample\n    type: llm_mcp\n"
        "    llm: {provider: openai_compat, model: sample, use_env_proxy: false}\n"
        "    mcp: {url: 'https://metadata.example.test/mcp', transport: TRANSPORT, use_env_proxy: false}\n"
    )
    path.write_text(template.replace("TRANSPORT", "sse"), encoding="utf-8")
    system = load_config(path).systems[0]
    assert system.mcp and system.mcp.transport == "sse" and system.mcp.use_env_proxy is False
    assert system.llm.use_env_proxy is False

    path.write_text(template.replace("TRANSPORT", "synthetic-invalid-transport"), encoding="utf-8")
    with pytest.raises(ConfigError, match="transport must be auto, streamable_http, or sse"):
        load_config(path)
