"""Schema conversion: reflect SQL Server metadata and render PostgreSQL DDL.

Reflection reads INFORMATION_SCHEMA / sys catalog views into pydantic models;
DDL rendering is a pure function of those models (unit tested without a database).
"""

from __future__ import annotations

from collections import defaultdict
from graphlib import TopologicalSorter

from pydantic import BaseModel
from sqlalchemy import Connection, Engine, text

from sql2pg.logging import get_logger
from sql2pg.naming import PG_MAX_IDENTIFIER, quote_pg, to_snake_case
from sql2pg.type_mapping import SourceType, map_default, map_type

log = get_logger(__name__)

_INTEGER_TYPES = {"SMALLINT", "INTEGER", "BIGINT"}


class ColumnDef(BaseModel):
    source_name: str
    name: str
    source_type: SourceType
    pg_type: str
    nullable: bool
    is_identity: bool = False
    source_default: str | None = None
    pg_default: str | None = None
    note: str | None = None

    @property
    def source_type_label(self) -> str:
        st = self.source_type
        t = st.data_type.upper()
        if st.data_type in ("char", "nchar", "varchar", "nvarchar", "binary", "varbinary"):
            return f"{t}({'MAX' if st.char_max_length == -1 else st.char_max_length})"
        if st.data_type in ("decimal", "numeric"):
            return f"{t}({st.numeric_precision},{st.numeric_scale})"
        if st.data_type in ("datetime2", "datetimeoffset", "time"):
            return f"{t}({st.datetime_precision})"
        return t


class ForeignKeyDef(BaseModel):
    name: str
    columns: list[str]
    ref_table: str
    ref_columns: list[str]


class IndexDef(BaseModel):
    name: str
    columns: list[str]
    unique: bool = False


class TableDef(BaseModel):
    source_schema: str
    source_name: str
    name: str
    columns: list[ColumnDef]
    primary_key: list[str]
    foreign_keys: list[ForeignKeyDef] = []
    indexes: list[IndexDef] = []

    def column(self, pg_name: str) -> ColumnDef:
        for c in self.columns:
            if c.name == pg_name:
                return c
        raise KeyError(pg_name)

    def find_column(self, name: str) -> ColumnDef | None:
        """Look up a column by its source or target name (case-insensitive)."""
        key = name.lower()
        for c in self.columns:
            if c.source_name.lower() == key or c.name == key:
                return c
        return None


def _ident(*parts: str) -> str:
    return "_".join(parts)[:PG_MAX_IDENTIFIER]


# --- Reflection ------------------------------------------------------------

_COLUMNS_SQL = """
SELECT c.TABLE_NAME, c.COLUMN_NAME, c.DATA_TYPE, c.CHARACTER_MAXIMUM_LENGTH,
       c.NUMERIC_PRECISION, c.NUMERIC_SCALE, c.DATETIME_PRECISION, c.IS_NULLABLE,
       c.COLUMN_DEFAULT,
       COLUMNPROPERTY(OBJECT_ID(QUOTENAME(c.TABLE_SCHEMA) + '.' + QUOTENAME(c.TABLE_NAME)),
                      c.COLUMN_NAME, 'IsIdentity') AS IS_IDENTITY
FROM INFORMATION_SCHEMA.COLUMNS c
JOIN INFORMATION_SCHEMA.TABLES t
  ON t.TABLE_SCHEMA = c.TABLE_SCHEMA AND t.TABLE_NAME = c.TABLE_NAME
WHERE c.TABLE_SCHEMA = :schema AND t.TABLE_TYPE = 'BASE TABLE'
ORDER BY c.TABLE_NAME, c.ORDINAL_POSITION
"""

_PK_SQL = """
SELECT tc.TABLE_NAME, kcu.COLUMN_NAME
FROM INFORMATION_SCHEMA.TABLE_CONSTRAINTS tc
JOIN INFORMATION_SCHEMA.KEY_COLUMN_USAGE kcu
  ON kcu.CONSTRAINT_SCHEMA = tc.CONSTRAINT_SCHEMA AND kcu.CONSTRAINT_NAME = tc.CONSTRAINT_NAME
WHERE tc.CONSTRAINT_TYPE = 'PRIMARY KEY' AND tc.TABLE_SCHEMA = :schema
ORDER BY tc.TABLE_NAME, kcu.ORDINAL_POSITION
"""

_FK_SQL = """
SELECT fk.name AS FK_NAME,
       OBJECT_NAME(fk.parent_object_id) AS TABLE_NAME,
       COL_NAME(fkc.parent_object_id, fkc.parent_column_id) AS COLUMN_NAME,
       OBJECT_NAME(fk.referenced_object_id) AS REF_TABLE,
       COL_NAME(fkc.referenced_object_id, fkc.referenced_column_id) AS REF_COLUMN
FROM sys.foreign_keys fk
JOIN sys.foreign_key_columns fkc ON fkc.constraint_object_id = fk.object_id
WHERE OBJECT_SCHEMA_NAME(fk.parent_object_id) = :schema
ORDER BY fk.name, fkc.constraint_column_id
"""

