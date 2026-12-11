import hashlib
import json
import re
from collections import Counter
from collections.abc import Iterator, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile

from nl2sql_bench.config import ConfigError
from nl2sql_bench.settings import Record, SettingsStore, _next_id, _write_lock, _write_settings
from nl2sql_bench.types import GoldenItem


KINDS = ("llm_only", "llm_mcp", "any")
_ID = re.compile(r"[a-z0-9_-]{1,100}")
_USER_REF = re.compile(r"user:([a-z0-9_-]{1,100})(?:@([1-9][0-9]{0,8}))?")
_VARIABLE = re.compile(r"\{([a-zA-Z_][a-zA-Z_0-9]*)\}")
_FORBIDDEN = re.compile(
    r"(?:gold(?:en)?|answer|expected|solution|reference_sql|correct_sql|ground_truth)(?:_.*)?"
    r"|difficulty|level|question_id|db_ip|id|extra"
)
_LEAK_LENGTH = 40


@dataclass(frozen=True)
class PromptIssue:
    code: str
    severity: str
    message: str


@dataclass(frozen=True)
class PromptTemplate:
    ref: str
    name: str
    kind: str
    text: str
    version: int | None = None
    leakage_suspected: bool = False

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.text.encode("utf-8")).hexdigest()

    def metadata(self) -> Record:
        return {"ref": self.ref, "resolved_version": self.version, "sha256": self.sha256, "name": self.name}


