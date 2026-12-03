"""Identifier normalization: SQL Server PascalCase -> PostgreSQL snake_case.

PostgreSQL folds unquoted identifiers to lower case, so keeping SQL Server's
mixed-case names would force every downstream query to quote them. We convert
to snake_case once, at schema-migration time, and keep the mapping explicit.
"""

from __future__ import annotations

import re

_ACRONYM_BOUNDARY = re.compile(r"([A-Z]+)([A-Z][a-z])")
_WORD_BOUNDARY = re.compile(r"([a-z\d])([A-Z])")
_NON_IDENT = re.compile(r"[^a-z0-9_]+")

PG_MAX_IDENTIFIER = 63


def to_snake_case(name: str) -> str:
    """Convert ``OrderItems`` -> ``order_items``, ``CustomerID`` -> ``customer_id``."""
    s = _ACRONYM_BOUNDARY.sub(r"\1_\2", name.strip())
    s = _WORD_BOUNDARY.sub(r"\1_\2", s)
    s = _NON_IDENT.sub("_", s.lower()).strip("_")
    s = re.sub(r"_+", "_", s)
    if not s:
        raise ValueError(f"cannot derive identifier from {name!r}")
    if s[0].isdigit():
        s = f"_{s}"
    return s[:PG_MAX_IDENTIFIER]


def quote_pg(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


def quote_mssql(identifier: str) -> str:
    return "[" + identifier.replace("]", "]]") + "]"
