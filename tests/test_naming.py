import pytest

from sql2pg.naming import quote_mssql, quote_pg, to_snake_case


@pytest.mark.parametrize(
    ("src", "expected"),
    [
        ("Customers", "customers"),
        ("OrderItems", "order_items"),
        ("CustomerID", "customer_id"),
        ("CustomerGUID", "customer_guid"),
        ("SKU", "sku"),
        ("UpdatedAt", "updated_at"),
        ("already_snake", "already_snake"),
        ("Unit Price", "unit_price"),
        ("2FA", "_2_fa"),
    ],
)
def test_to_snake_case(src, expected):
    assert to_snake_case(src) == expected


def test_to_snake_case_truncates_to_postgres_limit():
    assert len(to_snake_case("A" * 100)) == 63


def test_quoting_escapes_delimiters():
    assert quote_pg('we"ird') == '"we""ird"'
    assert quote_mssql("we]ird") == "[we]]ird]"
