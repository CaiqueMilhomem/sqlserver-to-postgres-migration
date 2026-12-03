from sql2pg.loader import TableLoadResult, build_source_query, build_upsert
from sql2pg.schema import ColumnDef, TableDef
from sql2pg.type_mapping import SourceType


def _table() -> TableDef:
    def c(src, name, pg_type, data_type, **kw):
        return ColumnDef(
            source_name=src,
            name=name,
            source_type=SourceType(data_type=data_type, **kw),
            pg_type=pg_type,
            nullable=False,
        )

    return TableDef(
        source_schema="dbo",
        source_name="Orders",
        name="orders",
        columns=[
            c("OrderID", "order_id", "BIGINT", "bigint"),
            c("Status", "status", "VARCHAR(20)", "nvarchar", char_max_length=20),
            c("UpdatedAt", "updated_at", "TIMESTAMP(6)", "datetime2", datetime_precision=7),
        ],
        primary_key=["order_id"],
    )


def test_full_load_query_has_upper_bound_only():
    sql = build_source_query(_table(), "UpdatedAt", has_lower_bound=False)
    assert sql == (
        "SELECT [OrderID], [Status], [UpdatedAt] FROM [dbo].[Orders] "
        "WHERE [UpdatedAt] <= CAST(:hi AS DATETIME2(7)) ORDER BY [OrderID]"
    )


def test_incremental_query_compares_watermark_in_source_precision():
    sql = build_source_query(_table(), "updated_at", has_lower_bound=True)
    assert "[UpdatedAt] > CAST(:lo AS DATETIME2(7))" in sql
    assert "[UpdatedAt] <= CAST(:hi AS DATETIME2(7))" in sql


def test_query_without_incremental_column_reads_everything():
    sql = build_source_query(_table(), None, has_lower_bound=False)
    assert "WHERE" not in sql
    assert sql.endswith("ORDER BY [OrderID]")


def test_upsert_skips_identical_rows_and_reports_inserts():
    sql = build_upsert(_table(), "public", "_stage_orders")
    assert sql.startswith('INSERT INTO "public"."orders" AS t ("order_id", "status", "updated_at")')
    assert 'ON CONFLICT ("order_id") DO UPDATE SET "status" = EXCLUDED."status"' in sql
    assert 'WHERE (t."status", t."updated_at") IS DISTINCT FROM' in sql
    assert sql.endswith("RETURNING (xmax = 0) AS inserted")


def test_upsert_for_key_only_table_does_nothing_on_conflict():
    t = _table()
    t.columns = t.columns[:1]
    assert "DO NOTHING" in build_upsert(t, "public", "_stage")


def test_rows_per_second():
    assert TableLoadResult(table="x", mode="full", rows_read=1000, seconds=2).rows_per_s == 500
    assert TableLoadResult(table="x", mode="full").rows_per_s == 0