def validate_reference_date(value: object) -> str:
    if value == "":
        return ""
    if isinstance(value, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        try:
            return date.fromisoformat(value).isoformat()
        except ValueError:
            pass
    raise ConfigError("데이터 기준일은 YYYY-MM-DD 형식의 유효한 날짜여야 합니다.")


def reference_date(store: SettingsStore) -> str:
    try:
        return validate_reference_date(store.read()["defaults"]["reference_date"])
    except FileNotFoundError:
        return ""


def render_prompt(text: str, db_host: str, reference_date: str, **values: str) -> str:
    values["db_host"] = db_host
    if reference_date:
        values["reference_date"] = reference_date
    return _VARIABLE.sub(lambda token: values.get(token[1], token[0]), text)


def validate_kind(kind: object) -> str:
    if not isinstance(kind, str) or kind not in KINDS:
        raise ConfigError("프롬프트 유형은 llm_only, llm_mcp, any 중 하나여야 합니다.")
    return kind


def _normalize(text: str) -> str:
    return " ".join(text.casefold().split())


def lint_prompt(text: str, kind: str, items: Sequence[GoldenItem], reference_date: str) -> list[PromptIssue]:
    issues: list[PromptIssue] = []
    fields = set(_VARIABLE.findall(text))
    allowed = {"db_host", "reference_date"}
    if kind in {"llm_only", "any"}:
        allowed.update(("question", "schema"))
    for field in sorted(fields - allowed):
        if _FORBIDDEN.fullmatch(field.lower()):
            issues.append(PromptIssue("forbidden_variable", "error", f"사용할 수 없는 변수입니다. {{{field}}}"))
        else:
            issues.append(PromptIssue("unknown_variable", "warning", f"알 수 없는 변수입니다. {{{field}}}"))
    if "reference_date" in fields and not reference_date:
        issues.append(PromptIssue("reference_date", "warning", "설정에 데이터 기준일이 없어 {reference_date}를 그대로 둡니다."))
    if not text.strip():
        issues.append(PromptIssue("empty", "warning", "프롬프트가 비어 있습니다."))
    if len(text) > 20_000:
        issues.append(PromptIssue("length", "warning", "프롬프트가 20,000자를 초과합니다."))

    normalized = _normalize(text)
    snippets = {normalized[i:i + _LEAK_LENGTH] for i in range(len(normalized) - _LEAK_LENGTH + 1)}

    def partial(value: str) -> bool:
        return bool(snippets) and any(value[i:i + _LEAK_LENGTH] in snippets for i in range(len(value) - _LEAK_LENGTH + 1))

    leaked = []
    for item in items:
        sql = _normalize(item.gold_sql)
        if ((item.question and item.question in text) or (sql and sql in normalized)
                or partial(sql) or partial(_normalize(item.question))):
            leaked.append(item.id)
    if leaked:
        ids = ", ".join(leaked[:5]) + (", …" if len(leaked) > 5 else "")
        issues.append(PromptIssue(
            "golden_leakage", "warning",
            f"골든셋 문항 {len(leaked)}개가 프롬프트에 포함되어 있습니다 (id {ids}). 평가 점수가 부풀려집니다.",
        ))
    if kind in {"llm_mcp", "any"} and not re.search(r"\bsubmit_sql\b", text, re.IGNORECASE):
        issues.append(PromptIssue(
            "submit_sql", "warning",
            "submit_sql 호출 지시가 없습니다. sql 코드 블록으로도 제출할 수 있으며, 둘 다 없으면 재요청 후 미제출로 처리될 수 있습니다.",
        ))
    if kind in {"llm_only", "any"} and not re.search(
        r"```\s*sql|\bsql\s+(?:code\s+)?(?:block|fence)\b|\bsql\s+only\b"
        r"|\b(?:only|raw|plain|bare)\s+(?:the\s+)?sql\b|sql만|sql[^\n]{0,15}코드\s*블록",
        text, re.IGNORECASE,
    ):
        issues.append(PromptIssue("sql_output", "warning", "SQL 코드 블록 또는 SQL 원문으로 반환하도록 지시하세요."))
    if re.search(r"실행해|실행하세요|\b(?:run|execute)\s+(?:the\s+)?(?:sql|query)\b", text, re.IGNORECASE):
        issues.append(PromptIssue("execute", "info", "쿼리 실행 지시가 있습니다. 풀이 시스템에는 실행 도구가 없습니다."))
    return issues


def has_leakage(issues: Sequence[PromptIssue]) -> bool:
    return any(issue.code == "golden_leakage" for issue in issues)


def prompt_paths() -> dict[str, Path]:
    root = Path("prompts").resolve()
    return {
        f"prompts/{path.name}": path for path in sorted(root.glob("*.md"))
        if path.is_file() and path.resolve().parent == root
    }


def read_prompt(path: Path) -> str:
    try:
        return path.read_bytes().decode("utf-8")
    except (OSError, UnicodeError):
        raise ConfigError("프롬프트를 UTF-8 파일로 읽을 수 없습니다.") from None


def write_prompt(path: Path, text: str) -> None:
    with NamedTemporaryFile(dir=path.parent, delete=False) as output:
        staged = Path(output.name)
        try:
            with output:
                output.write(text.encode("utf-8"))
            staged.replace(path)
        finally:
            staged.unlink(missing_ok=True)


def prompt_identity(ref: str) -> str:
    match = _USER_REF.fullmatch(ref)
    return f"user:{match[1]}" if match else ref


def _run_references(roots: Sequence[Path], *, strict: bool = False) -> Iterator[str]:
    seen: set[Path] = set()
    for root in roots:
        for path in root.glob("*/run_meta.json"):
            if path in seen or path.is_symlink() or path.parent.is_symlink():
                continue
            seen.add(path)
            try:
                data = json.loads(path.read_bytes())
            except FileNotFoundError:
                continue
            except (ValueError, OSError):
                if strict:
                    raise ConfigError("실행 기록을 읽을 수 없어 프롬프트 참조를 확인할 수 없습니다.") from None
                continue
            if not isinstance(data, dict):
                if strict:
                    raise ConfigError("실행 기록이 잘못되어 프롬프트 참조를 확인할 수 없습니다.")
                continue
            fields = [(data.get("prompt"), "ref"), (data.get("spec"), "prompt"), (data.get("system_config"), "prompt")]
            for record, key in fields:
                if isinstance(record, dict) and isinstance(ref := record.get(key), str):
                    yield prompt_identity(ref)
                    break


class PromptStore:
    def __init__(self, directory: Path) -> None:
        self.directory = directory

    def _path(self, prompt_id: str) -> Path:
        if not _ID.fullmatch(prompt_id):
            raise ConfigError("유효하지 않은 프롬프트 ID입니다.")
        path = self.directory / f"{prompt_id}.json"
        if path.is_symlink():
            raise ConfigError("유효하지 않은 프롬프트 파일 경로입니다.")
        return path

    def _read(self, prompt_id: str) -> Record:
        try:
            record = json.loads(self._path(prompt_id).read_bytes())
        except (OSError, ValueError):
            raise ConfigError("사용자 프롬프트를 읽을 수 없습니다.") from None
        if not isinstance(record, dict) or not isinstance(record.get("versions"), list) or not record["versions"]:
            raise ConfigError("사용자 프롬프트 파일의 형식이 올바르지 않습니다.")
        return record

    def lock(self) -> AbstractContextManager[None]:
        return _write_lock(self.directory / "library")

    def _run_roots(self, roots: Sequence[Path]) -> list[Path]:
        path = self.directory / ".run-roots.json"
        try:
            stored = json.loads(path.read_bytes())["roots"]
        except FileNotFoundError:
            stored = []
        except (KeyError, TypeError, ValueError):
            raise ConfigError("프롬프트 실행 경로 목록을 읽을 수 없습니다.") from None
        if not isinstance(stored, list) or any(not isinstance(root, str) for root in stored):
            raise ConfigError("프롬프트 실행 경로 목록이 잘못되었습니다.")
        return sorted({*(root.resolve() for root in roots), *map(Path, stored)})

    def remember_run_root(self, root: Path) -> None:
        """Register the run location while holding the library lock."""
        root = root.resolve()
        known = self._run_roots(())
        if root not in known:
            _write_settings(self.directory / ".run-roots.json", {"roots": list(map(str, sorted([*known, root])))})

    def list(self, roots: Sequence[Path] = (), *, include_archived: bool = False) -> list[Record]:
        counts = Counter(_run_references(self._run_roots(roots)))
        builtins = [
            {"id": ref, "path": ref, "name": path.stem, "kind": path.stem if path.stem in KINDS else "any",
             "builtin": True, "run_count": counts[ref]}
            for ref, path in prompt_paths().items()
        ]
        custom = []
        for path in sorted(self.directory.glob("*.json")):
            if not _ID.fullmatch(path.stem):
                continue
            try:
                entry = self._read(path.stem)
            except ConfigError:
                if not path.exists():
                    continue
                raise
            if include_archived or not entry.get("archived"):
                ref = f"user:{entry['id']}"
                custom.append(self._public_entry(entry, counts[ref]))
        return [*builtins, *custom]

    @staticmethod
    def _public_entry(entry: Record, run_count: int = 0) -> Record:
        return {
            **entry, "path": f"user:{entry['id']}", "builtin": False, "run_count": run_count,
            "latest_version": entry["versions"][-1]["version"],
            "leakage_suspected": entry["versions"][-1].get("leakage_suspected", False),
            "versions": [{key: value for key, value in version.items() if key != "text"} for version in entry["versions"]],
        }

    def resolve(self, ref: str, *, kind: str | None = None, allow_file: bool = False) -> PromptTemplate:
        if not isinstance(ref, str) or not ref:
            raise ConfigError("유효하지 않은 프롬프트 참조입니다.")
        if ref.startswith("user:"):
            match = _USER_REF.fullmatch(ref)
            if not match:
                raise ConfigError("유효하지 않은 사용자 프롬프트 참조입니다.")
            entry = self._read(match[1])
            versions = entry["versions"]
            number = int(match[2]) if match[2] else versions[-1]["version"]
            version = next((item for item in versions if item["version"] == number), None)
            if version is None:
                raise ConfigError("지정한 프롬프트 버전이 없습니다.")
            # Version-specific names and kinds keep old references meaningful after edits.
            template = PromptTemplate(f"user:{match[1]}@{number}", version.get("name", entry["name"]),
                                      version.get("kind", entry["kind"]), version["text"], number,
                                      bool(version.get("leakage_suspected")))
            if template.sha256 != version["sha256"]:
                raise ConfigError("저장된 프롬프트 해시가 일치하지 않습니다.")
        else:
            path = Path(ref) if allow_file else prompt_paths().get(ref)
            if path is None:
                raise ConfigError("사용할 수 있는 프롬프트를 선택하세요.")
            template = PromptTemplate(ref, path.stem, path.stem if path.stem in KINDS else "any", read_prompt(path))
        if kind and template.kind not in {kind, "any"}:
            raise ConfigError("프롬프트 유형이 실행 유형과 일치하지 않습니다.")
        return template

    def save(
        self, body: Record, prompt_id: str | None = None, *, items: Sequence[GoldenItem] = (),
        reference_date: str = "", redact: re.Pattern[str] | None = None,
    ) -> Record:
        if body.keys() - {"name", "kind", "description", "text", "note"}:
            raise ConfigError("유효하지 않은 프롬프트 필드입니다.")
        kind = validate_kind(body.get("kind"))
        name, text, description, note = (body.get(key, "") for key in ("name", "text", "description", "note"))
        if not all(isinstance(value, str) for value in (name, text, description, note)) or not name.strip():
            raise ConfigError("프롬프트 이름과 텍스트 필드를 확인하세요.")
        try:
            text.encode("utf-8")
        except UnicodeError:
            raise ConfigError("프롬프트 텍스트는 UTF-8이어야 합니다.") from None
        if redact and any(redact.search(value) for value in (name, text, description, note)):
            raise ConfigError("프롬프트에 저장된 인증 정보가 포함되어 있습니다.")
        issues = lint_prompt(text, kind, items, reference_date)
        errors = [issue.message for issue in issues if issue.severity == "error"]
        if errors:
            raise ConfigError(" ".join(errors))
        with self.lock():
            if prompt_id is None:
                prompt_id = _next_id([{"id": path.stem} for path in self.directory.glob("*.json")], name[:64])
                entry: Record = {"id": prompt_id, "versions": [], "archived": False}
            else:
                entry = self._read(prompt_id)
                if entry.get("archived"):
                    raise ConfigError("보관한 프롬프트는 수정할 수 없습니다.")
            entry.update(name=name.strip(), kind=kind, description=description)
            entry["versions"].append({
                "version": len(entry["versions"]) + 1, "text": text, "sha256": hashlib.sha256(text.encode()).hexdigest(),
                "created_at": datetime.now(UTC).isoformat(), "note": note, "name": entry["name"], "kind": kind,
                "leakage_suspected": has_leakage(issues),
            })
            _write_settings(self._path(prompt_id), entry)
        return self._public_entry(entry)

    def archive(self, prompt_id: str) -> None:
        with self.lock():
            entry = self._read(prompt_id)
            entry["archived"] = True
            _write_settings(self._path(prompt_id), entry)

    def purge(self, prompt_id: str, roots: Sequence[Path], *, confirmed: bool) -> None:
        with self.lock():
            if not confirmed or not self._read(prompt_id).get("archived"):
                raise ConfigError("보관한 프롬프트만 다시 확인한 뒤 영구 삭제할 수 있습니다.")
            if f"user:{prompt_id}" in _run_references(self._run_roots(roots), strict=True):
                raise ConfigError("이 프롬프트를 사용한 실행이 있습니다.")
            self._path(prompt_id).unlink()
