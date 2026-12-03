"""End-to-end tests against real SQL Server and PostgreSQL (docker compose up -d).

Run with: uv run pytest -m integration
They use dedicated ``sql2pg_it`` databases, so they never touch the demo data.
"""

from __future__ import annotations

import pytest
from sqlalchemy import create_engine, text

from sql2pg.config import Settings
from sql2pg.db import ensure_mssql_database, mssql_engine, pg_engine, wait_for
from sql2pg.loader import load_all
from sql2pg.schema import migrate_schema, reflect_mssql
from sql2pg.seed import seed
from sql2pg.simulate import simulate_changes
from sql2pg.validate import validate_all

pytestmark = pytest.mark.integration

DB = "sql2pg_it"


@pytest.fixture(scope="module")
def env():
    s = Settings(mssql_database=DB, pg_database=DB, _env_file=None)

    admin = create_engine(
        s.pg_url().set(database="postgres"), isolation_level="AUTOCOMMIT", pool_pre_ping=True
    )
    wait_for(admin, "postgres")
    with admin.connect() as conn:
        if not conn.execute(
            text("SELECT 1 FROM pg_database WHERE datname = :d"), {"d": DB}
        ).scalar():
            conn.exec_driver_sql(f'CREATE DATABASE "{DB}"')
    admin.dispose()

    ensure_mssql_database(s)
    source, target = mssql_engine(s), pg_engine(s)
    seed(source, scale=0.02)
    migrate_schema(source, target, s.pg_schema, drop=True)
    with source.connect() as conn:
        tables = reflect_mssql(conn)
    yield s, source, target, tables
    source.dispose()
    target.dispose()


def _load(env, **kw):
    s, source, target, tables = env
    summary = load_all(source, target, tables, schema=s.pg_schema, batch_size=500, **kw)
    return {t.table: t for t in summary.tables}


def _validate(env):
    s, source, target, tables = env
    return validate_all(source, target, tables, schema=s.pg_schema, sample_size=50, batch_size=500)


def test_01_full_load_then_validation_passes(env):
    loaded = _load(env)
    assert all(t.mode == "full" for t in loaded.values())
    assert loaded["customers"].inserted == 400
    assert loaded["order_items"].batches > 1  # batch size actually applied

    report = _validate(env)
    assert report.passed, [t.model_dump() for t in report.tables if not t.passed]


def test_02_incremental_load_reads_only_the_delta(env):
    _, source, _, _ = env
    sim = simulate_changes(source, customers=5, products=2, orders=7, new_orders=3, seed=1)

    loaded = _load(env)
    assert all(t.mode == "incremental" for t in loaded.values())
    assert loaded["customers"].rows_read == 5
    assert loaded["products"].rows_read == 2
    assert loaded["orders"].rows_read == 7 + 3
    assert loaded["orders"].inserted == 3
    assert loaded["order_items"].rows_read == sim.order_items_inserted
    assert _validate(env).passed

    again = _load(env)
    assert sum(t.rows_read for t in again.values()) == 0


def test_03_full_reload_is_idempotent(env):
    loaded = _load(env, full=True)
    assert all(t.inserted == 0 and t.updated == 0 for t in loaded.values())
    assert all(t.unchanged == t.rows_read for t in loaded.values())


def test_04_datetime2_is_truncated_to_microseconds_and_watermark_keeps_100ns(env):
    _, source, target, _ = env
    with source.connect() as conn:
        src_text = conn.execute(
            text(
                "SELECT CONVERT(VARCHAR(27), UpdatedAt, 121) "
                "FROM dbo.Customers WHERE CustomerID = 1"
            )
        ).scalar()
    with target.connect() as conn:
        tgt = conn.execute(text("SELECT updated_at FROM customers WHERE customer_id = 1")).scalar()
        wm = conn.execute(
            text("SELECT watermark FROM _sql2pg_state WHERE table_name = 'customers'")
        ).scalar()
    assert len(src_text.split(".")[1]) == 7
    assert (
        tgt.isoformat(sep=" ", timespec="microseconds") == src_text[:-1]
    )  # truncated, not rounded
    assert len(wm.split(".")[1]) == 7


def test_05_unicode_and_nulls_survive(env):
    _, source, target, _ = env
    with source.connect() as conn:
        cid, city, notes = conn.execute(
            text(
                "SELECT TOP 1 CustomerID, City, Notes FROM dbo.Customers "
                "WHERE Notes = N'Updated by simulate-changes 🚀' ORDER BY CustomerID"
            )
        ).one()
        src_nulls = conn.execute(
            text("SELECT COUNT(*) FROM dbo.Orders WHERE IsGift IS NULL")
        ).scalar()
    with target.connect() as conn:
        row = conn.execute(
            text("SELECT city, notes FROM customers WHERE customer_id = :c"), {"c": cid}
        ).one()
        tgt_nulls = conn.execute(text("SELECT count(*) FROM orders WHERE is_gift IS NULL")).scalar()
    assert (row.city, row.notes) == (city, notes) == ("São Paulo", "Updated by simulate-changes 🚀")
    assert tgt_nulls == src_nulls > 0


def test_06_validation_pinpoints_tampering_and_full_reload_repairs_it(env):
    _, _, target, _ = env
    with target.begin() as conn:
        conn.execute(
            text("UPDATE orders SET total_amount = total_amount + 0.01 WHERE order_id = 42")
        )
        conn.execute(
            text("UPDATE customers SET notes = coalesce(notes, '') || ' ' WHERE customer_id = 7")
        )

    report = _validate(env)
    assert not report.passed
    diffs = {(d.key, d.column) for t in report.tables for d in t.row_diffs}
    assert ("42", "total_amount") in diffs
    assert ("7", "notes") in diffs

    repaired = _load(env, full=True)
    assert repaired["orders"].updated == 1
    assert repaired["customers"].updated == 1
    assert _validate(env).passed
