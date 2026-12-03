"""SQL Server -> PostgreSQL data type mapping.

Pure functions with no database access, so every rule is unit tested.
The input mirrors what INFORMATION_SCHEMA.COLUMNS exposes for a column.
"""

from __future__ import annotations

import re

from pydantic import BaseModel, ConfigDict

# PostgreSQL timestamp/time types store at most microseconds (precision 6).
PG_MAX_FRACTIONAL_PRECISION = 6


class UnsupportedTypeError(ValueError):
    """Raised for SQL Server types that have no safe automatic PostgreSQL equivalent."""


class SourceType(BaseModel):
    """A SQL Server column type as described by INFORMATION_SCHEMA.COLUMNS."""

    model_config = ConfigDict(frozen=True)

    data_type: str
    char_max_length: int | None = None  # characters; -1 means (MAX)
    numeric_precision: int | None = None
    numeric_scale: int | None = None
    datetime_precision: int | None = None


class TypeMapping(BaseModel):
    model_config = ConfigDict(frozen=True)

    pg_type: str
    lossy: bool = False
    note: str | None = None


_SIMPLE: dict[str, str] = {
    "bigint": "BIGINT",
    "int": "INTEGER",
    "smallint": "SMALLINT",
    # TINYINT is 0..255 (unsigned); PostgreSQL has no 1-byte integer.
    "tinyint": "SMALLINT",
    "bit": "BOOLEAN",
    "real": "REAL",
    "date": "DATE",
    "uniqueidentifier": "UUID",
    "text": "TEXT",
    "ntext": "TEXT",
    "xml": "XML",
    "image": "BYTEA",
    "binary": "BYTEA",
    "varbinary": "BYTEA",
    "rowversion": "BYTEA",
    "timestamp": "BYTEA",  # SQL Server TIMESTAMP is ROWVERSION, not a date/time type.
    "smalldatetime": "TIMESTAMP(0)",
}

_UNSUPPORTED = {"sql_variant", "hierarchyid", "geography", "geometry", "cursor", "table"}

_TRUNCATION_NOTE = "sub-microsecond digits (100 ns ticks) are truncated"


def _fractional(precision: int | None) -> tuple[int, bool]:
    """Cap a SQL Server fractional-seconds precision (default 7) at PostgreSQL's 6."""
    p = 7 if precision is None else precision
    return min(p, PG_MAX_FRACTIONAL_PRECISION), p > PG_MAX_FRACTIONAL_PRECISION


def map_type(src: SourceType) -> TypeMapping:
    """Return the PostgreSQL type for a SQL Server column type."""
    t = src.data_type.lower().strip()

    if t in _UNSUPPORTED:
        raise UnsupportedTypeError(f"SQL Server type {t!r} needs a manual mapping decision")

    if t in _SIMPLE:
        note = None
        if t in ("rowversion", "timestamp"):
            note = "rowversion values are copied as opaque bytes; they are not regenerated"
        return TypeMapping(pg_type=_SIMPLE[t], note=note)

    if t in ("decimal", "numeric"):
        p = src.numeric_precision or 18
        s = src.numeric_scale or 0
        return TypeMapping(pg_type=f"NUMERIC({p},{s})")

    if t == "money":
        return TypeMapping(pg_type="NUMERIC(19,4)")
    if t == "smallmoney":
        return TypeMapping(pg_type="NUMERIC(10,4)")

    if t == "float":
        # FLOAT(n): n <= 24 is 4-byte, otherwise 8-byte. INFORMATION_SCHEMA reports 24 or 53.
        if src.numeric_precision is not None and src.numeric_precision <= 24:
            return TypeMapping(pg_type="REAL")
        return TypeMapping(pg_type="DOUBLE PRECISION")

    if t in ("char", "nchar", "varchar", "nvarchar"):
        length = src.char_max_length
        if length is None or length == -1:
            return TypeMapping(pg_type="TEXT")
        base = "CHAR" if t in ("char", "nchar") else "VARCHAR"
        return TypeMapping(pg_type=f"{base}({length})")

    if t == "datetime":
        # DATETIME has ~3.33 ms resolution; millisecond precision holds every value.
        return TypeMapping(pg_type="TIMESTAMP(3)")

    if t == "datetime2":
        p, lossy = _fractional(src.datetime_precision)
        return TypeMapping(
            pg_type=f"TIMESTAMP({p})", lossy=lossy, note=_TRUNCATION_NOTE if lossy else None
        )

    if t == "datetimeoffset":
        p, _ = _fractional(src.datetime_precision)
        return TypeMapping(
            pg_type=f"TIMESTAMPTZ({p})",
            lossy=True,
            note="values are normalized to UTC; the original offset is not preserved",
        )

    if t == "time":
        p, lossy = _fractional(src.datetime_precision)
        return TypeMapping(
            pg_type=f"TIME({p})", lossy=lossy, note=_TRUNCATION_NOTE if lossy else None
        )

    raise UnsupportedTypeError(f"unknown SQL Server type {t!r}")


# --- Column defaults -------------------------------------------------------

_DEFAULT_FUNCTIONS: dict[str, str] = {
    "getdate()": "LOCALTIMESTAMP",
    "sysdatetime()": "LOCALTIMESTAMP",
    "current_timestamp": "LOCALTIMESTAMP",
    "getutcdate()": "(now() AT TIME ZONE 'utc')",
    "sysutcdatetime()": "(now() AT TIME ZONE 'utc')",
    "sysdatetimeoffset()": "now()",
    "newid()": "gen_random_uuid()",
    "newsequentialid()": "gen_random_uuid()",
}

_NUMERIC_LITERAL = re.compile(r"^-?\d+(\.\d+)?$")
_STRING_LITERAL = re.compile(r"^N?'(.*)'$", re.DOTALL)


def _strip_parens(expr: str) -> str:
    s = expr.strip()
    while s.startswith("(") and s.endswith(")"):
        s = s[1:-1].strip()
    return s


def map_default(expr: str | None, pg_type: str) -> str | None:
    """Translate a SQL Server default expression such as ``((0))`` or ``(getdate())``.

    Returns ``None`` when the default cannot be translated safely; the caller
    logs it and the column is created without a default.
    """
    if expr is None:
        return None
    s = _strip_parens(expr)
    lowered = s.lower()

    if lowered in _DEFAULT_FUNCTIONS:
        return _DEFAULT_FUNCTIONS[lowered]
    if _NUMERIC_LITERAL.match(s):
        if pg_type == "BOOLEAN":
            return "FALSE" if s == "0" else "TRUE"
        return s
    m = _STRING_LITERAL.match(s)
    if m:
        return "'" + m.group(1) + "'"
    return None