_INDEX_SQL = """
SELECT OBJECT_NAME(i.object_id) AS TABLE_NAME, i.name AS INDEX_NAME, i.is_unique,
       COL_NAME(ic.object_id, ic.column_id) AS COLUMN_NAME
FROM sys.indexes i
JOIN sys.index_columns ic ON ic.object_id = i.object_id AND ic.index_id = i.index_id
WHERE i.is_primary_key = 0 AND i.type > 0 AND ic.is_included_column = 0
  AND OBJECTPROPERTY(i.object_id, 'IsUserTable') = 1
  AND OBJECT_SCHEMA_NAME(i.object_id) = :schema
ORDER BY TABLE_NAME, i.name, ic.key_ordinal
"""


def reflect_mssql(conn: Connection, schema: str = "dbo") -> list[TableDef]:
    """Read table definitions from SQL Server, returned in FK dependency order."""
    params = {"schema": schema}

    columns: dict[str, list[ColumnDef]] = defaultdict(list)
    for r in conn.execute(text(_COLUMNS_SQL), params).mappings():
        src_type = SourceType(
            data_type=r["DATA_TYPE"],
            char_max_length=r["CHARACTER_MAXIMUM_LENGTH"],
            numeric_precision=r["NUMERIC_PRECISION"],
            numeric_scale=r["NUMERIC_SCALE"],
            datetime_precision=r["DATETIME_PRECISION"],
        )
        mapping = map_type(src_type)
        pg_default = map_default(r["COLUMN_DEFAULT"], mapping.pg_type)
        if r["COLUMN_DEFAULT"] is not None and pg_default is None:
            log.warning(
                "schema.default_not_translated",
                table=r["TABLE_NAME"],
                column=r["COLUMN_NAME"],
                default=r["COLUMN_DEFAULT"],
            )
        columns[r["TABLE_NAME"]].append(
            ColumnDef(
                source_name=r["COLUMN_NAME"],
                name=to_snake_case(r["COLUMN_NAME"]),
                source_type=src_type,
                pg_type=mapping.pg_type,
                nullable=r["IS_NULLABLE"] == "YES",
                is_identity=bool(r["IS_IDENTITY"]),
                source_default=r["COLUMN_DEFAULT"],
                pg_default=pg_default,
                note=mapping.note,
            )
        )

    pks: dict[str, list[str]] = defaultdict(list)
    for r in conn.execute(text(_PK_SQL), params).mappings():
        pks[r["TABLE_NAME"]].append(to_snake_case(r["COLUMN_NAME"]))

    fk_rows: dict[tuple[str, str], list] = defaultdict(list)
    for r in conn.execute(text(_FK_SQL), params).mappings():
        fk_rows[(r["TABLE_NAME"], r["FK_NAME"])].append(r)

    fks: dict[str, list[ForeignKeyDef]] = defaultdict(list)
    for (table, _), rows in fk_rows.items():
        t, ref = to_snake_case(table), to_snake_case(rows[0]["REF_TABLE"])
        cols = [to_snake_case(r["COLUMN_NAME"]) for r in rows]
        fks[table].append(
            ForeignKeyDef(
                name=_ident("fk", t, *cols),
                columns=cols,
                ref_table=ref,
                ref_columns=[to_snake_case(r["REF_COLUMN"]) for r in rows],
            )
        )

    idx_rows: dict[tuple[str, str], list] = defaultdict(list)
    for r in conn.execute(text(_INDEX_SQL), params).mappings():
        idx_rows[(r["TABLE_NAME"], r["INDEX_NAME"])].append(r)

    indexes: dict[str, list[IndexDef]] = defaultdict(list)
    for (table, _), rows in idx_rows.items():
        cols = [to_snake_case(r["COLUMN_NAME"]) for r in rows]
        unique = bool(rows[0]["is_unique"])
        indexes[table].append(
            IndexDef(
                name=_ident("ux" if unique else "ix", to_snake_case(table), *cols),
                columns=cols,
                unique=unique,
            )
        )

    tables = [
        TableDef(
            source_schema=schema,
            source_name=name,
            name=to_snake_case(name),
            columns=cols,
            primary_key=pks.get(name, []),
            foreign_keys=fks.get(name, []),
            indexes=indexes.get(name, []),
        )
        for name, cols in columns.items()
    ]
    for t in tables:
        if not t.primary_key:
            raise ValueError(
                f"table {t.source_name} has no primary key; idempotent upserts and "
                "row-level validation require one"
            )
    return dependency_order(tables)


def dependency_order(tables: list[TableDef]) -> list[TableDef]:
    """Sort tables so that referenced (parent) tables come before their children."""
    by_name = {t.name: t for t in tables}
    graph = {
        t.name: {fk.ref_table for fk in t.foreign_keys if fk.ref_table != t.name} & by_name.keys()
        for t in tables
    }
    sorter = TopologicalSorter(graph)
    return [by_name[n] for n in sorter.static_order()]


# --- DDL rendering ---------------------------------------------------------


def _qualified(schema: str, table: str) -> str:
    return f"{quote_pg(schema)}.{quote_pg(table)}"


