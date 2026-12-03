"""Batched, idempotent, incremental data load from SQL Server into PostgreSQL.

Per table:
1. Snapshot the upper bound ``hi = MAX(UpdatedAt)`` on the source.
2. Stream rows with ``lo < UpdatedAt <= hi`` (``lo`` = stored watermark; none on a full load).
3. For each batch: COPY into a temp staging table, then upsert into the target with
   ``INSERT ... ON CONFLICT (pk) DO UPDATE ... WHERE row IS DISTINCT FROM excluded``.
   Each batch is its own transaction.
4. Advance the watermark to ``hi`` only after every batch committed.

Re-running is always safe: a crash mid-table leaves the watermark untouched, so the
same window is read again and the upsert turns already-loaded rows into no-ops.

The watermark is stored as text in SQL Server's own format (``CONVERT(..., 121)``,
100 ns precision) and compared on the server. Round-tripping it through a Python
``datetime`` would truncate it to microseconds (and pymssql binds ``datetime``
parameters with only millisecond precision), which would re-read or skip rows.
"""

from __future__ import annotations

import time
from typing import Literal

from pydantic import BaseModel, computed_field
from sqlalchemy import Engine, text

from sql2pg.logging import get_logger
from sql2pg.naming import quote_mssql, quote_pg
from sql2pg.schema import TableDef, apply_constraints

log = get_logger(__name__)

STATE_TABLE = "_sql2pg_state"


class TableLoadResult(BaseModel):
    table: str
    mode: Literal["full", "incremental"]
    rows_read: int = 0
    inserted: int = 0
    updated: int = 0
    unchanged: int = 0
    batches: int = 0
    seconds: float = 0.0
    watermark_from: str | None = None
    watermark_to: str | None = None

    @computed_field
    @property
    def rows_per_s(self) -> float:
        return round(self.rows_read / self.seconds, 1) if self.seconds else 0.0


class LoadSummary(BaseModel):
    tables: list[TableLoadResult]
    seconds: float

    @computed_field
    @property
    def rows_read(self) -> int:
        return sum(t.rows_read for t in self.tables)

    @computed_field
    @property
    def rows_per_s(self) -> float:
        return round(self.rows_read / self.seconds, 1) if self.seconds else 0.0


# --- SQL builders (pure, unit tested) ---------------------------------------


def build_source_query(
    table: TableDef, incremental_column: str | None, *, has_lower_bound: bool
) -> str:
    cols = ", ".join(quote_mssql(c.source_name) for c in table.columns)
    sql = f"SELECT {cols} FROM {quote_mssql(table.source_schema)}.{quote_mssql(table.source_name)}"
    if incremental_column:
        col = table.find_column(incremental_column)
        assert col is not None
        inc = quote_mssql(col.source_name)
        cast = col.source_type_label
        sql += f" WHERE {inc} <= CAST(:hi AS {cast})"
        if has_lower_bound:
            sql += f" AND {inc} > CAST(:lo AS {cast})"
    pk = ", ".join(quote_mssql(table.column(c).source_name) for c in table.primary_key)
    return f"{sql} ORDER BY {pk}"


def build_upsert(table: TableDef, schema: str, stage: str) -> str:
    target = f"{quote_pg(schema)}.{quote_pg(table.name)}"
    cols = [quote_pg(c.name) for c in table.columns]
    pk = [quote_pg(c) for c in table.primary_key]
    non_pk = [c for c in cols if c not in pk]
    sql = (
        f"INSERT INTO {target} AS t ({', '.join(cols)})\n"
        f"SELECT {', '.join(cols)} FROM {quote_pg(stage)}\n"
        f"ON CONFLICT ({', '.join(pk)}) "
    )
    if not non_pk:
        return sql + "DO NOTHING\nRETURNING TRUE"
    sets = ", ".join(f"{c} = EXCLUDED.{c}" for c in non_pk)
    old = ", ".join(f"t.{c}" for c in non_pk)
    new = ", ".join(f"EXCLUDED.{c}" for c in non_pk)
    # Skipping identical rows keeps re-runs free of dead tuples and lets us
    # report inserted / updated / unchanged separately.
    return (
        f"{sql}DO UPDATE SET {sets}\n"
        f"WHERE ({old}) IS DISTINCT FROM ({new})\n"
        "RETURNING (xmax = 0) AS inserted"
    )


# --- State -----------------------------------------------------------------


def ensure_state_table(target: Engine, schema: str) -> None:
    with target.begin() as conn:
        conn.exec_driver_sql(
            f"CREATE TABLE IF NOT EXISTS {_state_table(schema)} ("
            "table_name TEXT PRIMARY KEY, "
            "incremental_column TEXT, "
            "watermark TEXT, "
            "last_mode TEXT NOT NULL, "
            "last_rows_read BIGINT NOT NULL, "
            "last_run_at TIMESTAMPTZ NOT NULL DEFAULT now())"
        )


def _state_table(schema: str) -> str:
    return f"{quote_pg(schema)}.{quote_pg(STATE_TABLE)}"


def get_watermark(target: Engine, schema: str, table: str) -> str | None:
    with target.connect() as conn:
        return conn.execute(
            text(f"SELECT watermark FROM {_state_table(schema)} WHERE table_name = :t"),
            {"t": table},
        ).scalar()


