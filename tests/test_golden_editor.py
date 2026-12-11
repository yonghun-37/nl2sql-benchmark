import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from nl2sql_bench.config import ClickHouseConfig, load_config
from nl2sql_bench.dataset import load_dataset
from nl2sql_bench.gold.snapshot import SnapshotError, create_snapshot, load_current, refresh_snapshot
from nl2sql_bench.types import ExecResult
from nl2sql_bench.web.app import create_app

_HEADERS = {"X-NLB": "1"}
_SECRET = "synthetic-golden-settings-secret"
_LINE = b'{ "question": "Other", "query": "SELECT 2", "host": "fixture.test", "level": "hard" }'
_INITIAL = (
    b'\xef\xbb\xbf{"level":"easy","unknown":{"keep":true},"id":"q1","query":"SELECT 1",'
    b'"host":"fixture.test","question":"First"}\r\n' + _LINE
)


class ExecutorFake:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def execute(self, host: str, sql: str) -> ExecResult:
        self.calls.append((host, sql))
        return ExecResult(True, ("value",), [(len(self.calls) if "now()" in sql else 1,)],
                          ms=2, column_types=("UInt64",))


@pytest.fixture
def editor(tmp_path: Path) -> Iterator[tuple[TestClient, Path, Path, ExecutorFake]]:
    path = tmp_path / "golden.jsonl"
    path.write_bytes(_INITIAL)
    config = tmp_path / "config.yaml"
    config.write_text(
        f"dataset: {{path: {path}, field_map: {{gold_sql: query, db_host: host, difficulty: level}}}}\n",
        encoding="utf-8",
    )
    settings = tmp_path / ".nlb" / "settings.json"
    settings.parent.mkdir()
    settings.write_text(json.dumps({"version": 1, "connections": [{
        "id": "test", "name": "Test", "base_url": "http://localhost", "api_key": _SECRET,
    }]}), encoding="utf-8")
    fake = ExecutorFake()

    def factory(_: ClickHouseConfig) -> ExecutorFake:
        return fake

    with TestClient(create_app(config, tmp_path / "runs", settings_path=settings,
                               snapshots_dir=tmp_path / "snapshots", executor_factory=factory),
                    base_url="http://localhost") as client:
        yield client, path, settings.with_name("golden-edits.jsonl"), fake


def state(client: TestClient) -> dict[str, Any]:
    response = client.get("/api/golden")
    assert response.status_code == 200, response.text
    return response.json()


def update(client: TestClient, revision: str, session: str = "fixture", **fields: str) -> Any:
    return client.put("/api/golden/q1", headers=_HEADERS, json={
        "revision": revision, "session": session, **fields,
    })


def test_save_preserves_jsonl_and_masks_audit(editor: tuple[TestClient, Path, Path, ExecutorFake]) -> None:
    client, path, audit, _ = editor
    original = state(client)
    assert [item["id"] for item in original["items"]] == ["q1", "q0002"]
    saved = update(client, original["revision"], gold_sql=f"SELECT '{_SECRET}'")
    assert saved.status_code == 200, saved.text
    content = path.read_bytes()
    assert content.startswith(b"\xef\xbb\xbf")
    assert content.endswith(b"\r\n" + _LINE)
    assert list(json.loads(content.split(b"\r\n")[0])) == ["level", "unknown", "id", "query", "host", "question"]
    assert json.loads(content.split(b"\r\n")[0])["unknown"] == {"keep": True}
    entry = json.loads(audit.read_text(encoding="utf-8"))
    assert entry["changed_fields"] == ["query"]
    assert entry["old_sql"] == "SELECT 1"
    assert entry["new_sql"] == "SELECT '***'"
    assert entry["old_dataset_hash"] == original["dataset_hash"]
    assert entry["new_dataset_hash"] == saved.json()["dataset_hash"]
    assert list(path.parent.glob("golden.jsonl.bak-*"))[0].read_bytes() == _INITIAL
    assert state(client)["refresh_needed"]
    assert update(client, saved.json()["revision"], question="Changed twice").status_code == 200
    assert len(list(path.parent.glob("golden.jsonl.bak-*"))) == 1


def test_rejects_external_edit_even_if_mtime_matches(
    editor: tuple[TestClient, Path, Path, ExecutorFake],
) -> None:
    import os

    client, path, audit, _ = editor
    revision = state(client)["revision"]
    stat = path.stat()
    edited = _INITIAL.replace(b"First", b"Third")
    path.write_bytes(edited)
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    response = update(client, revision, question="Overwrite")
    assert response.status_code == 409
    assert "파일이 다른 곳에서 바뀌었습니다" in response.json()["detail"]
    assert path.read_bytes() == edited
    assert not audit.exists()


