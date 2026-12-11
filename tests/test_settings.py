import json
import stat
from base64 import urlsafe_b64encode
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from nl2sql_bench.config import ConfigError


@pytest.mark.parametrize(("pasted", "expected"), [
    ("Bearer x", "x"), ("bearer   x", "x"), ('"x"', "x"), ("' x '", "x"),
    ("x\n", "x"), ("x\ny", "xy"), (' "BEARER x\r\n.y~+/=" ', "x.y~+/="),
    ('  bearer  "x\ny" ', "xy"), ("'Bearer '", ""), ('""x""', '"x"'),
])
def test_normalize_secret(pasted: str, expected: str) -> None:
    from nl2sql_bench.settings import normalize_secret

    assert normalize_secret(pasted) == expected


def test_normalize_rejects_invalid_internal_whitespace() -> None:
    from nl2sql_bench.settings import normalize_secret

    with pytest.raises(ConfigError, match="토큰에 공백이나 줄바꿈이 섞여 있습니다"):
        normalize_secret("x y!")


@pytest.mark.parametrize("days", [-1, 1, None])
def test_jwt_summary_uses_only_selected_claims(days: int | None) -> None:
    from nl2sql_bench.settings import token_summary

    payload = {"sub": "ingestion-bot", "iss": "fixture", "other": "synthetic-hidden-claim"}
    expires = None if days is None else datetime.now(UTC) + timedelta(days=days)
    if expires is not None:
        payload["exp"] = int(expires.timestamp())
    encoded = urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    token = f"e30.{encoded}.c2ln"

    summary = token_summary(token)
    assert summary.startswith(f"토큰 {len(token)}자 · JWT")
    assert "sub=ingestion-bot" in summary and "iss=fixture" in summary
    assert token not in summary and "synthetic-hidden-claim" not in summary
    assert ("만료됨" in summary) == (days == -1)
    if expires is None:
        assert "만료" not in summary
    else:
        assert expires.astimezone().strftime("%Y-%m-%d %H:%M") in summary


def test_token_summary_handles_opaque_and_undecodable_tokens() -> None:
    from nl2sql_bench.settings import token_summary

    assert token_summary("fixture-opaque") == "토큰 14자 · JWT 아님"
    assert token_summary("abc._w.xyz") == "토큰 10자 · JWT"


def test_settings_import_preserves_references_and_only_runs_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from nl2sql_bench.settings import SettingsStore

    monkeypatch.setenv("TEST_NLB_KEY", "synthetic-original-key")
    config = tmp_path / "config.yaml"
    config.write_text(
        "dataset: {path: unused}\nsystems:\n"
        "  - name: legacy\n    type: llm_mcp\n"
        "    llm: {provider: openai_compat, model: fixture, base_url: 'https://models.test/v1',"
        " api_key: '${TEST_NLB_KEY}', use_env_proxy: false}\n"
        "    mcp: {url: 'https://tools.test/mcp', token: '${TEST_NLB_TOKEN}',"
        " tool_allowlist: ['lookup'], transport: sse, use_env_proxy: false}\n",
        encoding="utf-8",
    )
    path = tmp_path / "custom" / "settings.json"
    store = SettingsStore(path, config)
    settings = store.load()
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert settings["connections"][0]["api_key"] == "${TEST_NLB_KEY}"
    assert settings["connections"][0]["use_env_proxy"] is False
    assert settings["mcp_servers"][0]["default_tools"] == ["lookup"]
    assert settings["mcp_servers"][0]["use_env_proxy"] is False
    assert settings["mcp_servers"][0]["transport"] == "sse"
    monkeypatch.setenv("TEST_NLB_KEY", "synthetic-rotated-key")
    assert store.resolve(settings["connections"][0])["api_key"] == "synthetic-rotated-key"
    config.unlink()
    assert store.load() == settings


def test_failed_atomic_replace_keeps_previous_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from nl2sql_bench.settings import SettingsStore

    config = tmp_path / "config.yaml"
    config.write_text("dataset: {path: unused}\n", encoding="utf-8")
    path = tmp_path / "private" / "settings.json"
    store = SettingsStore(path, config)
    original = store.load()

    def fail_replace(self: Path, target: Path) -> Path:
        assert self.parent == target.parent
        assert stat.S_IMODE(self.stat().st_mode) == 0o600
        assert json.loads(self.read_text())["defaults"]["max_steps"] == 7
        raise OSError("fixture replace failure")

    with monkeypatch.context() as patch:
        patch.setattr(Path, "replace", fail_replace)
        with pytest.raises(OSError, match="fixture replace failure"):
            store.update(lambda data: data["defaults"].update(max_steps=7))
    assert store.load() == original
    assert not list(path.parent.glob("*.tmp"))


def test_unknown_settings_version_is_rejected(tmp_path: Path) -> None:
    from nl2sql_bench.settings import SettingsStore

    path = tmp_path / "settings.json"
    path.write_text('{"version": 2}', encoding="utf-8")
    with pytest.raises(ConfigError, match="version"):
        SettingsStore(path, tmp_path / "unused.yaml").load()


def test_migration_does_not_write_an_unusable_connection(tmp_path: Path) -> None:
    from nl2sql_bench.settings import SettingsStore

    config = tmp_path / "config.yaml"
    config.write_text(
        "dataset: {path: unused}\nsystems:\n"
        "  - name: legacy\n    type: llm_only\n"
        "    llm: {provider: openai_compat, model: fixture, base_url: 'https://user:synthetic@models.test/v1'}\n",
        encoding="utf-8",
    )
    path = tmp_path / ".nlb" / "settings.json"
    store = SettingsStore(path, config)
    assert store.load()["connections"] == []
    assert store.load()["connections"] == []
    assert "synthetic" not in path.read_text()
