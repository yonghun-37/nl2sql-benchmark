import re


_SQL_FENCE = re.compile(r"```sql(?=[\s`])\s*(.*?)```", re.IGNORECASE | re.DOTALL)


def extract_sql(text: str | None, *, fenced_only: bool = False) -> str | None:
    """Return SQL from the first SQL fence, optionally accepting unwrapped text."""
    if not text:
        return None
    match = _SQL_FENCE.search(text)
    if match:
        return match[1].strip() or None
    return None if fenced_only else text.strip() or None
