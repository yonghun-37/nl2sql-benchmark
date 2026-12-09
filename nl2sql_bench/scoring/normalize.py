from collections import Counter
from collections.abc import Hashable, Mapping
from datetime import date
from decimal import Decimal
from enum import Enum, auto
from ipaddress import IPv4Address, IPv6Address
from math import ceil, isfinite, isnan, log10
from uuid import UUID


class _SpecialValue(Enum):
    NULL = auto()
    NAN = auto()


def _normalize(value: object, digits: int | None) -> Hashable:
    if value is None:
        return _SpecialValue.NULL
    if isinstance(value, Decimal):
        if value.is_nan():
            return _SpecialValue.NAN
        if not value.is_finite():
            return value
        if value == value.to_integral_value():
            return int(value)
        return value if digits is None else Decimal(format(value, f".{digits}g"))
    if isinstance(value, float):
        if isnan(value):
            return _SpecialValue.NAN
        if not isfinite(value):
            return value
        if value.is_integer():
            return int(value)
        if digits is None:
            return Decimal(str(value))
        return Decimal(format(value, f".{digits}g"))
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, (UUID, IPv4Address, IPv6Address)):
        return str(value)
    if isinstance(value, bytes):
        return value.hex()
    if isinstance(value, (list, tuple)):
        return tuple(_normalize(item, digits) for item in value)
    if isinstance(value, Mapping):
        entries = Counter(
            (_normalize(key, digits), _normalize(item, digits)) for key, item in value.items()
        )
        return frozenset(entries.items())
    if isinstance(value, Hashable):
        return value
    raise TypeError(f"Unsupported result value type {type(value).__name__}")


def normalize_value(value: object, float_tol: float = 1e-6) -> Hashable:
    """Make a ClickHouse value hashable, rounding floats to significant digits."""
    if not isfinite(float_tol) or float_tol < 0:
        raise ValueError("float_tol must be finite and non-negative")
    # The leading digit contributes to the magnitude used for the relative tolerance.
    digits = min(17, max(1, 1 + ceil(-log10(float_tol)))) if float_tol else None
    return _normalize(value, digits)
