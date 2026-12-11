import asyncio
from dataclasses import dataclass
from time import monotonic

from httpx import URL, AsyncClient, HTTPStatusError, InvalidURL, RequestError

from nl2sql_bench.config import ConfigError, mask_secrets, secret_pattern
from nl2sql_bench.settings import Record, SettingsStore, validate_url


@dataclass(frozen=True)
class _CacheEntry:
    checked_at: float
    connection: Record
    result: Record


def resolve_connection(store: SettingsStore, entry: Record) -> Record:
    connection = store.resolve(entry)
    validate_url(connection["base_url"], "base_url")
    return connection


class ModelRegistry:
    def __init__(self, store: SettingsStore) -> None:
        self.store = store
        self.cache: dict[str, _CacheEntry] = {}

    async def models(self, entry: Record, *, refresh: bool = False) -> Record:
        entry_id = entry["id"]
        try:
            connection = resolve_connection(self.store, entry)
        except ConfigError as exc:
            return {"models": [], "count": 0, "error": str(exc)}
        cached = self.cache.get(entry_id)
        if cached and not refresh and cached.connection == connection and monotonic() - cached.checked_at < 300:
            return cached.result

        headers = dict(connection["headers"])
        if connection["api_key"] and not any(key.lower() == "authorization" for key in headers):
            headers["Authorization"] = f"Bearer {connection['api_key']}"
        models: list[Record] = []
        error = None
        try:
            endpoint = URL(connection["base_url"])
            url = endpoint.copy_with(path=f"{endpoint.path.rstrip('/')}/models")
            async with AsyncClient(timeout=10, trust_env=connection["use_env_proxy"]) as client:
                async with asyncio.timeout(10):
                    response = await client.get(url, headers=headers)
                    response.raise_for_status()
                    data = response.json()
            if not isinstance(data, dict) or not isinstance(data.get("data"), list) or any(
                not isinstance(row, dict) or not isinstance(row.get("id"), str) or not row["id"]
                for row in data["data"]
            ):
                raise ValueError("Invalid model catalog")
            ids = dict.fromkeys(row["id"] for row in data["data"])
            allowed = set(connection["model_ids"])
            prefix = connection["prefix_id"]
            models = [
                {"id": model_id, "name": f"{prefix}/{model_id}" if prefix else model_id}
                for model_id in ids if not allowed or model_id in allowed
            ]
        except HTTPStatusError as exc:
            code = exc.response.status_code
            error = "API Key를 확인하세요." if code == 401 else f"모델 목록 요청이 실패했습니다 (HTTP {code})."
        except (InvalidURL, RequestError, TimeoutError):
            error = "URL에 접근할 수 없습니다."
        except ValueError:
            error = "모델 목록 응답이 올바르지 않습니다."

        result = mask_secrets({"models": models, "count": len(models), "error": error},
                              redact=secret_pattern(connection))
        self.cache[entry_id] = _CacheEntry(monotonic(), connection, result)
        return result
