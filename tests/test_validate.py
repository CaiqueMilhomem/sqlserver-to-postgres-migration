import uuid
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal

import pytest

from sql2pg.validate import (
    NULL,
    TableValidation,
    ValidationReport,
    _BucketHasher,
    normalize,
    render_markdown,
    row_fingerprint,
)


@pytest.mark.parametrize(
    ("a", "b"),
    [
        (Decimal("12.30"), Decimal("12.3")),
        (Decimal("100.00"), Decimal("100")),
        (Decimal("0.00"), Decimal("0")),
        (True, True),
        (uuid.UUID("E3236D1A-3C1B-4ACC-98E1-93311DBA1267"), "e3236d1a-3c1b-4acc-98e1-93311dba1267"),
        (
            datetime(2026, 1, 2, 3, 4, 5, 120000),
            datetime(2026, 1, 2, 4, 4, 5, 120000, tzinfo=timezone(timedelta(hours=1))),
        ),
    ],
)
def test_equivalent_values_normalize_identically(a, b):
    assert normalize(a) == normalize(b)


def test_decimal_never_uses_exponent_notation():
    assert normalize(Decimal("1E+2")) == "100"


def test_timestamps_always_carry_microseconds():
    assert normalize(datetime(2026, 1, 2, 3, 4, 5)) == "2026-01-02T03:04:05.000000"


def test_null_differs_from_empty_string_and_text_null():
    assert len({normalize(None), normalize(""), normalize("NULL")}) == 3
    assert normalize(None) == NULL


def test_bool_differs_from_text():
    assert normalize(True) == "1"
    assert normalize(date(2026, 1, 1)) == "2026-01-01"


def test_fingerprint_is_position_sensitive():
    assert row_fingerprint(["a", "b"]) != row_fingerprint(["ab", ""])
    assert row_fingerprint([None, "x"]) != row_fingerprint(["x", None])


def _hash(rows, by_value=True):
    h = _BucketHasher(by_value=by_value)
    for r in rows:
        h.add(r[0], r)
    return h


def test_bucket_hash_detects_a_single_changed_value_and_locates_it():
    rows = [(i, f"name-{i}", Decimal("1.50")) for i in range(1, 25_001)]
    changed = list(rows)
    changed[15_000] = (15_001, "name-15001", Decimal("1.51"))
    a, b = _hash(rows), _hash(changed)
    assert a.table_digest() != b.table_digest()
    bad = [k for k in a.digests() if a.digests()[k] != b.digests()[k]]
    assert bad == [1]  # pk 10,000..19,999


def test_bucket_hash_is_stable_for_equal_data():
    rows = [(i, Decimal("2.10")) for i in range(100)]
    same = [(i, Decimal("2.1")) for i in range(100)]
    assert _hash(rows).table_digest() == _hash(same).table_digest()


def test_missing_row_only_affects_its_bucket_when_bucketing_by_key():
    rows = [(i,) for i in range(30_000)]
    missing = [r for r in rows if r[0] != 5]
    a, b = _hash(rows), _hash(missing)
    assert a.digests()[1] == b.digests()[1]
    assert a.digests()[0] != b.digests()[0]


def test_markdown_report_shows_pass_and_failure_details():
    ok = TableValidation(
        table="customers",
        source_rows=10,
        target_rows=10,
        source_checksum="a" * 32,
        target_checksum="a" * 32,
        sample_size=5,
    )
    bad = TableValidation(
        table="orders",
        source_rows=10,
        target_rows=9,
        source_checksum="a" * 32,
        target_checksum="b" * 32,
        mismatched_ranges=["pk 0..9,999"],
    )
    md = render_markdown(
        ValidationReport(generated_at=datetime.now(UTC), tables=[ok, bad], seconds=1.0)
    )
    assert "❌ FAIL" in md
    assert "| `customers` | 10 | 10 | ✅" in md
    assert "Row count differs by -1" in md
    assert "pk 0..9,999" in md