def _save_state(target: Engine, schema: str, result: TableLoadResult, inc_col: str | None) -> None:
    with target.begin() as conn:
        conn.execute(
            text(
                f"INSERT INTO {_state_table(schema)} (table_name, incremental_column, "
                "watermark, last_mode, last_rows_read, last_run_at) "
                "VALUES (:t, :c, :w, :m, :n, now()) "
                "ON CONFLICT (table_name) DO UPDATE SET "
                "incremental_column = EXCLUDED.incremental_column, "
                "watermark = EXCLUDED.watermark, last_mode = EXCLUDED.last_mode, "
                "last_rows_read = EXCLUDED.last_rows_read, last_run_at = EXCLUDED.last_run_at"
            ),
            {
                "t": result.table,
                "c": inc_col,
                "w": result.watermark_to,
                "m": result.mode,
                "n": result.rows_read,
            },
        )


# --- Load ------------------------------------------------------------------


def load_table(
    source: Engine,
    target: Engine,
    table: TableDef,
    *,
    schema: str,
    batch_size: int,
    full: bool = False,
    incremental_column: str | None = "UpdatedAt",
) -> TableLoadResult:
    started = time.perf_counter()
    inc = table.find_column(incremental_column) if incremental_column else None

    lo = None if full or inc is None else get_watermark(target, schema, table.name)
    mode: Literal["full", "incremental"] = "incremental" if lo is not None else "full"
    result = TableLoadResult(table=table.name, mode=mode, watermark_from=lo)

    hi = None
    if inc is not None:
        with source.connect() as conn:
            hi = conn.execute(
                text(
                    f"SELECT CONVERT(VARCHAR(27), MAX({quote_mssql(inc.source_name)}), 121) "
                    f"FROM {quote_mssql(table.source_schema)}.{quote_mssql(table.source_name)}"
                )
            ).scalar()
        result.watermark_to = hi
        if hi is None:  # empty source table
            log.info("load.table_empty", table=table.name)
            result.seconds = round(time.perf_counter() - started, 3)
            _save_state(target, schema, result, inc.source_name)
            return result

    query = build_source_query(
        table, inc.source_name if inc else None, has_lower_bound=lo is not None
    )
    params = {"hi": hi, "lo": lo} if inc else {}

    stage = f"_stage_{table.name}"[:63]
    target_q = f"{quote_pg(schema)}.{quote_pg(table.name)}"
    copy_sql = (
        f"COPY {quote_pg(stage)} ({', '.join(quote_pg(c.name) for c in table.columns)}) FROM STDIN"
    )
    upsert_sql = build_upsert(table, schema, stage)

    log.info("load.table_start", table=table.name, mode=mode, watermark_from=lo, watermark_to=hi)
    raw = target.raw_connection()
    try:
        pg = raw.driver_connection
        with pg.cursor() as cur:
            cur.execute(
                f"CREATE TEMP TABLE IF NOT EXISTS {quote_pg(stage)} "
                f"(LIKE {target_q}) ON COMMIT DELETE ROWS"
            )
        pg.commit()

        with source.connect() as sconn:
            rows = sconn.execution_options(yield_per=batch_size).execute(text(query), params)
            # Explicit size: without it pymssql (cursor.arraysize = 1) yields one row per batch.
            for batch in rows.partitions(batch_size):
                with pg.cursor() as cur:
                    with cur.copy(copy_sql) as copy:
                        for row in batch:
                            copy.write_row(row)
                    cur.execute(upsert_sql)
                    flags = [r[0] for r in cur.fetchall()]
                pg.commit()

                inserted = sum(1 for f in flags if f)
                result.rows_read += len(batch)
                result.inserted += inserted
                result.updated += len(flags) - inserted
                result.unchanged += len(batch) - len(flags)
                result.batches += 1
                log.debug("load.batch", table=table.name, rows=len(batch), total=result.rows_read)

        # Keep identity sequences ahead of the copied keys so new PostgreSQL inserts don't collide.
        with pg.cursor() as cur:
            for c in table.columns:
                if c.is_identity:
                    cur.execute(
                        f"SELECT setval(pg_get_serial_sequence(%s, %s), "
                        f"GREATEST((SELECT MAX({quote_pg(c.name)}) FROM {target_q}), 1))",
                        (target_q, c.name),
                    )
        pg.commit()
    except Exception:
        raw.driver_connection.rollback()
        raise
    finally:
        raw.close()

    result.seconds = round(time.perf_counter() - started, 3)
    _save_state(target, schema, result, inc.source_name if inc else None)
    log.info(
        "load.table_done",
        table=table.name,
        mode=mode,
        rows_read=result.rows_read,
        inserted=result.inserted,
        updated=result.updated,
        unchanged=result.unchanged,
        seconds=result.seconds,
        rows_per_s=result.rows_per_s,
    )
    return result


def load_all(
    source: Engine,
    target: Engine,
    tables: list[TableDef],
    *,
    schema: str,
    batch_size: int,
    full: bool = False,
    incremental_column: str | None = "UpdatedAt",
) -> LoadSummary:
    """Load tables in FK dependency order (parents first), then build indexes and FKs."""
    started = time.perf_counter()
    ensure_state_table(target, schema)
    results = [
        load_table(
            source,
            target,
            t,
            schema=schema,
            batch_size=batch_size,
            full=full,
            incremental_column=incremental_column,
        )
        for t in tables
    ]
    # Indexes/FKs are built once the data is in (no-op when they already exist).
    apply_constraints(target, tables, schema)
    summary = LoadSummary(tables=results, seconds=round(time.perf_counter() - started, 3))
    log.info("load.done", rows_read=summary.rows_read, seconds=summary.seconds)
    return summary
