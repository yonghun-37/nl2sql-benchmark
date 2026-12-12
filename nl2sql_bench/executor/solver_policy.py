import re

from sqlglot import exp
from sqlglot.dialects.clickhouse import ClickHouse
from sqlglot.errors import ParseError, SqlglotError

from nl2sql_bench.executor.guard import SQLGuardError, prepare_select

_START = ("SELECT", "WITH", "EXPLAIN", "DESCRIBE", "DESC", "SHOW")
_IDENTIFIER = re.compile(r"""(?:[A-Z_][A-Z_0-9$]*|`.*`|".*")\Z""", re.DOTALL)
_FORBIDDEN_NODES = {
    "alter", "alterrename", "attach", "command", "detach", "drop", "grant", "into", "kill",
    "optimize", "rename", "renametable", "revoke", "set", "settingsproperty", "system", "truncatetable", "use",
}


class _SolverDialect(ClickHouse):
    class Parser(ClickHouse.Parser):
        def _warn_unsupported(self) -> None:
            # A partial parse is insufficient, and the parser warning contains raw SQL.
            raise ParseError("Unsupported SQL syntax")


def _parse_one(sql: str) -> exp.Expression:
    try:
        trees = _SolverDialect().parse(sql)
    except (SqlglotError, RecursionError):
        raise SQLGuardError("ClickHouse SQL을 해석할 수 없습니다.") from None
    if len(trees) != 1 or trees[0] is None:
        raise SQLGuardError("SQL 문장은 하나만 허용됩니다.")
    return trees[0]


def _check_tree(tree: exp.Expression) -> None:
    for node in tree.walk():
        if isinstance(node, (exp.DDL, exp.DML)) or node.key in _FORBIDDEN_NODES or node.args.get("settings"):
            raise SQLGuardError("변경 명령과 SETTINGS 절은 허용되지 않습니다.")
        if node.args.get("format"):
            raise SQLGuardError("결과 형식은 도구가 지정합니다. FORMAT 절을 제거하세요.")
        if isinstance(node, exp.Table):
            if isinstance(node.this, exp.Identifier):
                alias = node.args.get("alias")
                if not alias or alias.this is not None:
                    continue
                # Some function calls with string arguments parse as a nameless column alias.
            elif (isinstance(node.this, exp.Anonymous) and node.this.name.lower() == "numbers"
                  and not node.db and not node.catalog):
                continue
            raise SQLGuardError("테이블 함수는 numbers와 values만 허용됩니다.")
        if isinstance(node, exp.UDTF) and not isinstance(node, exp.Values):
            raise SQLGuardError("테이블 함수는 numbers와 values만 허용됩니다.")


def _check_select(sql: str) -> None:
    tree = _parse_one(sql)
    body = tree.unnest()
    # ClickHouse treats set operations over SELECT as read-only queries as well.
    if not isinstance(body, (exp.Select, exp.Union, exp.Intersect, exp.Except)):
        raise SQLGuardError("SELECT 또는 WITH … SELECT만 허용됩니다.")
    _check_tree(tree)


def _identifier(tokens: list[str]) -> bool:
    return all(_IDENTIFIER.fullmatch(token) if index % 2 == 0 else token == "."
               for index, token in enumerate(tokens)) and len(tokens) in (1, 3)


def _check_metadata(tokens: list[str]) -> None:
    # sqlglot does not parse ClickHouse SHOW forms. Validate their entire grammar,
    # and use the ClickHouse parser to verify the table name in the scoped forms.
    match tokens:
        case ["SHOW", "TABLES", *rest]:
            if rest[:1] in (["FROM"], ["IN"]) and len(rest) >= 2 and _identifier(rest[1:2]):
                rest = rest[2:]
            operator = 1 if rest[:1] == ["NOT"] else 0
            if len(rest) >= operator + 2 and rest[operator] in {"LIKE", "ILIKE"} and rest[operator + 1].startswith("'"):
                rest = rest[operator + 2:]
            if not rest or (len(rest) == 2 and rest[0] == "LIMIT" and re.fullmatch(r"[0-9]+", rest[1])):
                return
        case ["SHOW", "CREATE", "TABLE", *table] | ["DESCRIBE" | "DESC", *table]:
            if tokens[0] != "SHOW" and table[:1] == ["TABLE"]:
                table = table[1:]
            if _identifier(table):
                _check_select("SELECT * FROM " + "".join(table))
                return
    raise SQLGuardError("DESCRIBE, SHOW TABLES, SHOW CREATE TABLE 형식만 허용됩니다.")


def prepare_solver_sql(sql: str) -> str:
    """Return a single read-only ClickHouse statement accepted by the solver."""
    cleaned, tokens = prepare_select(sql, leading_keywords=_START)
    if "SETTINGS" in tokens or any(
        left == "INTO" and right == "OUTFILE" for left, right in zip(tokens, tokens[1:])
    ):
        raise SQLGuardError("SETTINGS 및 INTO OUTFILE 절은 허용되지 않습니다.")
    first = tokens[0]
    if first == "EXPLAIN":
        query, _ = prepare_select(cleaned[len(first):])
        _check_select(query)
    elif first in {"SHOW", "DESCRIBE", "DESC"}:
        _check_metadata(tokens)
    else:
        _check_select(cleaned)
    return cleaned