def test_failed_atomic_replace_keeps_original_and_no_audit(
    editor: tuple[TestClient, Path, Path, ExecutorFake], monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, path, audit, _ = editor
    replace = Path.replace

    def fail(source: Path, target: Path) -> Path:
        if target == path:
            raise OSError("fixture failure")
        return replace(source, target)

    monkeypatch.setattr(Path, "replace", fail)
    assert update(client, state(client)["revision"], question="Failed").status_code == 500
    assert path.read_bytes() == _INITIAL
    assert not audit.exists() or audit.read_bytes() == b""


def test_rotates_backups_and_refuses_touch_only_conflict(
    editor: tuple[TestClient, Path, Path, ExecutorFake],
) -> None:
    import os

    client, path, _, _ = editor
    for index in range(11):
        revision = state(client)["revision"]
        assert update(client, revision, str(index), question=f"Edit {index}").status_code == 200
    backups = sorted(path.parent.glob("golden.jsonl.bak-*"))
    assert len(backups) == 10
    assert b"Edit 0" in backups[0].read_bytes()
    revision = state(client)["revision"]
    stat = path.stat()
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))
    assert update(client, revision, question="Must conflict").status_code == 409


def test_validation_readonly_and_mutation_guard(editor: tuple[TestClient, Path, Path, ExecutorFake]) -> None:
    client, path, _, fake = editor
    revision = state(client)["revision"]
    for sql in ("DELETE FROM things", "SELECT 1; SELECT 2", "SELECT (", "SELECT"):
        assert update(client, revision, gold_sql=sql).status_code == 422
    assert client.put("/api/golden/q1", json={"revision": revision, "question": "Edit"}).status_code == 403
    assert client.post("/api/golden/run-sql", headers={**_HEADERS, "Host": "external.test"},
                       json={"gold_sql": "SELECT 1", "db_host": "fixture.test"}).status_code == 403
    assert fake.calls == []
    path.write_bytes(_INITIAL.replace(b'"query": "SELECT 2", ', b""))
    payload = state(client)
    assert payload["readonly"]
    assert all(text in payload["errors"][0] for text in ("line 2", "gold_sql", "query"))
    assert update(client, payload["revision"], question="Edit").status_code == 422


def test_add_duplicate_and_delete_keep_automatic_ids(
    editor: tuple[TestClient, Path, Path, ExecutorFake],
) -> None:
    client, path, audit, _ = editor
    body = dict(revision=state(client)["revision"], id="q0002", question="New",
                gold_sql="SELECT 2", db_host="fixture.test", difficulty="medium")
    assert client.post("/api/golden", headers=_HEADERS, json=body).status_code == 409
    added = client.post("/api/golden", headers=_HEADERS, json={**body, "id": "inserted"})
    assert added.status_code == 201, added.text
    assert not path.read_bytes().endswith(b"\n")
    deleted = client.delete("/api/golden/q1", params={"revision": added.json()["revision"]}, headers=_HEADERS)
    assert deleted.status_code == 200, deleted.text
    assert [item.id for item in load_dataset(path, {"gold_sql": "query", "db_host": "host", "difficulty": "level"})[0]] == [
        "q0002", "inserted",
    ]
    assert [json.loads(line)["operation"] for line in audit.read_text(encoding="utf-8").splitlines()] == ["add", "delete"]
    assert json.loads(audit.read_text(encoding="utf-8").splitlines()[-1])["old_sql"] == "SELECT 1"


def test_run_sql_and_format(editor: tuple[TestClient, Path, Path, ExecutorFake]) -> None:
    client, _, _, fake = editor
    response = client.post("/api/golden/run-sql", headers=_HEADERS,
                           json={"gold_sql": "SELECT now() ORDER BY 1", "db_host": "fixture.test"})
    assert response.status_code == 200, response.text
    result = response.json()
    assert fake.calls == [("fixture.test", "SELECT now() ORDER BY 1")] * 2
    assert result["preview"]["rows"] == [["1"]]
    assert result["row_count"] == 1 and result["ms"] == 2 and result["has_order_by"]
    assert result["warnings"] == ["nondeterministic", "volatile_sql"]
    formatted = client.post("/api/golden/format", headers=_HEADERS, json={"gold_sql": "select 1 order by 1"})
    assert formatted.json()["gold_sql"] == "SELECT\n  1\nORDER BY\n  1"
    comment = client.post("/api/golden/format", headers=_HEADERS, json={"gold_sql": "select 1; -- sample"})
    assert comment.status_code == 200 and "sample" in comment.json()["gold_sql"]
    assert client.get("/static/golden-view.js").status_code == 200


