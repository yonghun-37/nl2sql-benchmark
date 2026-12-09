from itertools import pairwise

from sqlglot import Dialect, TokenType, exp, parse_one
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.scope import traverse_scope

from nl2sql_bench.executor.guard import SQLGuardError, prepare_select


_DIALECT = Dialect.get_or_raise("clickhouse")
_PRESERVE_TEXT = {
    TokenType.VAR, TokenType.IDENTIFIER, TokenType.NUMBER, TokenType.PARAMETER,
    TokenType.STRING, TokenType.BIT_STRING, TokenType.HEX_STRING, TokenType.BYTE_STRING,
    TokenType.RAW_STRING, TokenType.HEREDOC_STRING, TokenType.NATIONAL_STRING,
    TokenType.UNICODE_STRING,
}


def _lexical_key(sql: str, *, strip_aliases: bool = False) -> tuple[object, ...]:
    tokens = _DIALECT.tokenize(sql)
    key: list[tuple[TokenType, str]] = []
    depth = 0
    in_projection = False
    index = 0
    while index < len(tokens):
        token = tokens[index]
        kind = token.token_type
        if depth == 0 and kind == TokenType.SELECT:
            in_projection = True
        elif depth == 0 and kind == TokenType.FROM:
            in_projection = False
        if kind in (TokenType.L_PAREN, TokenType.L_BRACKET, TokenType.L_BRACE):
            depth += 1
        elif kind in (TokenType.R_PAREN, TokenType.R_BRACKET, TokenType.R_BRACE):
            depth -= 1
        if strip_aliases and depth == 0 and in_projection and kind == TokenType.ALIAS:
            alias = tokens[index + 1 : index + 2]
            if alias and alias[0].token_type in (TokenType.VAR, TokenType.IDENTIFIER):
                index += 2
                continue
        text = token.text if kind in _PRESERVE_TEXT else " ".join(token.text.lower().split())
        key.append((kind, text))
        index += 1
    return tuple(key)


def _canonicalize_table_aliases(query: exp.Expression) -> None:
    for scope_index, scope in enumerate(traverse_scope(query)):
        sources = scope.selected_sources
        renamable: dict[str, exp.Table | exp.Subquery] = {}
        for name, (node, _) in sources.items():
            source = node.parent if isinstance(node.parent, exp.Subquery) else node
            if name and isinstance(source, (exp.Table, exp.Subquery)) and not source.alias_column_names:
                renamable[name] = source
        reserved = sources.keys() - renamable.keys()
        aliases: dict[str, str] = {}
        for index, (name, source) in enumerate(renamable.items()):
            alias = f"_t{scope_index}_{index}"
            while alias in reserved:
                alias += "_"
            aliases[name] = alias
            source.set("alias", exp.TableAlias(this=exp.to_identifier(alias)))
        for column in (*scope.columns, *scope.stars):
            if isinstance(column, exp.Column) and column.table in aliases and not column.db and not column.catalog:
                column.set("table", exp.to_identifier(aliases[column.table]))


def _strip_output_aliases(query: exp.Expression) -> None:
    while isinstance(query, (exp.Subquery, exp.Paren)):
        query = query.this
    if isinstance(query, exp.SetOperation):
        # The left branch names the result columns of the complete set operation.
        aliases = {value.alias: index for index, value in enumerate(query.selects, start=1) if isinstance(value, exp.Alias)}
        order = query.args.get("order")
        if order is not None:
            for column in list(order.find_all(exp.Column)):
                if not column.table and column.name in aliases and column.find_ancestor(exp.Query) is query:
                    column.replace(exp.Literal.number(aliases[column.name]))
        _strip_output_aliases(query.this)
        _strip_output_aliases(query.expression)
        return
    if not isinstance(query, exp.Select):
        return
    aliases = {value.alias: value for value in query.selects if isinstance(value, exp.Alias)}
    if not aliases:
        return
    for column in list(query.find_all(exp.Column)):
        binding = aliases.get(column.name)
        if (
            binding is not None and not column.table and column.find_ancestor(exp.Query) is query
            and column.find_ancestor(exp.Alias) is not binding
        ):
            column.replace(binding.this.copy())
    for value in query.selects:
        if isinstance(value, exp.Alias):
            value.replace(value.this)


def _ast_key(sql: str) -> tuple[object, ...]:
    query = parse_one(sql, read="clickhouse")
    _canonicalize_table_aliases(query)
    _strip_output_aliases(query)
    # Quote identifiers so the tokenizer cannot fold the case of names like Date.
    rendered = query.sql("clickhouse", pretty=False, comments=False, normalize_functions="lower", identify=True)
    return _lexical_key(rendered)


def _fallback_key(cleaned: str, tokens: list[str]) -> tuple[object, ...]:
    try:
        return _lexical_key(cleaned, strip_aliases=True)
    except SqlglotError:
        return tuple(tokens)


def em_norm(gold: str, pred: str) -> bool:
    """Compare compact SQL forms without changing literal or identifier case."""
    try:
        gold_clean, gold_tokens = prepare_select(gold)
        pred_clean, pred_tokens = prepare_select(pred)
    except SQLGuardError:
        return False
    try:
        return _ast_key(gold_clean) == _ast_key(pred_clean)
    except SqlglotError:
        return _fallback_key(gold_clean, gold_tokens) == _fallback_key(pred_clean, pred_tokens)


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
