import re


_TOKEN = re.compile(
    r"(?P<line>(?:--|//|#[! ])[^\n]*)|(?P<block>/\*)|(?P<quote>['\x60\"‘“])"
    r"|(?P<heredoc>\$[a-zA-Z0-9_]*\$)|(?P<word>[a-zA-Z0-9_$]+)|(?P<space>\s+)|.",
    re.DOTALL,
)
_BLOCK_MARKER = re.compile(r"/\*|\*/")
_WORD = re.compile(r"[a-zA-Z0-9_$]+")
_QUOTED = {
    quote: re.compile(rf"{quote}(?:{quote}{quote}|\\.|[^{quote}\\])*{quote}", re.DOTALL)
    for quote in ("'", '"', "`")
} | {"‘": re.compile("‘[^’]*’"), "“": re.compile("“[^”]*”")}


class SQLGuardError(ValueError):
    """The query failed the single SELECT/WITH statement guard."""


def _block_comment_end(sql: str, start: int) -> int:
    depth = 1
    for match in _BLOCK_MARKER.finditer(sql, start):
        depth += 1 if match.group() == "/*" else -1
        if depth == 0:
            return match.end()
    raise SQLGuardError("Unterminated SQL comment")


def prepare_select(
    sql: str, *, leading_keywords: tuple[str, ...] = ("SELECT", "WITH"),
) -> tuple[str, list[str]]:
    """Clean a SELECT/WITH statement and return its significant tokens."""
    parts: list[str] = []
    tokens: list[str] = []
    offset = 0
    terminated = False

    while offset < len(sql):
        match = _TOKEN.match(sql, offset)
        assert match is not None
        end = match.end()
        kind = match.lastgroup
        token = match.group()

        if kind == "block":
            end = _block_comment_end(sql, end)
        if kind in ("block", "line", "space"):
            if not terminated:
                parts.append(token if kind == "space" else " ")
        elif token == ";":
            terminated = True
        else:
            if terminated:
                raise SQLGuardError("Only one SQL statement is allowed")
            if kind == "quote":
                quoted = _QUOTED[token].match(sql, offset)
                if quoted is None:
                    raise SQLGuardError("Unterminated quoted SQL value or identifier")
                end = quoted.end()
            elif kind == "heredoc":
                closing = sql.find(token, end)
                if closing != -1:
                    end = closing + len(token)
                else:
                    # Without a closing delimiter, this starts an ordinary identifier.
                    word = _WORD.match(sql, offset)
                    assert word is not None
                    end = word.end()
            text = sql[offset:end]
            parts.append(text)
            tokens.append(text.upper() if kind == "word" else text)

        offset = end

    leading = next((token for token in tokens if token != "("), None)
    if leading not in leading_keywords:
        raise SQLGuardError(f"SQL must start with {' or '.join(leading_keywords)}")
    return "".join(parts).strip(), tokens


def guard_sql(sql: str) -> str:
    """Return the SQL to execute after enforcing the query guard."""
    cleaned, _ = prepare_select(sql)
    return cleaned
