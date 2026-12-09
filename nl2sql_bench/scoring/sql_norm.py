from itertools import pairwise

from sqlglot import exp, parse_one
from sqlglot.errors import SqlglotError

from nl2sql_bench.executor.guard import SQLGuardError, prepare_select


def _lexical_order_by(tokens: list[str]) -> bool:
    while True:
        depth = 0
        outer: list[tuple[int, str]] = []
        for index, token in enumerate(tokens):
            if token in (")", "]", "}"):
                depth -= 1
            if depth == 0:
                outer.append((index, token))
            if token in ("(", "[", "{"):
                depth += 1
        if [token for _, token in outer] != ["(", ")"]:
            break
        tokens = tokens[1:-1]

    ordered = False
    for (_, token), (index, following) in pairwise(outer):
        if token == "ORDER" and following == "BY":
            ordered = True
        if token in ("UNION", "INTERSECT", "EXCEPT"):
            # EXCEPT (column) can also be a wildcard modifier.
            if following == "(":
                following = next((word for word in tokens[index + 1 :] if word != "("), "")
            if following in ("ALL", "DISTINCT", "SELECT", "WITH"):
                return False  # Branch ordering does not order a ClickHouse set result.
    return ordered


def has_top_level_order_by(sql: str) -> bool:
    """Return whether the outermost SELECT determines the result order."""
    try:
        cleaned, tokens = prepare_select(sql)
    except SQLGuardError:
        return False

    try:
        query = parse_one(cleaned, read="clickhouse")
    except SqlglotError:
        return _lexical_order_by(tokens)

    while isinstance(query, (exp.Subquery, exp.Paren)):
        query = query.this
    if isinstance(query, exp.Query):
        return query.args.get("order") is not None
    return _lexical_order_by(tokens)
