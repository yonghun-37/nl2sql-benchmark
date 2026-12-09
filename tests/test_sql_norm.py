import pytest
from sqlglot.errors import ParseError

from nl2sql_bench.scoring import sql_norm


@pytest.mark.parametrize(
    ("gold", "pred", "expected"),
    [
        ("Select SUM(cost) AS total FROM Sales;", "select sum( cost ) amount from Sales", True),
        (
            "SELECT a.cost AS total FROM Sales a ORDER BY total",
            "SELECT b.cost AS amount FROM Sales b ORDER BY amount",
            True,
        ),
        ("SELECT a.cost FROM Sales a", "SELECT Sales.cost FROM Sales", True),
        ("SELECT 'A  B' AS label", "select 'A B' as alias", False),
        ("SELECT 'A'", "select 'a'", False),
        ("SELECT Cost FROM Sales", "select cost from Sales", False),
        ("SELECT Date FROM Sales", "select date from Sales", False),
        ("SELECT cost FROM Sales", 'select "cost" from Sales', True),
        (
            "SELECT number AS n FROM numbers(3) WHERE n > 0",
            "SELECT number AS m FROM numbers(3) WHERE m > 0",
            True,
        ),
        (
            "SELECT number AS n FROM numbers(3) WHERE n > 0",
            "SELECT number AS m FROM numbers(3) WHERE n > 0",
            False,
        ),
        ("SELECT 1 AS a UNION ALL SELECT 2 AS a", "SELECT 1 AS b UNION ALL SELECT 2 AS b", True),
        (
            "WITH src AS (SELECT 1 x) SELECT a.x FROM src a",
            "WITH src AS (SELECT 1 x) SELECT b.x FROM src b",
            True,
        ),
        (
            "SELECT a.x FROM t a CROSS JOIN (SELECT 999 AS x) AS _t1_0(x)",
            "SELECT _t1_0.x FROM t a CROSS JOIN (SELECT 999 AS x) AS _t1_0(x)",
            False,
        ),
        (
            "SELECT a.x FROM t a JOIN t b ON a.id = b.id",
            "SELECT b.x FROM t a JOIN t b ON a.id = b.id",
            False,
        ),
        ("SELECT a FROM (SELECT 1 a, 2 b)", "SELECT a FROM (SELECT 1 b, 2 a)", False),
        ("SELECT 1", "SELECT 1; SELECT 2", False),
        ("", "", False),
    ],
)
def test_em_norm(gold: str, pred: str, expected: bool) -> None:
    assert sql_norm.em_norm(gold, pred) is expected


def test_em_norm_uses_lexical_fallback_on_parse_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    def unrecognized_sql(*args: object, **kwargs: object) -> None:
        raise ParseError("Unsupported syntax")

    monkeypatch.setattr(sql_norm, "parse_one", unrecognized_sql)
    assert sql_norm.em_norm("SELECT 'A; B' AS label /* text */;", "select 'A; B' as result")
    assert not sql_norm.em_norm("SELECT 'A; B'", "select 'a; b'")
