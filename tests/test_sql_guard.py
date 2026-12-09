import pytest
from sqlglot.errors import ParseError

from nl2sql_bench.executor.guard import SQLGuardError, guard_sql
from nl2sql_bench.scoring import sql_norm
from nl2sql_bench.scoring.sql_norm import has_top_level_order_by


def test_guard_strips_comments_and_trailing_semicolons() -> None:
    sql = "#! note\n(/* outer /* inner ; */ end */ SeLeCt ';' AS `field;name` // note\n); -- end"
    assert guard_sql(sql).split() == ["(", "SeLeCt", "';'", "AS", "`field;name`", ")"]


def test_guard_ends_line_comments_at_line_feed() -> None:
    assert guard_sql("SELECT 1 -- comment\r still a comment\n;") == "SELECT 1"


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT $label$semi; /* literal */$label$ AS value",
        "SELECT $$a;b$$ AS value",
        "SELECT ‘a;b’ AS “field;name”",
        "SELECT 'it\\'s; a string' AS value",
        "SELECT 'it''s; a string' AS value",
        "WITH 1 AS n SELECT n",
        "SELECT 1 WITH TOTALS",
    ],
)
def test_guard_preserves_valid_read_queries(sql: str) -> None:
    assert guard_sql(sql) == sql


@pytest.mark.parametrize(
    "sql",
    [
        "",
        "-- comment only",
        'SELECT 1; SELECT 2',
        "(SELECT 1; SELECT 2)",
        "SELECT 1; /* note */ SELECT 2",
        "SELECTsomething",
        "EXPLAIN SELECT 1",
        "/* first */ INSERT INTO sample VALUES (1)",
        "SELECT 1 /* unterminated",
        "SELECT 'unterminated",
    ],
)
def test_guard_rejects_empty_non_select_or_multiple_statements(sql: str) -> None:
    with pytest.raises(SQLGuardError):
        guard_sql(sql)


@pytest.mark.parametrize(
    ("sql", "ordered"),
    [
        ("SELECT x FROM t ORDER BY x", True),
        ("((SELECT x FROM t ORDER BY x))", True),
        ("WITH a AS (SELECT x FROM t ORDER BY x) SELECT x FROM a", False),
        ("SELECT * FROM (SELECT x FROM t ORDER BY x)", False),
        ("SELECT row_number() OVER (ORDER BY x) FROM t", False),
        ("SELECT x FROM t WINDOW w AS (ORDER BY x)", False),
        ("SELECT 'ORDER BY' AS label /* ORDER BY x */", False),
        ("SELECT x FROM a ORDER BY x UNION ALL SELECT x FROM b ORDER BY x", False),
        ("SELECT * FROM (SELECT x FROM a UNION ALL SELECT x FROM b) ORDER BY x", True),
    ],
)
def test_top_level_order_by(sql: str, ordered: bool) -> None:
    assert has_top_level_order_by(sql) is ordered


@pytest.mark.parametrize(
    ("sql", "ordered"),
    [
        ("((SELECT x FROM t ORDER /* between */ BY x));", True),
        ("SELECT x FROM t QUALIFY row_number() OVER (ORDER BY x) = 1", False),
        ("SELECT $text$ ORDER BY 1; $text$ AS label", False),
        ("SELECT x FROM a UNION ALL SELECT x FROM b ORDER BY x", False),
        ("SELECT * EXCEPT (internal_id) FROM t ORDER BY x", True),
    ],
)
def test_top_level_order_by_uses_lexical_fallback(
    sql: str, ordered: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    def cannot_parse(query: str, *, read: str) -> None:
        raise ParseError("Unsupported syntax")

    monkeypatch.setattr(sql_norm, "parse_one", cannot_parse)
    assert has_top_level_order_by(sql) is ordered