def _literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def render_column(col: ColumnDef) -> str:
    parts = [quote_pg(col.name), col.pg_type]
    if col.is_identity and col.pg_type in _INTEGER_TYPES:
        # BY DEFAULT (not ALWAYS) so the loader can insert the source key values verbatim.
        parts.append("GENERATED BY DEFAULT AS IDENTITY")
    elif col.pg_default is not None:
        parts.append(f"DEFAULT {col.pg_default}")
    if not col.nullable:
        parts.append("NOT NULL")
    return " ".join(parts)


def render_create_table(table: TableDef, schema: str) -> list[str]:
    """CREATE TABLE plus column comments that document the source type."""
    body = [f"    {render_column(c)}" for c in table.columns]
    pk_cols = ", ".join(quote_pg(c) for c in table.primary_key)
    body.append(f"    CONSTRAINT {quote_pg(_ident('pk', table.name))} PRIMARY KEY ({pk_cols})")
    stmts = [
        f"CREATE TABLE IF NOT EXISTS {_qualified(schema, table.name)} (\n"
        + ",\n".join(body)
        + "\n)"
    ]
    for c in table.columns:
        comment = f"source: {table.source_name}.{c.source_name} {c.source_type_label}"
        if c.note:
            comment += f"; {c.note}"
        stmts.append(
            f"COMMENT ON COLUMN {_qualified(schema, table.name)}.{quote_pg(c.name)} "
            f"IS {_literal(comment)}"
        )
    return stmts


def render_indexes(table: TableDef, schema: str) -> list[str]:
    return [
        f"CREATE {'UNIQUE ' if ix.unique else ''}INDEX IF NOT EXISTS {quote_pg(ix.name)} "
        f"ON {_qualified(schema, table.name)} ({', '.join(quote_pg(c) for c in ix.columns)})"
        for ix in table.indexes
    ]


def render_foreign_keys(table: TableDef, schema: str) -> list[str]:
    """ADD CONSTRAINT has no IF NOT EXISTS, so guard it with a catalog check."""
    stmts = []
    for fk in table.foreign_keys:
        add = (
            f"ALTER TABLE {_qualified(schema, table.name)} ADD CONSTRAINT {quote_pg(fk.name)} "
            f"FOREIGN KEY ({', '.join(quote_pg(c) for c in fk.columns)}) "
            f"REFERENCES {_qualified(schema, fk.ref_table)} "
            f"({', '.join(quote_pg(c) for c in fk.ref_columns)})"
        )
        stmts.append(
            "DO $$ BEGIN\n"
            f"  IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = {_literal(fk.name)}\n"
            f"                 AND connamespace = {_literal(schema)}::regnamespace) THEN\n"
            f"    {add};\n"
            "  END IF;\n"
            "END $$"
        )
    return stmts


def render_tables(tables: list[TableDef], schema: str) -> list[str]:
    """Tables with primary keys only (what the loader needs for its upserts)."""
    stmts = [f"CREATE SCHEMA IF NOT EXISTS {quote_pg(schema)}"]
    for t in tables:
        stmts += render_create_table(t, schema)
    return stmts


def render_constraints(tables: list[TableDef], schema: str) -> list[str]:
    """Secondary indexes, then foreign keys. Applied after the bulk load (see ``loader``)."""
    stmts: list[str] = []
    for t in tables:
        stmts += render_indexes(t, schema)
    for t in tables:
        stmts += render_foreign_keys(t, schema)
    return stmts


# --- Orchestration ---------------------------------------------------------


def migrate_schema(source: Engine, target: Engine, schema: str, *, drop: bool = False) -> int:
    """Create target tables and primary keys. Idempotent; ``drop=True`` recreates them.

    Secondary indexes and foreign keys are deliberately not created here: building
    them once after the bulk load is much faster than maintaining them row by row,
    and adding the FKs then doubles as a referential-integrity check on the loaded
    data. ``apply_constraints`` does that (``load`` calls it automatically).
    """
    with source.connect() as conn:
        tables = reflect_mssql(conn)

    for t in tables:
        for c in t.columns:
            if c.note:
                log.info("schema.lossy_or_noted", table=t.name, column=c.name, note=c.note)

    with target.begin() as conn:
        if drop:
            for t in reversed(tables):
                conn.exec_driver_sql(f"DROP TABLE IF EXISTS {_qualified(schema, t.name)} CASCADE")
            conn.exec_driver_sql(f"DROP TABLE IF EXISTS {_qualified(schema, '_sql2pg_state')}")
            log.info("schema.dropped", tables=[t.name for t in tables])
        for stmt in render_tables(tables, schema):
            conn.exec_driver_sql(stmt)

    log.info("schema.migrated", tables=[t.name for t in tables], schema=schema)
    return len(tables)


def apply_constraints(target: Engine, tables: list[TableDef], schema: str) -> int:
    """Create secondary indexes and foreign keys (idempotent). Returns statements run."""
    stmts = render_constraints(tables, schema)
    with target.begin() as conn:
        for stmt in stmts:
            conn.exec_driver_sql(stmt)
    log.info("schema.constraints_applied", statements=len(stmts))
    return len(stmts)
