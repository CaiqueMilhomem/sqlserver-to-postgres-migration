import pytest

from sql2pg.type_mapping import (
    SourceType,
    UnsupportedTypeError,
    map_default,
    map_type,
)


def pg(data_type: str, **kw) -> str:
    return map_type(SourceType(data_type=data_type, **kw)).pg_type


@pytest.mark.parametrize(
    ("src", "expected"),
    [
        ("bigint", "BIGINT"),
        ("int", "INTEGER"),
        ("smallint", "SMALLINT"),
        ("tinyint", "SMALLINT"),
        ("bit", "BOOLEAN"),
        ("uniqueidentifier", "UUID"),
        ("date", "DATE"),
        ("ntext", "TEXT"),
        ("varbinary", "BYTEA"),
        ("xml", "XML"),
        ("smalldatetime", "TIMESTAMP(0)"),
        ("money", "NUMERIC(19,4)"),
        ("smallmoney", "NUMERIC(10,4)"),
        ("real", "REAL"),
    ],
)
def test_simple_types(src, expected):
    assert pg(src) == expected


def test_type_name_is_case_insensitive():
    assert pg("UNIQUEIDENTIFIER") == "UUID"


def test_decimal_keeps_precision_and_scale():
    assert pg("decimal", numeric_precision=12, numeric_scale=2) == "NUMERIC(12,2)"
    assert pg("numeric", numeric_precision=5, numeric_scale=4) == "NUMERIC(5,4)"


def test_decimal_defaults_match_sql_server():
    assert pg("decimal") == "NUMERIC(18,0)"


@pytest.mark.parametrize(("precision", "expected"), [(24, "REAL"), (53, "DOUBLE PRECISION")])
def test_float_by_precision(precision, expected):
    assert pg("float", numeric_precision=precision) == expected


@pytest.mark.parametrize(
    ("src", "length", "expected"),
    [
        ("nvarchar", 100, "VARCHAR(100)"),
        ("varchar", 32, "VARCHAR(32)"),
        ("nchar", 10, "CHAR(10)"),
        ("char", 2, "CHAR(2)"),
        ("nvarchar", -1, "TEXT"),
        ("varchar", -1, "TEXT"),
    ],
)
def test_character_types(src, length, expected):
    assert pg(src, char_max_length=length) == expected


def test_datetime2_7_is_truncated_to_microseconds_and_flagged_lossy():
    m = map_type(SourceType(data_type="datetime2", datetime_precision=7))
    assert m.pg_type == "TIMESTAMP(6)"
    assert m.lossy
    assert m.note


def test_datetime2_3_is_lossless():
    m = map_type(SourceType(data_type="datetime2", datetime_precision=3))
    assert m.pg_type == "TIMESTAMP(3)"
    assert not m.lossy


def test_datetime_maps_to_millisecond_timestamp():
    assert pg("datetime", datetime_precision=3) == "TIMESTAMP(3)"


def test_datetimeoffset_maps_to_timestamptz_and_warns_about_offset():
    m = map_type(SourceType(data_type="datetimeoffset", datetime_precision=7))
    assert m.pg_type == "TIMESTAMPTZ(6)"
    assert m.lossy
    assert "UTC" in (m.note or "")


def test_time_precision_is_capped():
    assert pg("time", datetime_precision=7) == "TIME(6)"


def test_sql_server_timestamp_is_rowversion_not_datetime():
    assert pg("timestamp") == "BYTEA"


@pytest.mark.parametrize("src", ["sql_variant", "hierarchyid", "geography", "made_up_type"])
def test_unsupported_types_raise(src):
    with pytest.raises(UnsupportedTypeError):
        map_type(SourceType(data_type=src))


@pytest.mark.parametrize(
    ("expr", "pg_type", "expected"),
    [
        (None, "INTEGER", None),
        ("((0))", "INTEGER", "0"),
        ("((1))", "BOOLEAN", "TRUE"),
        ("((0))", "BOOLEAN", "FALSE"),
        ("((1.50))", "NUMERIC(12,2)", "1.50"),
        ("(getdate())", "TIMESTAMP(3)", "LOCALTIMESTAMP"),
        ("(sysutcdatetime())", "TIMESTAMP(6)", "(now() AT TIME ZONE 'utc')"),
        ("(newid())", "UUID", "gen_random_uuid()"),
        ("(N'pending')", "VARCHAR(20)", "'pending'"),
        ("([dbo].[fn_custom]())", "INTEGER", None),
    ],
)
def test_map_default(expr, pg_type, expected):
    assert map_default(expr, pg_type) == expected
