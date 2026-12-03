"""Post-migration validation: row counts, per-table checksums and row sampling.

Checksums are computed in Python over a canonical text form of each row,
not with HASHBYTES()/md5() in the databases: the two engines render decimals,
timestamps, booleans and UUIDs differently, so server-side hashes would never
match even for identical data. Both sides are streamed in primary-key order and
hashed per primary-key bucket, so a mismatch is reported as a key range
instead of just "the table differs".
"""

from __future__ import annotations

import hashlib
import random
import time
import uuid
from collections.abc import Iterable, Sequence
from datetime import UTC, date, datetime
from datetime import time as dtime
from decimal import Decimal
from pathlib import Path
from typing import Any

from pydantic import BaseModel, computed_field
from sqlalchemy import Engine, text

from sql2pg.logging import get_logger
from sql2pg.naming import quote_mssql, quote_pg
from sql2pg.schema import TableDef

log = get_logger(__name__)

NULL = "\x00N"  # cannot collide with real text: PostgreSQL text cannot contain NUL
FIELD_SEP = "\x1f"
BUCKET_SIZE = 10_000
MAX_REPORTED_DIFFS = 20


def normalize(value: Any) -> str:
    """Canonical, driver-independent text form of a single value."""
    if value is None:
        return NULL
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, Decimal):
        # 12.30 (NUMERIC(12,2)) and 12.3 are the same number.
        return format(value.normalize(), "f")
    if isinstance(value, float):
        return repr(value)
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            value = value.astimezone(UTC).replace(tzinfo=None)
        return value.isoformat(timespec="microseconds")
    if isinstance(value, (date, dtime)):
        return value.isoformat()
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value).hex()
    return str(value)


def row_fingerprint(row: Sequence[Any]) -> bytes:
    return FIELD_SEP.join(normalize(v) for v in row).encode("utf-8")


class _BucketHasher:
    """Accumulates md5 digests per primary-key bucket."""

    def __init__(self, by_value: bool) -> None:
        self.by_value = by_value
        self.buckets: dict[int, Any] = {}
        self.counts: dict[int, int] = {}
        self.position = 0

    def add(self, pk: Any, row: Sequence[Any]) -> None:
        key = (int(pk) if self.by_value else self.position) // BUCKET_SIZE
        self.position += 1
        h = self.buckets.get(key)
        if h is None:
            h = self.buckets[key] = hashlib.md5(usedforsecurity=False)
            self.counts[key] = 0
        h.update(row_fingerprint(row))
        h.update(b"\n")
        self.counts[key] += 1

    def digests(self) -> dict[int, str]:
        return {k: h.hexdigest() for k, h in self.buckets.items()}

    def table_digest(self) -> str:
        total = hashlib.md5(usedforsecurity=False)
        for k in sorted(self.buckets):
            total.update(f"{k}:{self.buckets[k].hexdigest()};".encode())
        return total.hexdigest()


class RowDiff(BaseModel):
    key: str
    column: str
    source: str
    target: str


class TableValidation(BaseModel):
    table: str
    source_rows: int
    target_rows: int
    source_checksum: str
    target_checksum: str
    mismatched_ranges: list[str] = []
    row_diffs: list[RowDiff] = []
    sample_size: int = 0
    sample_diffs: list[RowDiff] = []
    reduced_precision_columns: list[str] = []
    seconds: float = 0.0

    @computed_field
    @property
    def count_ok(self) -> bool:
        return self.source_rows == self.target_rows

    @computed_field
    @property
    def checksum_ok(self) -> bool:
        return self.source_checksum == self.target_checksum

    @computed_field
    @property
    def sample_ok(self) -> bool:
        return not self.sample_diffs

    @computed_field
    @property
    def passed(self) -> bool:
        return self.count_ok and self.checksum_ok and self.sample_ok


class ValidationReport(BaseModel):
    generated_at: datetime
    tables: list[TableValidation]
    seconds: float

    @computed_field
    @property
    def passed(self) -> bool:
        return all(t.passed for t in self.tables)


# --- Queries ---------------------------------------------------------------


def _source_from(t: TableDef) -> str:
    return f"{quote_mssql(t.source_schema)}.{quote_mssql(t.source_name)}"


