from collections.abc import Mapping
from datetime import date, datetime, timedelta
from decimal import Decimal
from ipaddress import IPv4Address, IPv6Address
from math import isfinite
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


_SCALAR_TYPES = {
    "decimal": Decimal, "date": date.fromisoformat, "uuid": UUID,
    "ipv4": IPv4Address, "ipv6": IPv6Address, "bytes": bytes.fromhex, "float": float,
}


def encode_value(value: object) -> Any:
    """Encode a ClickHouse result value as strict JSON while preserving its Python type."""
    if value is None or isinstance(value, (str, int, bool)):
        return value
    if isinstance(value, float):
        return value if isfinite(value) else {"$t": "float", "v": str(value)}
    if isinstance(value, datetime):
        encoded = {"$t": "datetime", "v": value.isoformat(), "fold": value.fold}
        if isinstance(value.tzinfo, ZoneInfo) and value.tzinfo.key is not None:
            encoded["zone"] = value.tzinfo.key
        return encoded
    if isinstance(value, date):
        return {"$t": "date", "v": value.isoformat()}
    if isinstance(value, timedelta):
        return {"$t": "timedelta", "v": [value.days, value.seconds, value.microseconds]}
    if isinstance(value, bytes):
        return {"$t": "bytes", "v": value.hex()}
    for cls, tag in ((Decimal, "decimal"), (UUID, "uuid"), (IPv4Address, "ipv4"), (IPv6Address, "ipv6")):
        if isinstance(value, cls):
            return {"$t": tag, "v": str(value)}
    if isinstance(value, Mapping):
        return {"$t": "dict", "v": [[encode_value(key), encode_value(item)] for key, item in value.items()]}
    if isinstance(value, tuple):
        return {"$t": "tuple", "v": [encode_value(item) for item in value]}
    if isinstance(value, list):
        return [encode_value(item) for item in value]
    raise ValueError(f"Unsupported ClickHouse value type: {type(value).__name__}")


def decode_value(value: Any) -> Any:
    """Restore the Python value consumed by the result comparator."""
    if isinstance(value, list):
        return [decode_value(item) for item in value]
    if not isinstance(value, dict):
        return value
    tag, payload = value["$t"], value["v"]
    if tag in _SCALAR_TYPES:
        return _SCALAR_TYPES[tag](payload)
    if tag == "datetime":
        restored = datetime.fromisoformat(payload)
        restored = restored.replace(fold=value["fold"])
        if "zone" in value:
            try:
                zoned = restored.replace(tzinfo=ZoneInfo(value["zone"]))
            except ZoneInfoNotFoundError:
                return restored
            if zoned.utcoffset() == restored.utcoffset():
                return zoned
        return restored
    if tag == "timedelta":
        return timedelta(days=payload[0], seconds=payload[1], microseconds=payload[2])
    if tag == "tuple":
        return tuple(decode_value(item) for item in payload)
    if tag == "dict":
        return {decode_value(key): decode_value(item) for key, item in payload}
    raise ValueError(f"Unknown snapshot value type: {tag}")
