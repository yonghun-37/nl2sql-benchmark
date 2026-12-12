import json
import os
from codecs import BOM_UTF8
from hashlib import sha256
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from nl2sql_bench.cli import main
from nl2sql_bench.web.app import create_app
from tests.test_settings_web import request, settings_client
from tests.test_web import Solver, await_state, executor, paths


_ENDPOINT = "/api/settings/dataset"


def sample(question: str, host: str = "other.test", difficulty: str = "medium") -> str:
    return json.dumps({"text": question, "gold_sql": "SELECT 1", "db_host": host, "difficulty": difficulty}) + "\n"


def test_dataset_precedence_and_fresh_reads(
    settings_client: TestClient, paths: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = settings_client
    yaml_config, runs = paths
    home = yaml_config.parent
    (home / "staging").mkdir()
    (home / "current").mkdir()
    for directory in ("staging", "current"):
        (home / directory / "gold.jsonl").write_text(sample(directory))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("NLB_TEST_DIR", "staging")
    assert request(client, "GET", _ENDPOINT)["sources"]["path"] == "YAML"
    raw_path = "~/${NLB_TEST_DIR}/gold.jsonl"
    saved = request(client, "PUT", _ENDPOINT, json={"path": raw_path, "field_map": {"question": "text"}})
    assert saved["values"]["path"] == raw_path
    assert saved["sources"]["path"] == saved["sources"]["field_map"]["question"] == "설정"
    assert request(client, "GET", "/api/golden")["items"][0]["question"] == "staging"

    monkeypatch.setenv("NLB_TEST_DIR", "current")
    latest = home / "current/gold.jsonl"
    assert request(client, "GET", "/api/golden")["items"][0]["question"] == "current"
    latest.write_text(sample("first") + sample("second", "new.test", "hard"))
    assert request(client, "GET", "/api/setup")["dataset"]["by_db_host"] == {"new.test": 1, "other.test": 1}
    assert set(request(client, "GET", "/api/settings/clickhouse")["hosts"]) == {"new.test", "other.test"}
    assert request(client, "POST", "/api/questions/resolve", json={})["ids"] == ["q0001", "q0002"]
    assert request(client, "GET", "/api/golden")["items"][0]["question"] == "first"
    request(client, "POST", "/api/runs", 202, json={"system": "sample", "run_id": "override"})
    await_state(client, "override", "done")
    assert json.loads((runs / "override/results.jsonl").read_text().splitlines()[0])["question"] == "first"

    request(client, "PUT", _ENDPOINT, json={"path": "", "field_map": {}})
    assert request(client, "GET", "/api/golden")["items"][0]["question"] == "first"
    assert request(client, "GET", "/api/setup")["dataset"]["by_db_host"] == {"fixture.test": 2}


def test_preview_reports_first_three_errors_and_leaves_settings_unchanged(
    settings_client: TestClient, paths: tuple[Path, Path],
) -> None:
    client = settings_client
    settings = paths[0].parent / "settings/settings.json"
    candidate = paths[0].parent / "preview.jsonl"
    data = sample("valid").encode() + b'{}\n{}\n{}\n{}\n'
    candidate.write_bytes(data)
    before = settings.read_bytes() if settings.exists() else None
    result = request(client, "POST", f"{_ENDPOINT}/check", json={
        "path": str(candidate), "field_map": {"question": "text"},
    })
    assert result["item_count"] == result["db_host_count"] == 1
    assert result["missing_id_count"] == 1
    assert result["by_difficulty"] == {"medium": 1}
    assert result["hash"] == sha256(data).hexdigest()
    assert result["mtime"]
    assert result["error_count"] == 4
    assert [error.split(":")[0] for error in result["errors"]] == ["line 2", "line 3", "line 4"]
    assert "question (text)" in result["errors"][0]
    assert (settings.read_bytes() if settings.exists() else None) == before


@pytest.mark.parametrize("directory", [False, True])
def test_missing_or_unreadable_dataset_blocks_new_runs_with_settings_link(
    settings_client: TestClient, paths: tuple[Path, Path], directory: bool,
) -> None:
    client = settings_client
    invalid = paths[0].parent / "invalid.jsonl"
    if directory:
        invalid.mkdir()
    request(client, "PUT", _ENDPOINT, json={"path": str(invalid)})
    for method, url, kwargs in [
        ("GET", "/api/setup", {}),
        ("GET", "/api/golden", {}),
        ("POST", "/api/runs", {"json": {"system": "sample"}}),
        ("POST", f"{_ENDPOINT}/check", {"json": {"path": str(invalid)}}),
    ]:
        error = request(client, method, url, 422, **kwargs)
        assert error["detail"] == f"골든셋 파일을 찾을 수 없습니다: {invalid}"
        assert error["settings_url"] == "#/settings"
    assert request(client, "GET", _ENDPOINT)["values"]["path"] == str(invalid)
    assert request(client, "GET", "/api/runs") == []


def test_snapshot_warns_after_setting_a_different_path_or_file_hash(
    settings_client: TestClient, paths: tuple[Path, Path],
) -> None:
    client = settings_client
    source = paths[0].parent / "golden.jsonl"
    job = request(client, "POST", "/api/gold/snapshot", 202)
    with client.stream("GET", f"/api/gold/events/{job['job_id']}") as response:
        assert '"job_status":"done"' in response.read().decode().replace(" ", "")
    assert not request(client, "GET", "/api/gold")["different_gold"]
    copy = source.with_name("copy.jsonl")
    copy.write_bytes(source.read_bytes())
    request(client, "PUT", _ENDPOINT, json={"path": str(copy)})
    assert request(client, "GET", "/api/gold")["different_gold"]
    source.write_bytes(source.read_bytes().replace(b"first", b"new question"))
    request(client, "PUT", _ENDPOINT, json={"path": str(source)})
    assert request(client, "GET", "/api/gold")["different_gold"]


def test_editor_rejects_stale_revision_after_path_switch(
    settings_client: TestClient, paths: tuple[Path, Path],
) -> None:
    client = settings_client
    source = paths[0].parent / "golden.jsonl"
    original = source.read_bytes()
    copy = source.with_name("copy.jsonl")
    copy.write_bytes(original)
    os.utime(copy, ns=(source.stat().st_atime_ns, source.stat().st_mtime_ns))
    revision = request(client, "GET", "/api/golden")["revision"]
    request(client, "PUT", _ENDPOINT, json={"path": str(copy)})
    request(client, "PUT", "/api/golden/q1", 409, json={"revision": revision, "question": "stale edit"})
    assert source.read_bytes() == copy.read_bytes() == original


def test_prepared_run_rejects_switch_to_another_file_with_same_ids(paths: tuple[Path, Path]) -> None:
    config, runs = paths
    source = config.parent / "golden.jsonl"
    copy = config.parent / "copy.jsonl"
    copy.write_bytes(source.read_bytes().replace(b"first", b"different question"))
    solver = Solver()
    solver.hold.set()
    with TestClient(
        create_app(config, runs, settings_path=config.parent / "settings.json",
                   snapshots_dir=config.parent / "snapshots", system_factory=solver.open, executor_factory=executor),
        base_url="http://localhost",
    ) as client:
        try:
            request(client, "POST", "/api/runs", 202, json={"system": "sample", "run_id": "blocking"})
            await_state(client, "blocking", "running")
            request(client, "POST", "/api/settings/connections", 201, json={
                "id": "fixture", "name": "Fixture", "base_url": "https://models.test/v1",
            })
            request(client, "POST", "/api/runs", 202, json={
                "run_id": "prepared", "run_name": "sample",
                "spec": {"model": {"connection_id": "fixture", "model_id": "sample"}, "questions": {"ids": ["q1"]}},
            })
            request(client, "PUT", _ENDPOINT, json={"path": str(copy)})
        finally:
            solver.hold.clear()
        assert "골든셋 경로" in await_state(client, "prepared", "failed")["job"]["error"]
    assert "different question" not in solver.questions


def test_dataset_show_uses_effective_mapping_and_reports_hash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    config = Path("config.yaml")
    monkeypatch.setenv("NLB_TEST_QUESTION_COLUMN", "text")
    config.write_text("dataset: {path: unused.jsonl, field_map: {question: '${NLB_TEST_QUESTION_COLUMN}'}}\n")
    data = sample("one") + sample("two", "new.test", "hard")
    Path("chosen.jsonl").write_text(data)
    Path("settings.json").write_text('{"version": 1, "dataset": {"path": "chosen.jsonl"}}')
    assert main(["dataset", "show", "--config", str(config), "--settings", "settings.json"]) == 0
    out, err = capsys.readouterr()
    assert str(tmp_path / "chosen.jsonl") in out and "설정" in out
    assert "문항 수: 2" in out and "호스트 수: 2" in out and "medium: 1" in out and "hard: 1" in out
    assert sha256(data.encode()).hexdigest() in out
    assert "ID가 없는 문항 2개" in err
    assert main(["validate", "--config", str(config), "--settings", "settings.json"]) == 0
    assert "Valid items: 2" in capsys.readouterr().out
    Path("settings.json").write_text(json.dumps({"version": 1, "dataset": {
        "path": "chosen.jsonl", "field_map": {"question": "${NLB_TEST_QUESTION_COLUMN}"},
    }}))
    assert main(["dataset", "show", "--settings", "settings.json"]) == 0
    assert "문항 수: 2" in capsys.readouterr().out


def test_serve_without_config_reports_missing_pieces_and_serves_saved_dataset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    settings = Path("settings.json")
    calls = []

    def run(app: object, **kwargs: object) -> None:
        with TestClient(app, base_url="http://localhost") as client:
            calls.append(request(client, "GET", "/api/setup"))

    monkeypatch.setattr("uvicorn.run", run)
    args = ["serve", "--settings", str(settings)]
    assert main(args) == 0
    assert calls[-1]["missing"] == ["dataset_path", "clickhouse"]
    data = {"version": 1, "dataset": {"path": "saved.jsonl", "field_map": {"question": "text"}}}
    Path("saved.jsonl").write_text(sample("saved"))
    settings.write_text(json.dumps(data))
    assert main(args) == 0
    assert calls[-1]["missing"] == ["clickhouse"]
    data["clickhouse"] = {"default": {"username": "fixture"}}
    settings.write_text(json.dumps(data))
    assert main(args) == 0
    assert calls[-1]["missing"] == [] and calls[-1]["dataset"]["total"] == 1


@pytest.mark.parametrize("content", ["", "{}", '{"version": 1}'])
def test_empty_settings_app_reports_required_configuration(tmp_path: Path, content: str) -> None:
    settings = tmp_path / "settings.json"
    settings.write_text(content)
    with TestClient(create_app(None, tmp_path / "runs", settings_path=settings),
                    base_url="http://localhost") as client:
        setup = request(client, "GET", "/api/setup")
        assert setup["missing"] == ["dataset_path", "clickhouse"]
        assert setup["dataset"]["total"] == 0
        assert request(client, "GET", "/api/runs") == []
        assert isinstance(request(client, "GET", "/api/prompts"), list)
        assert request(client, "GET", _ENDPOINT)["values"]["path"] == ""
        request(client, "GET", "/api/settings/connections")
        request(client, "GET", "/api/settings/clickhouse")
        assert request(client, "GET", "/api/golden", 422)["settings_url"] == "#/settings"
        request(client, "POST", "/api/runs", 422, json={"system": "sample"})


def test_pin_ids_preserves_bytes_and_records_once(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    settings = tmp_path / "settings.json"
    dataset = tmp_path / "golden.jsonl"
    settings.write_text(json.dumps({"version": 1, "dataset": {
        "path": str(dataset), "field_map": {"question": "text", "id": "key"},
    }}))
    explicit = b' { "key":"existing", "text":"one","gold_sql":"SELECT 1","db_host":"test","difficulty":"easy"}\r\n'
    implicit = b'{"text":"two","gold_sql":"SELECT 1","db_host":"test","difficulty":"easy","extra":1.00001e+00 }'
    original = BOM_UTF8 + explicit + implicit
    dataset.write_bytes(original)
    args = ["dataset", "pin-ids", "--settings", str(settings)]
    assert main(args) == 0
    assert "문항 1개" in capsys.readouterr().out
    pinned = BOM_UTF8 + explicit + implicit.replace(b" }", b',"key":"q0002" }')
    assert dataset.read_bytes() == pinned
    mtime = dataset.stat().st_mtime_ns
    assert main(args) == 0
    assert "문항 0개" in capsys.readouterr().out
    assert dataset.read_bytes() == pinned and dataset.stat().st_mtime_ns == mtime
    backup, = tmp_path.glob("golden.jsonl.bak-*")
    assert backup.read_bytes() == original
    entry, = (tmp_path / "golden-edits.jsonl").read_text().splitlines()
    audit = json.loads(entry)
    assert audit["operation"] == "pin_ids" and audit["ids"] == ["q0002"]
    assert audit["changed_fields"] == ["key"]
    assert audit["old_dataset_hash"] == sha256(original).hexdigest()
    assert audit["new_dataset_hash"] == sha256(pinned).hexdigest()


def test_pin_ids_api_rejects_stale_settings_preview(tmp_path: Path) -> None:
    dataset = tmp_path / "golden.jsonl"
    dataset.write_text(sample("before"))
    with TestClient(create_app(None, tmp_path / "runs", settings_path=tmp_path / "settings.json"),
                    base_url="http://localhost") as client:
        draft = {"path": str(dataset), "field_map": {"question": "text"}}
        request(client, "PUT", _ENDPOINT, json=draft)
        preview = request(client, "POST", f"{_ENDPOINT}/check", json=draft)
        stat = dataset.stat()
        dataset.write_text(sample("latest"))
        os.utime(dataset, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        request(client, "POST", f"{_ENDPOINT}/pin-ids", 409, json={"revision": preview["revision"]})
        assert dataset.read_text() == sample("latest")
        preview = request(client, "POST", f"{_ENDPOINT}/check", json=draft)
        assert preview["missing_id_count"] == 1
        pinned = request(client, "POST", f"{_ENDPOINT}/pin-ids", json={"revision": preview["revision"]})
        assert pinned["pinned_count"] == 1 and json.loads(dataset.read_text())["id"] == "q0001"
        assert request(client, "POST", f"{_ENDPOINT}/check", json=draft)["missing_id_count"] == 0