def _target_from(t: TableDef, schema: str) -> str:
    return f"{quote_pg(schema)}.{quote_pg(t.name)}"


def _source_select(t: TableDef) -> str:
    return ", ".join(quote_mssql(c.source_name) for c in t.columns)


def _target_select(t: TableDef) -> str:
    return ", ".join(quote_pg(c.name) for c in t.columns)


def _pk_positions(t: TableDef) -> list[int]:
    names = [c.name for c in t.columns]
    return [names.index(pk) for pk in t.primary_key]


def _hash_stream(rows: Iterable[Sequence[Any]], t: TableDef) -> tuple[_BucketHasher, list]:
    pos = _pk_positions(t)
    single_int_pk = len(pos) == 1 and t.column(t.primary_key[0]).pg_type in {
        "SMALLINT",
        "INTEGER",
        "BIGINT",
    }
    hasher = _BucketHasher(by_value=single_int_pk)
    keys = []
    for row in rows:
        pk = row[pos[0]] if len(pos) == 1 else tuple(row[p] for p in pos)
        keys.append(pk)
        hasher.add(pk, row)
    return hasher, keys


def _stream(engine: Engine, sql: str, batch_size: int) -> Iterable[Sequence[Any]]:
    with engine.connect() as conn:
        result = conn.execution_options(stream_results=True, yield_per=batch_size).execute(
            text(sql)
        )
        for part in result.partitions(batch_size):
            yield from part


def _fetch_where(
    source: Engine, target: Engine, t: TableDef, schema: str, where_src: str, where_tgt: str
) -> tuple[list[Sequence[Any]], list[Sequence[Any]]]:
    with source.connect() as conn:
        src = conn.execute(
            text(f"SELECT {_source_select(t)} FROM {_source_from(t)} WHERE {where_src}")
        ).all()
    with target.connect() as conn:
        tgt = conn.execute(
            text(f"SELECT {_target_select(t)} FROM {_target_from(t, schema)} WHERE {where_tgt}")
        ).all()
    return src, tgt


def compare_rows(
    t: TableDef, keys: Iterable[Any], src_rows: Iterable[Sequence], tgt_rows: Iterable[Sequence]
) -> list[RowDiff]:
    """Column-by-column comparison of the rows with the given primary keys."""
    pk_pos = _pk_positions(t)[0]
    src_by_key = {r[pk_pos]: r for r in src_rows}
    tgt_by_key = {r[pk_pos]: r for r in tgt_rows}
    diffs: list[RowDiff] = []
    for key in keys:
        s, g = src_by_key.get(key), tgt_by_key.get(key)
        if s is None and g is None:
            continue
        if s is None or g is None:
            diffs.append(
                RowDiff(
                    key=str(key),
                    column="<row>",
                    source="present" if s is not None else "missing",
                    target="present" if g is not None else "missing",
                )
            )
            continue
        for col, sv, gv in zip(t.columns, s, g, strict=True):
            if normalize(sv) != normalize(gv):
                diffs.append(
                    RowDiff(
                        key=str(key), column=col.name, source=normalize(sv), target=normalize(gv)
                    )
                )
    return diffs


def _pk_cols(t: TableDef) -> tuple[str, str]:
    pk = t.column(t.primary_key[0])
    return quote_mssql(pk.source_name), quote_pg(pk.name)


def _compare_sample(
    source: Engine, target: Engine, t: TableDef, schema: str, keys: list, sample_size: int
) -> tuple[int, list[RowDiff]]:
    if len(t.primary_key) != 1 or not keys:
        return 0, []
    sample = random.Random(len(keys)).sample(keys, min(sample_size, len(keys)))
    # Keys come from our own integer PK stream; int() keeps the literal list injection-safe.
    in_list = ", ".join(str(int(k)) for k in sample)
    src_pk, tgt_pk = _pk_cols(t)
    src, tgt = _fetch_where(
        source, target, t, schema, f"{src_pk} IN ({in_list})", f"{tgt_pk} IN ({in_list})"
    )
    return len(sample), compare_rows(t, sample, src, tgt)