def test_refresh_reexecutes_only_edited_items(editor: tuple[TestClient, Path, Path, ExecutorFake]) -> None:
    client, dataset, _, fake = editor
    cfg = load_config(dataset.with_name("config.yaml"))
    root = dataset.with_name("snapshots")
    old = create_snapshot(cfg, fake, root=root)
    saved = update(client, state(client)["revision"], question="Reworded")
    assert saved.status_code == 200, saved.text
    assert state(client)["items"][0]["badges"] == ["changed"]
    assert client.get("/api/golden/q1").json()["result"]["snapshot_id"] == old["snapshot_id"]
    job = client.post("/api/golden/refresh", headers=_HEADERS, json={"revision": saved.json()["revision"]})
    assert job.status_code == 202, job.text
    with client.stream("GET", f"/api/gold/events/{job.json()['job_id']}") as events:
        assert any('"job_status": "done"' in line for line in events.iter_lines())
    current = load_current(root)
    assert current is not None
    assert current.manifest["dataset_hash"] == saved.json()["dataset_hash"]
    assert current.manifest["item_count"] == 2
    assert old["snapshot_id"] != current.manifest["snapshot_id"]
    assert fake.calls == [("fixture.test", "SELECT 1")] * 2 + [("fixture.test", "SELECT 2")] * 2 + [
        ("fixture.test", "SELECT 1"),
    ] * 2
    assert not state(client)["refresh_needed"]


def test_history_compare_and_ledger_flag_old_dataset(
    editor: tuple[TestClient, Path, Path, ExecutorFake],
) -> None:
    from nl2sql_bench.report.ledger import append_ledger
    from tests.test_report import write_run

    client, dataset, _, _ = editor
    run_root = dataset.with_name("runs")
    original = state(client)
    row = {
        "id": "q1", "question": "First", "difficulty": "easy", "db_host": "fixture.test",
        "gold_sql": "SELECT 1", "pred_sql": "SELECT 2", "status": "ok", "ex": False, "mismatch_reason": "values",
        "valid_sql": True, "em_norm": False,
    }
    meta = {
        "run_id": "model-a", "system": "Sample A", "finished_at": "2026-11-01T09:00:00+00:00",
        "dataset_hash": original["dataset_hash"],
    }
    write_run(run_root / "model-a", [row], meta)
    append_ledger(run_root / "ledger.jsonl", meta)
    assert "all_wrong" in state(client)["items"][0]["badges"]
    assert client.get("/api/golden/q1/history").json()[0]["different_gold"] is False

    saved = update(client, original["revision"], question="New wording").json()
    write_run(run_root / "model-b", [{**row, "question": "New wording", "ex": True, "mismatch_reason": None}], {
        "run_id": "model-b", "system": "Sample B",
    }, {"dataset_hash": saved["dataset_hash"]})
    assert "all_wrong" not in state(client)["items"][0]["badges"]

    history = client.get("/api/golden/q1/history").json()
    assert [(row["outcome"], row["different_gold"]) for row in history] == [("wrong", True), ("correct", False)]
    assert history[0]["pred_sql"] == "SELECT 2"
    comparison = client.get("/api/compare", params={"runs": "model-a,model-b"}).json()
    assert comparison["dataset_mismatch"]
    assert [row["different_gold"] for row in comparison["leaderboard"]] == [True, False]
    assert client.get("/api/ledger").json()[0]["different_gold"]


def test_delete_only_refresh_removes_snapshot_entry(
    editor: tuple[TestClient, Path, Path, ExecutorFake],
) -> None:
    client, dataset, _, fake = editor
    config = load_config(dataset.with_name("config.yaml"))
    root = dataset.with_name("snapshots")
    create_snapshot(config, fake, root=root)
    fake.calls.clear()
    deleted = client.delete("/api/golden/q1", params={"revision": state(client)["revision"]}, headers=_HEADERS)
    assert deleted.status_code == 200
    job = client.post("/api/golden/refresh", headers=_HEADERS, json={"revision": deleted.json()["revision"]})
    assert job.status_code == 202
    with client.stream("GET", f"/api/gold/events/{job.json()['job_id']}") as events:
        assert any('"job_status": "done"' in line for line in events.iter_lines())
    snapshot = load_current(root)
    assert snapshot is not None
    assert [entry["id"] for entry in snapshot.manifest["items"]] == ["q0002"]
    assert not fake.calls
    assert not state(client)["refresh_needed"]


def test_edit_preserves_unmodified_tokens_inside_the_row(
    editor: tuple[TestClient, Path, Path, ExecutorFake],
) -> None:
    client, path, _, _ = editor
    original = _INITIAL.replace(b'{"keep":true}', b'{ "keep":0.123456789123456789, "nested":[{}] }')
    path.write_bytes(original)
    assert update(client, state(client)["revision"], question="New wording").status_code == 200
    assert path.read_bytes() == original.replace(b'"First"', b'"New wording"')


