from dataclasses import asdict, dataclass, replace

from nl2sql_bench.config import ConfigError, LLMConfig
from nl2sql_bench.model_registry import ModelRegistry, resolve_connection
from nl2sql_bench.scoring.preview import PREVIEW_ROW_LIMIT
from nl2sql_bench.settings import Record, SettingsEntryNotFound, SettingsStore, registry_entry


@dataclass(frozen=True)
class JudgeSettings:
    enabled: bool = False
    connection_id: str | None = None
    model_id: str | None = None
    preview_rows: int = 10
    max_items: int = 200

    def __post_init__(self) -> None:
        if type(self.enabled) is not bool:
            raise ConfigError("enabled must be a boolean")
        for field in ("connection_id", "model_id"):
            value = getattr(self, field)
            if value is not None and (not isinstance(value, str) or not value.strip()):
                raise ConfigError(f"{field} must be a non-empty string")
        if (self.connection_id is None) != (self.model_id is None) or (self.enabled and self.model_id is None):
            raise ConfigError("내부 게이트웨이의 판정 모델을 선택하세요.")
        if type(self.preview_rows) is not int or not 1 <= self.preview_rows <= PREVIEW_ROW_LIMIT:
            raise ConfigError(f"preview_rows must be an integer from 1 to {PREVIEW_ROW_LIMIT}")
        if type(self.max_items) is not int or self.max_items < 1:
            raise ConfigError("max_items must be a positive integer")


def judge_settings(value: object) -> JudgeSettings:
    if not isinstance(value, dict) or value.keys() - JudgeSettings.__dataclass_fields__.keys():
        raise ConfigError("Invalid judge settings")
    return JudgeSettings(**value)


def judge_entry(settings: Record, options: JudgeSettings) -> Record:
    try:
        entry = registry_entry(settings, "connections", options.connection_id or "")
    except SettingsEntryNotFound:
        entry = {}
    if entry.get("internal") is not True or not entry.get("enabled"):
        raise ConfigError("사용 중인 내부 게이트웨이의 판정 모델을 선택하세요.")
    if entry["model_ids"] and options.model_id not in entry["model_ids"]:
        raise ConfigError("판정 모델이 연결의 모델 ID 필터에 없습니다.")
    return entry


def judge_config(store: SettingsStore, options: JudgeSettings) -> LLMConfig:
    connection = resolve_connection(store, judge_entry(store.load(), options))
    assert options.model_id is not None
    return LLMConfig(
        provider="openai_compat", model=options.model_id, temperature=0, base_url=connection["base_url"],
        api_key=connection["api_key"], api_key_optional=True, headers=connection["headers"],
        use_env_proxy=connection["use_env_proxy"],
    )


def judge_status(settings: Record) -> Record:
    options = judge_settings(settings.get("judge", {}))
    try:
        judge_entry(settings, options)
    except ConfigError:
        available = False
    else:
        available = True
    return {**asdict(options), "available": available}


def read_judge_settings(store: SettingsStore) -> JudgeSettings:
    try:
        settings = store.read()
    except FileNotFoundError:
        return JudgeSettings()
    return judge_settings(settings.get("judge", {}))


def edit_judge_settings(store: SettingsStore, body: Record) -> Record:
    def edit(settings: Record) -> Record:
        options = judge_settings({**asdict(judge_settings(settings.get("judge", {}))), **body})
        if options.model_id is not None:
            judge_entry(settings, options)
        settings["judge"] = asdict(options)
        return judge_status(settings)

    return store.update(edit)


async def select_cli_model(store: SettingsStore, model: str) -> JudgeSettings:
    settings = store.load()
    options = judge_settings(settings.get("judge", {}))
    internal = [entry for entry in settings["connections"] if entry["enabled"] and entry["internal"]]
    connection_id, _, model_id = model.partition("/")
    if model_id and any(entry["id"] == connection_id for entry in settings["connections"]):
        selected = replace(options, connection_id=connection_id, model_id=model_id)
        judge_entry(settings, selected)
        return selected
    if model == options.model_id:
        judge_entry(settings, options)
        return options
    registry = ModelRegistry(store)
    matches = []
    for entry in internal:
        ids = entry["model_ids"]
        if not ids:
            catalog = await registry.models(entry)
            ids = [row["id"] for row in catalog["models"]]
        if model in ids:
            matches.append(entry["id"])
    if len(matches) != 1:
        raise ConfigError("판정 모델을 하나로 식별할 수 없습니다. --model CONN/MODEL을 사용하세요.")
    return replace(options, connection_id=matches[0], model_id=model)