def _drill_down(
    source: Engine, target: Engine, t: TableDef, schema: str, buckets: Iterable[int]
) -> list[RowDiff]:
    """Re-read each mismatched key range from both sides and pinpoint the differing rows."""
    src_pk, tgt_pk = _pk_cols(t)
    diffs: list[RowDiff] = []
    for b in sorted(buckets)[:5]:
        lo, hi = b * BUCKET_SIZE, (b + 1) * BUCKET_SIZE - 1
        src, tgt = _fetch_where(
            source,
            target,
            t,
            schema,
            f"{src_pk} BETWEEN {lo} AND {hi}",
            f"{tgt_pk} BETWEEN {lo} AND {hi}",
        )
        pk_pos = _pk_positions(t)[0]
        keys = sorted({r[pk_pos] for r in src} | {r[pk_pos] for r in tgt})
        diffs += compare_rows(t, keys, src, tgt)
        if len(diffs) >= MAX_REPORTED_DIFFS:
            break
    return diffs[:MAX_REPORTED_DIFFS]


def _ranges(keys: Iterable[int], by_value: bool) -> list[str]:
    unit = "pk" if by_value else "row#"
    return [
        f"{unit} {k * BUCKET_SIZE:,}..{(k + 1) * BUCKET_SIZE - 1:,}"
        for k in sorted(keys)[:MAX_REPORTED_DIFFS]
    ]


def validate_table(
    source: Engine,
    target: Engine,
    t: TableDef,
    *,
    schema: str,
    sample_size: int,
    batch_size: int,
) -> TableValidation:
    started = time.perf_counter()
    order_src = ", ".join(quote_mssql(t.column(c).source_name) for c in t.primary_key)
    order_tgt = ", ".join(quote_pg(c) for c in t.primary_key)

    src_hash, src_keys = _hash_stream(
        _stream(
            source,
            f"SELECT {_source_select(t)} FROM {_source_from(t)} ORDER BY {order_src}",
            batch_size,
        ),
        t,
    )
    tgt_hash, _ = _hash_stream(
        _stream(
            target,
            f"SELECT {_target_select(t)} FROM {_target_from(t, schema)} ORDER BY {order_tgt}",
            batch_size,
        ),
        t,
    )

    with source.connect() as conn:
        source_rows = conn.execute(text(f"SELECT COUNT_BIG(*) FROM {_source_from(t)}")).scalar()
    with target.connect() as conn:
        target_rows = conn.execute(text(f"SELECT count(*) FROM {_target_from(t, schema)}")).scalar()

    src_d, tgt_d = src_hash.digests(), tgt_hash.digests()
    bad = {k for k in src_d.keys() | tgt_d.keys() if src_d.get(k) != tgt_d.get(k)}

    n_sample, diffs = _compare_sample(source, target, t, schema, src_keys, sample_size)
    row_diffs = _drill_down(source, target, t, schema, bad) if bad and src_hash.by_value else []

    result = TableValidation(
        table=t.name,
        source_rows=source_rows or 0,
        target_rows=target_rows or 0,
        source_checksum=src_hash.table_digest(),
        target_checksum=tgt_hash.table_digest(),
        mismatched_ranges=_ranges(bad, src_hash.by_value),
        row_diffs=row_diffs,
        sample_size=n_sample,
        sample_diffs=diffs[:MAX_REPORTED_DIFFS],
        reduced_precision_columns=[f"{c.name}: {c.note}" for c in t.columns if c.note],
        seconds=round(time.perf_counter() - started, 3),
    )
    log.info(
        "validate.table",
        table=t.name,
        passed=result.passed,
        source_rows=result.source_rows,
        target_rows=result.target_rows,
        checksum_ok=result.checksum_ok,
        sample_diffs=len(diffs),
        seconds=result.seconds,
    )
    return result


def validate_all(
    source: Engine,
    target: Engine,
    tables: list[TableDef],
    *,
    schema: str,
    sample_size: int,
    batch_size: int,
) -> ValidationReport:
    started = time.perf_counter()
    results = [
        validate_table(
            source, target, t, schema=schema, sample_size=sample_size, batch_size=batch_size
        )
        for t in tables
    ]
    return ValidationReport(
        generated_at=datetime.now(UTC).replace(microsecond=0),
        tables=results,
        seconds=round(time.perf_counter() - started, 3),
    )


# --- Report ----------------------------------------------------------------


