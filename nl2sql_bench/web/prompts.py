from collections.abc import Callable, Sequence
from dataclasses import asdict
from pathlib import Path

from fastapi import APIRouter, Response
from fastapi.responses import JSONResponse

from nl2sql_bench.config import Config, ConfigError, secret_pattern
from nl2sql_bench.prompts import (
    PromptStore, has_leakage, lint_prompt, reference_date, render_prompt, validate_kind,
)
from nl2sql_bench.run_spec import benchmark_items
from nl2sql_bench.settings import Record, SettingsStore
from nl2sql_bench.web.settings import Reply


def prompt_routes(
    store: SettingsStore, config: Config, dataset_config: Callable[[], Config], roots: Sequence[Path], reply: Reply,
) -> APIRouter:
    router = APIRouter(prefix="/api/prompts")
    library = PromptStore(store.path.parent / "prompts")
    config_values = asdict(config)

    @router.get("")
    def prompts(path: str | None = None, include_archived: bool = False) -> JSONResponse:
        if path is None:
            return reply(library.list(roots, include_archived=include_archived))
        try:
            template = library.resolve(path)
        except ConfigError as exc:
            return reply({"detail": str(exc)}, status_code=400)
        items = benchmark_items(dataset_config())
        date = reference_date(store)
        issues = lint_prompt(template.text, template.kind, items, date)
        return reply({
            **template.metadata(), "path": path, "text": template.text, "content": template.text,
            "kind": template.kind, "preview": render_prompt(template.text, items[0].db_host if items else "", date),
            "issues": [asdict(issue) for issue in issues], "leakage_suspected": template.leakage_suspected or has_leakage(issues),
        })

    @router.post("/lint")
    def lint(body: Record) -> JSONResponse:
        text = body.get("text")
        if not isinstance(text, str):
            raise ConfigError("프롬프트 텍스트를 입력하세요.")
        kind = validate_kind(body.get("kind"))
        items = benchmark_items(dataset_config())
        date = reference_date(store)
        host = items[0].db_host if items else ""
        return reply({
            "issues": [asdict(issue) for issue in lint_prompt(text, kind, items, date)],
            "preview": render_prompt(text, host, date), "db_host": host, "reference_date": date,
        })

    def save(body: Record, prompt_id: str | None = None) -> JSONResponse:
        try:
            result = library.save(
                body, prompt_id, items=benchmark_items(dataset_config()), reference_date=reference_date(store),
                redact=secret_pattern([config_values, *store.redaction_sources()]),
            )
        except ConfigError as exc:
            return reply({"detail": str(exc)}, status_code=400)
        return reply(result, status_code=201 if prompt_id is None else 200)

    @router.post("")
    def create(body: Record) -> JSONResponse:
        return save(body)

    @router.put("/{prompt_id}")
    def edit(prompt_id: str, body: Record) -> JSONResponse:
        return save(body, prompt_id)

    @router.delete("/{prompt_id}")
    def archive(prompt_id: str) -> Response:
        library.archive(prompt_id)
        return Response(status_code=204)

    @router.delete("/{prompt_id}/purge")
    def purge(prompt_id: str, confirm: bool = False) -> Response:
        try:
            library.purge(prompt_id, roots, confirmed=confirm)
        except ConfigError as exc:
            return reply({"detail": str(exc)}, status_code=400)
        return Response(status_code=204)

    return router