def test_next_edit_recovers_partial_audit_line(
    editor: tuple[TestClient, Path, Path, ExecutorFake],
) -> None:
    client, _, audit, _ = editor
    first = update(client, state(client)["revision"], question="First edit").json()
    with audit.open("ab") as output:
        output.write(b'{"unfinished":')
    assert state(client)["revision"] == first["revision"]
    assert update(client, first["revision"], question="Second edit").status_code == 200
    rows = [json.loads(line) for line in audit.read_bytes().splitlines()]
    assert len(rows) == 2 and all(row["operation"] == "edit" for row in rows)
    assert state(client)["refresh_needed"]


def test_short_settings_secret_does_not_corrupt_golden_protocol(
    editor: tuple[TestClient, Path, Path, ExecutorFake],
) -> None:
    client, _, audit, _ = editor
    settings = audit.with_name("settings.json")
    settings.write_text(settings.read_text(encoding="utf-8").replace(_SECRET, "a"), encoding="utf-8")
    payload = state(client)
    assert len(payload["dataset_hash"]) == 64
    assert payload["items"][0]["badges"] == ["snapshot_missing"]
    assert client.get("/api/golden/q1").json()["revision"] == payload["revision"]
    response = update(client, payload["revision"], question="A changed question")
    assert response.status_code == 200, response.text
    assert state(client)["items"][0]["question"] == "A changed question"
    assert state(client)["refresh_needed"]
    job = client.post("/api/golden/refresh", headers=_HEADERS, json={"revision": response.json()["revision"]})
    with client.stream("GET", f"/api/gold/events/{job.json()['job_id']}") as events:
        assert any('"job_status": "done"' in line for line in events.iter_lines())


def test_refresh_includes_items_with_changed_database(
    editor: tuple[TestClient, Path, Path, ExecutorFake],
) -> None:
    client, dataset, audit, fake = editor
    config = load_config(dataset.with_name("config.yaml"))
    root = dataset.with_name("snapshots")
    old = create_snapshot(config, fake, root=root)
    fake.calls.clear()
    settings = audit.with_name("settings.json")
    data = json.loads(settings.read_text(encoding="utf-8"))
    settings.write_text(json.dumps({**data, "clickhouse": {"default": {"database": "other_db"}}}), encoding="utf-8")
    config.clickhouse.default.database = "other_db"
    with pytest.raises(SnapshotError, match="데이터베이스가 바뀌었습니다"):
        refresh_snapshot(config, fake, ["q1"], root=root)
    assert not fake.calls
    active = load_current(root)
    assert active is not None and active.manifest["snapshot_id"] == old["snapshot_id"]
    payload = state(client)
    assert all("changed" in item["badges"] for item in payload["items"])
    job = client.post("/api/golden/refresh", headers=_HEADERS, json={"revision": payload["revision"]})
    with client.stream("GET", f"/api/gold/events/{job.json()['job_id']}") as events:
        assert any('"job_status": "done"' in line for line in events.iter_lines())
    assert fake.calls == [("fixture.test", "SELECT 1")] * 2 + [("fixture.test", "SELECT 2")] * 2
    assert not state(client)["refresh_needed"]


def test_encoded_history_suffix_is_part_of_the_item_id(
    editor: tuple[TestClient, Path, Path, ExecutorFake],
) -> None:
    client, _, _, _ = editor
    body = dict(revision=state(client)["revision"], id="q1/history", question="New",
                gold_sql="SELECT 2", db_host="fixture.test", difficulty="medium")
    assert client.post("/api/golden", headers=_HEADERS, json=body).status_code == 201
    assert client.get("/api/golden/q1%2Fhistory").json()["id"] == "q1/history"
    assert client.get("/api/golden/q1/history").json() == []
    assert client.get("/api/golden/q1%2Fhistory/history").json() == []


def test_masked_audit_ids_remain_eligible_for_partial_refresh(
    editor: tuple[TestClient, Path, Path, ExecutorFake],
) -> None:
    client, _, audit, _ = editor
    added = client.post("/api/golden", headers=_HEADERS, json={
        "id": _SECRET, "revision": state(client)["revision"], "question": "New",
        "gold_sql": "SELECT 2", "db_host": "fixture.test", "difficulty": "medium",
    })
    assert added.status_code == 201
    assert _SECRET not in audit.read_text(encoding="utf-8")
    assert json.loads(audit.read_bytes())["id"] == "***"
    assert "changed" in state(client)["items"][-1]["badges"]