def _excerpts(source: str, target: str, width: int = 50) -> tuple[str, str]:
    """Markdown-table-safe excerpts of two values, centred on their first difference."""
    a, b = repr(source), repr(target)
    start = next(
        (i for i, (x, y) in enumerate(zip(a, b, strict=False)) if x != y), min(len(a), len(b))
    )
    lo = max(0, start - width // 2)

    def cut(s: str) -> str:
        part = ("…" if lo else "") + s[lo : lo + width] + ("…" if len(s) > lo + width else "")
        return "`" + part.replace("|", r"\|").replace("`", "'") + "`"

    return cut(a), cut(b)


def _ok(flag: bool) -> str:
    return "✅" if flag else "❌"


def render_markdown(report: ValidationReport) -> str:
    lines = [
        "# Migration validation report",
        "",
        f"- **Generated:** {report.generated_at.isoformat()}",
        f"- **Result:** {'✅ PASS' if report.passed else '❌ FAIL'}",
        f"- **Duration:** {report.seconds:.1f} s",
        "",
        "| Table | Source rows | Target rows | Count | Checksum (source) "
        "| Checksum (target) | Checksum | Sample | Result |",
        "|---|---:|---:|:-:|---|---|:-:|:-:|:-:|",
    ]
    for t in report.tables:
        lines.append(
            f"| `{t.table}` | {t.source_rows:,} | {t.target_rows:,} | {_ok(t.count_ok)} "
            f"| `{t.source_checksum[:12]}` | `{t.target_checksum[:12]}` | {_ok(t.checksum_ok)} "
            f"| {t.sample_size - len({d.key for d in t.sample_diffs})}/{t.sample_size} "
            f"| {_ok(t.passed)} |"
        )

    failed = [t for t in report.tables if not t.passed]
    if failed:
        lines += ["", "## Differences", ""]
        for t in failed:
            lines.append(f"### `{t.table}`")
            lines.append("")
            if not t.count_ok:
                lines.append(
                    f"- Row count differs by {t.target_rows - t.source_rows:+,} (target - source)."
                )
            if t.mismatched_ranges:
                lines.append("- Checksum differs in: " + ", ".join(t.mismatched_ranges))
            found = [("checksum drill-down", d) for d in t.row_diffs]
            seen = {(d.key, d.column) for d in t.row_diffs}
            found += [("sample", d) for d in t.sample_diffs if (d.key, d.column) not in seen]
            if found:
                lines += [
                    "",
                    "| Key | Column | Source | Target | Found by |",
                    "|---|---|---|---|---|",
                ]
                for how, d in found:
                    src, tgt = _excerpts(d.source, d.target)
                    lines.append(f"| {d.key} | `{d.column}` | {src} | {tgt} | {how} |")
            lines.append("")

    noted = [(t.table, c) for t in report.tables for c in t.reduced_precision_columns]
    if noted:
        lines += [
            "",
            "## Documented type conversions",
            "",
            "These columns are compared at the precision PostgreSQL can store "
            "(see `type_mapping.py`):",
            "",
        ]
        lines += [f"- `{table}.{c.split(':', 1)[0]}` —{c.split(':', 1)[1]}" for table, c in noted]

    lines += [
        "",
        "## Method",
        "",
        "1. **Row counts:** `COUNT_BIG(*)` on SQL Server vs `count(*)` on PostgreSQL.",
        "2. **Checksums:** both tables are streamed in primary-key order; every value is "
        "normalized to a canonical text form (decimals without trailing zeros, timestamps as "
        "ISO-8601 with microseconds, booleans as 0/1, UUIDs lower-case, explicit NULL marker) "
        f"and hashed with MD5 per bucket of {BUCKET_SIZE:,} primary-key values. "
        "Differing buckets are listed as key ranges.",
        "3. **Sampling:** a random sample of primary keys is fetched from both sides and "
        "compared column by column, so differences are reported with the actual values.",
        "",
    ]
    return "\n".join(lines)


def write_report(report: ValidationReport, reports_dir: str) -> Path:
    out = Path(reports_dir)
    out.mkdir(parents=True, exist_ok=True)
    path = out / "validation_report.md"
    path.write_text(render_markdown(report), encoding="utf-8", newline="\n")
    (out / "validation_report.json").write_text(
        report.model_dump_json(indent=2), encoding="utf-8", newline="\n"
    )
    return path
