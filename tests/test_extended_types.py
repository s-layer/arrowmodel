"""
Tests for the extended Arrow types.

Float16, Decimal32/64/128/256, Date64, Time32/Time64, Binary, LargeBinary,
FixedSizeBinary, Utf8View, BinaryView, intervals, FixedSizeList, Map,
run-end encoded and union columns.
"""

from __future__ import annotations

import datetime
import decimal
from typing import Any, cast

import pyarrow as pa
import pytest
from pydantic import BaseModel, ConfigDict, Field, create_model

from arrowmodel import ArrowModelConverter

# ---------------------------------------------------------------------------
# Pydantic models for extended types
# ---------------------------------------------------------------------------


class Float16Model(BaseModel):
    val: float | None = None


class DecimalModel(BaseModel):
    amount: decimal.Decimal | None = None


class Decimal256Model(BaseModel):
    big_amount: decimal.Decimal | None = None


class DateTimeModel(BaseModel):
    ts: datetime.datetime | None = None


class TimeModel(BaseModel):
    t: datetime.time | None = None


class BinaryModel(BaseModel):
    data: bytes | None = None


class FixedBinaryModel(BaseModel):
    hash: bytes | None = None


class NameModel(BaseModel):
    name: str | None = None


# ---------------------------------------------------------------------------
# Float16 tests
# ---------------------------------------------------------------------------


class TestFloat16:
    def test_float16_value(self, float16_batch: pa.RecordBatch) -> None:
        converter = ArrowModelConverter(Float16Model)
        results = converter.convert(float16_batch)
        assert len(results) == 3
        assert isinstance(results[0].val, float)
        assert results[0].val == pytest.approx(1.5, abs=0.01)
        assert isinstance(results[2].val, float)
        assert results[2].val == pytest.approx(-2.5, abs=0.01)

    def test_float16_null(self, float16_batch: pa.RecordBatch) -> None:
        converter = ArrowModelConverter(Float16Model)
        results = converter.convert(float16_batch)
        assert results[1].val is None


# ---------------------------------------------------------------------------
# Decimal tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("validate", [False, True])
@pytest.mark.parametrize(
    "dtype", [pa.decimal32(5, -2), pa.decimal64(5, -2), pa.decimal128(5, -2), pa.decimal256(5, -2)]
)
def test_negative_decimal_scale(dtype: pa.DataType, validate: bool) -> None:
    """Decimal equality alone misses a change from 1E+2 to 100."""
    values = [decimal.Decimal(s) for s in ("1E+2", "-120E+2", "0E+2")]
    batch = pa.record_batch({"amount": pa.array(values, type=dtype)})
    models = ArrowModelConverter(DecimalModel, validate=validate).convert(batch)
    for model, row in zip(models, batch.to_pylist(), strict=True):
        assert model.amount is not None
        assert model.amount.as_tuple() == row["amount"].as_tuple()


@pytest.mark.parametrize("annotation", [int, int | None, bool, list[int]])
@pytest.mark.parametrize(
    "dtype", [pa.decimal32(5, -2), pa.decimal64(5, -2), pa.decimal128(5, -2), pa.decimal256(5, -2)]
)
def test_negative_decimal_scale_coercion(dtype: pa.DataType, annotation: Any) -> None:
    """An exponent in the JSON string would break int and bool coercion."""
    model = create_model("Row", value=(annotation, ...))
    zero = decimal.Decimal("0E+2")
    amount = decimal.Decimal("-12E+2")
    if annotation == list[int]:
        column = pa.array([[amount, zero]], type=pa.list_(dtype))
    elif annotation is bool:
        column = pa.array([zero], type=dtype)
    else:
        column = pa.array([amount] if annotation is int else [amount, None], type=dtype)
    batch = pa.record_batch({"value": column})
    expected = [model.model_validate(row) for row in batch.to_pylist()]
    assert ArrowModelConverter(model, validate=True).convert(batch) == expected


def test_negative_decimal_scale_mixed_fields() -> None:
    """Resolve each field independently, including aliases and nested fields."""

    class Item(BaseModel):
        amount: decimal.Decimal = Field(validation_alias="price")
        count: int

    class Row(BaseModel):
        items: list[Item]
        total: decimal.Decimal
        quantity: int = Field(validation_alias="qty")

    dtype = pa.decimal128(5, -2)
    item = pa.struct([("price", dtype), ("count", dtype)])
    price = decimal.Decimal("120E+2")
    count = decimal.Decimal("3E+2")
    batch = pa.record_batch(
        {
            "items": pa.array([[{"price": price, "count": count}]], type=pa.list_(item)),
            "total": pa.array([price], type=dtype),
            "qty": pa.array([count], type=dtype),
        }
    )
    expected = Row.model_validate(batch.to_pylist()[0])
    actual = ArrowModelConverter(Row, validate=True).convert(batch)[0]
    assert actual.model_dump_json() == expected.model_dump_json()


def test_negative_decimal_scale_shared_alias() -> None:
    """A shared JSON value must still be readable by the integer field."""

    class Row(BaseModel):
        amount: decimal.Decimal = Field(validation_alias="value")
        count: int = Field(validation_alias="value")

    batch = pa.record_batch({"value": pa.array([decimal.Decimal("1E+2")], pa.decimal128(5, -2))})
    actual = ArrowModelConverter(Row, validate=True).convert(batch)[0]
    assert actual.count == 100
    assert actual.amount == decimal.Decimal("100")


def test_negative_decimal_scale_nested_alias() -> None:
    """Nested model aliases are already resolved by Pydantic."""

    class Item(BaseModel):
        model_config = ConfigDict(alias_generator=str.upper)
        count: int

    class Row(BaseModel):
        item: Item

    dtype = pa.struct([("COUNT", pa.decimal128(5, -2))])
    batch = pa.record_batch({"item": pa.array([{"COUNT": decimal.Decimal("2E+2")}], dtype)})
    actual = ArrowModelConverter(Row, validate=True).convert(batch)[0]
    assert actual.item.count == 200


def test_negative_decimal_scale_map() -> None:
    """Map keys and values may need different decimal formats."""

    class Row(BaseModel):
        pairs: list[tuple[int, decimal.Decimal]]

    dtype = pa.decimal128(5, -2)
    pairs = [(decimal.Decimal("1E+2"), decimal.Decimal("-3E+2"))]
    batch = pa.record_batch({"pairs": pa.array([pairs], type=pa.map_(dtype, dtype))})
    expected = Row.model_validate(batch.to_pylist()[0])
    actual = ArrowModelConverter(Row, validate=True).convert(batch)[0]
    assert actual.model_dump_json() == expected.model_dump_json()


class TestDecimal128:
    def test_decimal128_value(self, decimal128_batch: pa.RecordBatch) -> None:
        converter = ArrowModelConverter(DecimalModel)
        results = converter.convert(decimal128_batch)
        assert len(results) == 3
        assert isinstance(results[0].amount, decimal.Decimal)
        assert results[0].amount == decimal.Decimal("12345.6789")
        assert results[2].amount == decimal.Decimal("-99999.9999")

    def test_decimal128_null(self, decimal128_batch: pa.RecordBatch) -> None:
        converter = ArrowModelConverter(DecimalModel)
        results = converter.convert(decimal128_batch)
        assert results[1].amount is None

    def test_decimal128_precision(self) -> None:
        """Verify full 38-digit precision is preserved (no float truncation)."""
        val = decimal.Decimal("12345678901234567890.123456789012345678")
        batch = pa.record_batch(
            {
                "amount": pa.array([val], type=pa.decimal128(38, 18)),
            }
        )
        converter = ArrowModelConverter(DecimalModel)
        results = converter.convert(batch)
        assert results[0].amount == val


# ---------------------------------------------------------------------------
# Decimal256 tests
# ---------------------------------------------------------------------------


class TestDecimal256:
    def test_decimal256_value(self, decimal256_batch: pa.RecordBatch) -> None:
        converter = ArrowModelConverter(Decimal256Model)
        results = converter.convert(decimal256_batch)
        assert len(results) == 2
        assert isinstance(results[0].big_amount, decimal.Decimal)
        assert results[0].big_amount == decimal.Decimal("123456789012345678901234567890.12345678")

    def test_decimal256_null(self, decimal256_batch: pa.RecordBatch) -> None:
        converter = ArrowModelConverter(Decimal256Model)
        results = converter.convert(decimal256_batch)
        assert results[1].big_amount is None


# ---------------------------------------------------------------------------
# Decimal32 tests
# ---------------------------------------------------------------------------


class TestDecimal32:
    def test_decimal32_value(self, decimal32_batch: pa.RecordBatch) -> None:
        converter = ArrowModelConverter(DecimalModel)
        results = converter.convert(decimal32_batch)
        assert len(results) == 3
        assert isinstance(results[0].amount, decimal.Decimal)
        assert results[0].amount == decimal.Decimal("123.45")
        assert results[2].amount == decimal.Decimal("-999.99")

    def test_decimal32_null(self, decimal32_batch: pa.RecordBatch) -> None:
        converter = ArrowModelConverter(DecimalModel)
        results = converter.convert(decimal32_batch)
        assert results[1].amount is None

    def test_decimal32_precision(self) -> None:
        """Verify full precision is preserved (no float truncation)."""
        val = decimal.Decimal("99999.99")
        batch = pa.record_batch(
            {
                "amount": pa.array([val], type=pa.decimal32(7, 2)),
            }
        )
        converter = ArrowModelConverter(DecimalModel)
        results = converter.convert(batch)
        assert results[0].amount == val


# ---------------------------------------------------------------------------
# Decimal64 tests
# ---------------------------------------------------------------------------


class TestDecimal64:
    def test_decimal64_value(self, decimal64_batch: pa.RecordBatch) -> None:
        converter = ArrowModelConverter(DecimalModel)
        results = converter.convert(decimal64_batch)
        assert len(results) == 3
        assert isinstance(results[0].amount, decimal.Decimal)
        assert results[0].amount == decimal.Decimal("1234567.89")
        assert results[2].amount == decimal.Decimal("-9999999.99")

    def test_decimal64_null(self, decimal64_batch: pa.RecordBatch) -> None:
        converter = ArrowModelConverter(DecimalModel)
        results = converter.convert(decimal64_batch)
        assert results[1].amount is None


# ---------------------------------------------------------------------------
# Date64 tests
# ---------------------------------------------------------------------------


class TestDate64:
    def test_date64_to_datetime(self, date64_batch: pa.RecordBatch) -> None:
        """Date64 should produce datetime.datetime (not datetime.date)."""
        converter = ArrowModelConverter(DateTimeModel)
        results = converter.convert(date64_batch)
        assert len(results) == 3
        assert isinstance(results[0].ts, datetime.datetime)
        # Not just a date -- has time component
        assert not isinstance(results[0].ts, datetime.date) or isinstance(
            results[0].ts, datetime.datetime
        )
        # 1705312200000 ms since epoch = 2024-01-15 09:50:00 UTC
        assert results[0].ts == datetime.datetime(2024, 1, 15, 9, 50, 0)

    def test_date64_null(self, date64_batch: pa.RecordBatch) -> None:
        converter = ArrowModelConverter(DateTimeModel)
        results = converter.convert(date64_batch)
        assert results[1].ts is None

    def test_date64_epoch_zero(self, date64_batch: pa.RecordBatch) -> None:
        converter = ArrowModelConverter(DateTimeModel)
        results = converter.convert(date64_batch)
        assert results[2].ts == datetime.datetime(1970, 1, 1, 0, 0, 0)


# ---------------------------------------------------------------------------
# Time32 tests
# ---------------------------------------------------------------------------


class TestTime32:
    def test_time32_second(self, time32_second_batch: pa.RecordBatch) -> None:
        converter = ArrowModelConverter(TimeModel)
        results = converter.convert(time32_second_batch)
        assert results[0].t == datetime.time(10, 30, 0)
        assert results[2].t == datetime.time(0, 0, 0)

    def test_time32_millisecond(self, time32_ms_batch: pa.RecordBatch) -> None:
        converter = ArrowModelConverter(TimeModel)
        results = converter.convert(time32_ms_batch)
        assert results[0].t == datetime.time(10, 30, 0, 500000)
        assert results[2].t == datetime.time(0, 0, 0)

    def test_time32_null(self, time32_second_batch: pa.RecordBatch) -> None:
        converter = ArrowModelConverter(TimeModel)
        results = converter.convert(time32_second_batch)
        assert results[1].t is None


# ---------------------------------------------------------------------------
# Time64 tests
# ---------------------------------------------------------------------------


class TestTime64:
    def test_time64_microsecond(self, time64_us_batch: pa.RecordBatch) -> None:
        converter = ArrowModelConverter(TimeModel)
        results = converter.convert(time64_us_batch)
        assert results[0].t == datetime.time(10, 30, 0, 500123)
        assert results[2].t == datetime.time(0, 0, 0)

    def test_time64_nanosecond_truncation(self, time64_ns_batch: pa.RecordBatch) -> None:
        """Time64(ns) should truncate nanoseconds to microseconds."""
        converter = ArrowModelConverter(TimeModel)
        results = converter.convert(time64_ns_batch)
        # 37800500123456 ns -> 37800500123 us (truncate, not round)
        # = 10:30:00.500123
        assert results[0].t == datetime.time(10, 30, 0, 500123)
        assert results[2].t == datetime.time(0, 0, 0)

    def test_time64_null(self, time64_us_batch: pa.RecordBatch) -> None:
        converter = ArrowModelConverter(TimeModel)
        results = converter.convert(time64_us_batch)
        assert results[1].t is None


# ---------------------------------------------------------------------------
# Out-of-range temporal values
# ---------------------------------------------------------------------------


_I64_MAX = 2**63 - 1

# Each storage value is outside what Python (or chrono) can represent for the type.
_OUT_OF_RANGE: dict[str, tuple[pa.Array[Any], Any]] = {
    "timestamp": (pa.array([_I64_MAX], pa.int64()).view(pa.timestamp("s")), datetime.datetime),
    "timestamp_tz": (
        pa.array([_I64_MAX], pa.int64()).view(pa.timestamp("s", tz="Europe/Paris")),
        datetime.datetime,
    ),
    "timestamp_utc": (
        pa.array([_I64_MAX], pa.int64()).view(pa.timestamp("s", tz="UTC")),
        datetime.datetime,
    ),
    "date32": (pa.array([2**31 - 1], pa.int32()).view(pa.date32()), datetime.date),
    "date64": (pa.array([_I64_MAX], pa.int64()).view(pa.date64()), datetime.datetime),
    "duration": (pa.array([_I64_MAX], pa.int64()).view(pa.duration("s")), datetime.timedelta),
    "time32_s_past_midnight": (
        pa.array([1_000_000], pa.int32()).view(pa.time32("s")),
        datetime.time,
    ),
    "time32_ms_negative": (pa.array([-1], pa.int32()).view(pa.time32("ms")), datetime.time),
    "time64_us_24h": (
        pa.array([86_400_000_000], pa.int64()).view(pa.time64("us")),
        datetime.time,
    ),
    "time64_ns_past_midnight": (
        pa.array([1_000_000 * 10**9], pa.int64()).view(pa.time64("ns")),
        datetime.time,
    ),
}


class TestOutOfRangeTemporal:
    """A non-null temporal value that can't be represented raises; it never becomes None."""

    @pytest.mark.parametrize("validate", [False, True])
    @pytest.mark.parametrize("case", list(_OUT_OF_RANGE))
    def test_raises(self, case: str, validate: bool) -> None:
        array, annotation = _OUT_OF_RANGE[case]

        class Model(BaseModel):
            value: annotation | None  # ty: ignore[invalid-type-form] -- pydantic reads it at run time

        batch = pa.record_batch({"value": array})
        with pytest.raises(ValueError, match="out of range"):
            ArrowModelConverter(Model, validate=validate).convert(batch)


# Values chrono holds but Python's timedelta / datetime cannot.
_PAST_PYTHON_RANGE = {
    "duration_s_past_timedelta": (
        pa.array([10**14], pa.int64()).view(pa.duration("s")),
        datetime.timedelta,
    ),
    "aware_timestamp_year_20000": (
        pa.array([570_000_000_000], pa.int64()).view(pa.timestamp("s", tz="UTC")),
        datetime.datetime,
    ),
}


class TestPastPythonRangeTemporal:
    """A value inside chrono's range but outside Python's raises ValueError on both paths."""

    @pytest.mark.parametrize("validate", [False, True])
    @pytest.mark.parametrize("case", list(_PAST_PYTHON_RANGE))
    def test_raises_value_error(self, case: str, validate: bool) -> None:
        array, annotation = _PAST_PYTHON_RANGE[case]

        class Model(BaseModel):
            value: annotation | None  # ty: ignore[invalid-type-form] -- pydantic reads it at run time

        batch = pa.record_batch({"value": array})
        # The validated path raises Pydantic's ValidationError, a ValueError.
        with pytest.raises(ValueError):  # noqa: PT011
            ArrowModelConverter(Model, validate=validate).convert(batch)

    def test_local_time_past_9999_fast_path(self) -> None:
        """
        An instant whose local time is past year 9999 raises ValueError on the fast path.

        The UTC instant fits Python's datetime; ``astimezone`` overflows. The validated
        path sends such an instant as UTC instead (see ``test_convert.py``).
        """
        instant = datetime.datetime(9999, 12, 31, 23, 0, tzinfo=datetime.UTC)
        batch = pa.record_batch(
            {"value": pa.array([instant], type=pa.timestamp("us", tz="Asia/Kolkata"))}
        )

        class Model(BaseModel):
            value: datetime.datetime | None

        with pytest.raises(ValueError, match="out of range"):
            ArrowModelConverter(Model).convert(batch)


# ---------------------------------------------------------------------------
# Binary tests
# ---------------------------------------------------------------------------


class TestBinary:
    def test_binary_value(self, binary_batch: pa.RecordBatch) -> None:
        converter = ArrowModelConverter(BinaryModel)
        results = converter.convert(binary_batch)
        assert isinstance(results[0].data, bytes)
        assert results[0].data == b"\x00\x01\x02"
        assert results[2].data == b"\xff"

    def test_binary_null(self, binary_batch: pa.RecordBatch) -> None:
        converter = ArrowModelConverter(BinaryModel)
        results = converter.convert(binary_batch)
        assert results[1].data is None

    def test_large_binary_value(self, large_binary_batch: pa.RecordBatch) -> None:
        converter = ArrowModelConverter(BinaryModel)
        results = converter.convert(large_binary_batch)
        assert isinstance(results[0].data, bytes)
        assert results[0].data == b"hello"
        assert results[2].data == b"world"


# ---------------------------------------------------------------------------
# FixedSizeBinary tests
# ---------------------------------------------------------------------------


class TestFixedSizeBinary:
    def test_fixed_size_binary_value(self, fixed_size_binary_batch: pa.RecordBatch) -> None:
        converter = ArrowModelConverter(FixedBinaryModel)
        results = converter.convert(fixed_size_binary_batch)
        assert isinstance(results[0].hash, bytes)
        assert results[0].hash == b"\x01\x02\x03\x04"
        assert len(results[0].hash) == 4
        assert results[2].hash == b"\xaa\xbb\xcc\xdd"

    def test_fixed_size_binary_null(self, fixed_size_binary_batch: pa.RecordBatch) -> None:
        converter = ArrowModelConverter(FixedBinaryModel)
        results = converter.convert(fixed_size_binary_batch)
        assert results[1].hash is None


# ---------------------------------------------------------------------------
# Utf8View tests
# ---------------------------------------------------------------------------


class TestUtf8View:
    def test_utf8view_value(self, utf8view_batch: pa.RecordBatch) -> None:
        converter = ArrowModelConverter(NameModel)
        results = converter.convert(utf8view_batch)
        assert isinstance(results[0].name, str)
        assert results[0].name == "hello_world_test"
        assert results[2].name == "world_hello_test"

    def test_utf8view_null(self, utf8view_batch: pa.RecordBatch) -> None:
        converter = ArrowModelConverter(NameModel)
        results = converter.convert(utf8view_batch)
        assert results[1].name is None


# ---------------------------------------------------------------------------
# BinaryView tests
# ---------------------------------------------------------------------------


class TestBinaryView:
    def test_binaryview_value(self, binaryview_batch: pa.RecordBatch) -> None:
        converter = ArrowModelConverter(BinaryModel)
        results = converter.convert(binaryview_batch)
        assert isinstance(results[0].data, bytes)
        assert results[0].data == b"abc_data_padding!"
        assert results[2].data == b"xyz_data_padding!"

    def test_binaryview_null(self, binaryview_batch: pa.RecordBatch) -> None:
        converter = ArrowModelConverter(BinaryModel)
        results = converter.convert(binaryview_batch)
        assert results[1].data is None


# ---------------------------------------------------------------------------
# Models for interval, container, and union types
# ---------------------------------------------------------------------------


class IntervalModel(BaseModel):
    interval: tuple[int, int, int] | None = None


class FixedSizeListModel(BaseModel):
    values: list[int] | None = None


class MapModel(BaseModel):
    kv: list[tuple[str, int]] | None = None


class UnionIntStrModel(BaseModel):
    val: int | str | None = None


# ---------------------------------------------------------------------------
# Interval tests
# ---------------------------------------------------------------------------


class TestInterval:
    def test_interval_month_day_nano_value(self, interval_mdn_batch: pa.RecordBatch) -> None:
        converter = ArrowModelConverter(IntervalModel)
        results = converter.convert(interval_mdn_batch)
        assert len(results) == 3
        assert results[0].interval == (1, 2, 3000000000)

    def test_interval_null(self, interval_mdn_batch: pa.RecordBatch) -> None:
        converter = ArrowModelConverter(IntervalModel)
        results = converter.convert(interval_mdn_batch)
        assert results[1].interval is None

    def test_interval_zeros(self, interval_mdn_batch: pa.RecordBatch) -> None:
        converter = ArrowModelConverter(IntervalModel)
        results = converter.convert(interval_mdn_batch)
        assert results[2].interval == (0, 0, 0)


# ---------------------------------------------------------------------------
# IntervalYearMonth tests
# ---------------------------------------------------------------------------


class TestIntervalYearMonth:
    def test_interval_year_month_value(self, interval_ym_batch: pa.RecordBatch) -> None:
        converter = ArrowModelConverter(IntervalModel)
        results = converter.convert(interval_ym_batch)
        assert len(results) == 3
        # 14 months, 0 days, 0 nanos
        assert results[0].interval == (14, 0, 0)

    def test_interval_year_month_null(self, interval_ym_batch: pa.RecordBatch) -> None:
        converter = ArrowModelConverter(IntervalModel)
        results = converter.convert(interval_ym_batch)
        assert results[1].interval is None

    def test_interval_year_month_zero(self, interval_ym_batch: pa.RecordBatch) -> None:
        converter = ArrowModelConverter(IntervalModel)
        results = converter.convert(interval_ym_batch)
        assert results[2].interval == (0, 0, 0)


# ---------------------------------------------------------------------------
# IntervalDayTime tests
# ---------------------------------------------------------------------------


class TestIntervalDayTime:
    def test_interval_day_time_value(self, interval_dt_batch: pa.RecordBatch) -> None:
        converter = ArrowModelConverter(IntervalModel)
        results = converter.convert(interval_dt_batch)
        assert len(results) == 3
        # 0 months, 5 days, 3600000 ms * 1_000_000 = 3_600_000_000_000 nanos
        assert results[0].interval == (0, 5, 3_600_000_000_000)

    def test_interval_day_time_null(self, interval_dt_batch: pa.RecordBatch) -> None:
        converter = ArrowModelConverter(IntervalModel)
        results = converter.convert(interval_dt_batch)
        assert results[1].interval is None

    def test_interval_day_time_zero(self, interval_dt_batch: pa.RecordBatch) -> None:
        converter = ArrowModelConverter(IntervalModel)
        results = converter.convert(interval_dt_batch)
        assert results[2].interval == (0, 0, 0)


# ---------------------------------------------------------------------------
# FixedSizeList tests
# ---------------------------------------------------------------------------


class TestFixedSizeList:
    def test_fixed_size_list_value(self, fixed_size_list_batch: pa.RecordBatch) -> None:
        converter = ArrowModelConverter(FixedSizeListModel)
        results = converter.convert(fixed_size_list_batch)
        assert len(results) == 3
        assert results[0].values == [1, 2, 3]

    def test_fixed_size_list_null(self, fixed_size_list_batch: pa.RecordBatch) -> None:
        converter = ArrowModelConverter(FixedSizeListModel)
        results = converter.convert(fixed_size_list_batch)
        assert results[1].values is None

    def test_fixed_size_list_all_elements(self, fixed_size_list_batch: pa.RecordBatch) -> None:
        converter = ArrowModelConverter(FixedSizeListModel)
        results = converter.convert(fixed_size_list_batch)
        assert results[2].values == [4, 5, 6]


# ---------------------------------------------------------------------------
# Map tests
# ---------------------------------------------------------------------------


class TestMap:
    def test_map_value(self, map_batch: pa.RecordBatch) -> None:
        converter = ArrowModelConverter(MapModel)
        results = converter.convert(map_batch)
        assert len(results) == 3
        assert results[0].kv == [("a", 1), ("b", 2)]

    def test_map_null(self, map_batch: pa.RecordBatch) -> None:
        converter = ArrowModelConverter(MapModel)
        results = converter.convert(map_batch)
        assert results[1].kv is None

    def test_map_single_entry(self, map_batch: pa.RecordBatch) -> None:
        converter = ArrowModelConverter(MapModel)
        results = converter.convert(map_batch)
        assert results[2].kv == [("c", 3)]

    @pytest.mark.parametrize("validate", [False, True])
    def test_map_dict_annotation_raises(self, map_batch: pa.RecordBatch, validate: bool) -> None:
        """
        A dict/Mapping-typed field over a Map column raises an actionable error.

        Map columns materialise as list[tuple[K, V]], not dict, so a dict
        annotation is rejected at convert() time on both paths (rather than
        silently producing a mistyped list or a generic Pydantic error).
        """

        class DictMapModel(BaseModel):
            kv: dict[str, int] | None = None

        converter = ArrowModelConverter(DictMapModel, validate=validate)
        with pytest.raises(TypeError, match="list of \\(key, value\\) pairs"):
            converter.convert(map_batch)

    def test_map_columns_detected_from_the_arrow_schema(self) -> None:
        """
        The Map guard reads column types from the Arrow C schema, not pyarrow.

        It replaced a best-effort ``pa.types.is_map`` check that silently
        returned False for non-pyarrow producers; ``arrow_schema_fields`` flags
        exactly the top-level Map columns, whatever exported the schema.
        """
        from arrowmodel import _core

        schema = pa.schema(
            [
                ("m", pa.map_(pa.string(), pa.int64())),
                ("l", pa.list_(pa.struct([("key", pa.string()), ("value", pa.int64())]))),
                ("s", pa.struct([("inner", pa.map_(pa.string(), pa.int64()))])),
                ("i", pa.int64()),
            ]
        )
        assert _core.arrow_schema_fields(schema) == [
            ("m", True),
            ("l", False),
            ("s", False),
            ("i", False),
        ]


# ---------------------------------------------------------------------------
# RunEndEncoded tests
# ---------------------------------------------------------------------------


class TestRunEndEncoded:
    def test_ree_string_values(self, ree_batch: pa.RecordBatch) -> None:
        """REE is transparently unpacked, converter sees regular string column."""
        converter = ArrowModelConverter(NameModel)
        results = converter.convert(ree_batch)
        assert len(results) == 5
        assert results[0].name == "aaa"
        assert results[1].name == "aaa"
        assert results[2].name == "bbb"
        assert results[3].name == "bbb"
        assert results[4].name == "ccc"

    def test_ree_table_values(self, ree_batch: pa.RecordBatch) -> None:
        """REE columns in a Table input are unpacked too."""
        table = pa.Table.from_batches([ree_batch])
        converter = ArrowModelConverter(NameModel)
        results = converter.convert(table)
        assert len(results) == 5
        assert results[0].name == "aaa"
        assert results[2].name == "bbb"
        assert results[4].name == "ccc"

    @pytest.mark.parametrize("validate", [False, True])
    def test_ree_inside_a_list(self, validate: bool) -> None:
        """REE list items are unpacked like a top-level REE column."""

        class ListModel(BaseModel):
            x: list[str | None] | None = None

        ree = cast(
            "pa.Array[Any]",
            pa.RunEndEncodedArray.from_arrays(
                pa.array([2, 4], type=pa.int64()), pa.array(["a", "b"])
            ),
        )
        table = pa.table({"x": pa.ListArray.from_arrays([0, 1, 4], ree)})
        results = ArrowModelConverter(ListModel, validate=validate).convert(table)
        assert [r.x for r in results] == [["a"], ["a", "b", "b"]]


# ---------------------------------------------------------------------------
# Union tests
# ---------------------------------------------------------------------------


class TestUnion:
    def test_sparse_union_int_variant(self, sparse_union_batch: pa.RecordBatch) -> None:
        converter = ArrowModelConverter(UnionIntStrModel)
        results = converter.convert(sparse_union_batch)
        assert results[0].val == 1

    def test_sparse_union_str_variant(self, sparse_union_batch: pa.RecordBatch) -> None:
        converter = ArrowModelConverter(UnionIntStrModel)
        results = converter.convert(sparse_union_batch)
        assert results[1].val == "hello"

    def test_sparse_union_second_int(self, sparse_union_batch: pa.RecordBatch) -> None:
        converter = ArrowModelConverter(UnionIntStrModel)
        results = converter.convert(sparse_union_batch)
        assert results[2].val == 2

    def test_dense_union_int_variant(self, dense_union_batch: pa.RecordBatch) -> None:
        converter = ArrowModelConverter(UnionIntStrModel)
        results = converter.convert(dense_union_batch)
        assert results[0].val == 1
        assert results[2].val == 2

    def test_dense_union_str_variant(self, dense_union_batch: pa.RecordBatch) -> None:
        converter = ArrowModelConverter(UnionIntStrModel)
        results = converter.convert(dense_union_batch)
        assert results[1].val == "hello"


# ---------------------------------------------------------------------------
# Validated path: interval, container, and union types
# ---------------------------------------------------------------------------


class TestValidatedContainerTypes:
    def test_interval_validated(self, interval_mdn_batch: pa.RecordBatch) -> None:
        converter = ArrowModelConverter(IntervalModel, validate=True)
        results = converter.convert(interval_mdn_batch)
        assert results[0].interval == (1, 2, 3000000000)
        assert results[1].interval is None

    def test_fixed_size_list_validated(self, fixed_size_list_batch: pa.RecordBatch) -> None:
        converter = ArrowModelConverter(FixedSizeListModel, validate=True)
        results = converter.convert(fixed_size_list_batch)
        assert results[0].values == [1, 2, 3]
        assert results[1].values is None

    def test_map_validated(self, map_batch: pa.RecordBatch) -> None:
        converter = ArrowModelConverter(MapModel, validate=True)
        results = converter.convert(map_batch)
        assert results[0].kv == [("a", 1), ("b", 2)]
        assert results[1].kv is None

    def test_ree_validated(self, ree_batch: pa.RecordBatch) -> None:
        converter = ArrowModelConverter(NameModel, validate=True)
        results = converter.convert(ree_batch)
        assert len(results) == 5
        assert results[0].name == "aaa"
        assert results[2].name == "bbb"
        assert results[4].name == "ccc"

    def test_sparse_union_validated(self, sparse_union_batch: pa.RecordBatch) -> None:
        converter = ArrowModelConverter(UnionIntStrModel, validate=True)
        results = converter.convert(sparse_union_batch)
        assert results[0].val == 1
        assert results[1].val == "hello"
        assert results[2].val == 2

    def test_dense_union_validated(self, dense_union_batch: pa.RecordBatch) -> None:
        converter = ArrowModelConverter(UnionIntStrModel, validate=True)
        results = converter.convert(dense_union_batch)
        assert results[0].val == 1
        assert results[1].val == "hello"
        assert results[2].val == 2


# ---------------------------------------------------------------------------
# Validated path: extended scalar types
# ---------------------------------------------------------------------------


class TestValidatedScalarTypes:
    def test_float16_validated(self, float16_batch: pa.RecordBatch) -> None:
        converter = ArrowModelConverter(Float16Model, validate=True)
        results = converter.convert(float16_batch)
        assert results[0].val == pytest.approx(1.5, abs=0.01)
        assert results[1].val is None

    def test_decimal128_validated(self, decimal128_batch: pa.RecordBatch) -> None:
        converter = ArrowModelConverter(DecimalModel, validate=True)
        results = converter.convert(decimal128_batch)
        assert results[0].amount == decimal.Decimal("12345.6789")
        assert results[1].amount is None

    def test_date64_validated(self, date64_batch: pa.RecordBatch) -> None:
        converter = ArrowModelConverter(DateTimeModel, validate=True)
        results = converter.convert(date64_batch)
        # 1705312200000 ms since epoch = 2024-01-15 09:50:00 UTC
        assert results[0].ts == datetime.datetime(2024, 1, 15, 9, 50, 0)
        assert results[1].ts is None

    def test_time32_validated(self, time32_second_batch: pa.RecordBatch) -> None:
        converter = ArrowModelConverter(TimeModel, validate=True)
        results = converter.convert(time32_second_batch)
        assert results[0].t == datetime.time(10, 30, 0)
        assert results[1].t is None

    def test_binary_validated(self, binary_batch: pa.RecordBatch) -> None:
        """
        Validated path sends base64-encoded binary in JSON.

        A plain `bytes` field is populated by Pydantic from a JSON string as
        UTF-8, not base64-decoded, so it receives the base64 *text* as bytes.
        To recover the original bytes on the validated path, the field must opt
        into base64 decoding (see ``test_binary_validated_base64bytes``).
        """
        import base64

        converter = ArrowModelConverter(BinaryModel, validate=True)
        results = converter.convert(binary_batch)
        expected = base64.b64encode(b"\x00\x01\x02")
        assert results[0].data == expected
        assert results[1].data is None

    def test_binary_validated_base64bytes(self, binary_batch: pa.RecordBatch) -> None:
        """A ``Base64Bytes`` field recovers the original bytes on the validated path."""
        from pydantic import Base64Bytes

        class Base64BinaryModel(BaseModel):
            data: Base64Bytes | None = None

        results = ArrowModelConverter(Base64BinaryModel, validate=True).convert(binary_batch)
        assert results[0].data == b"\x00\x01\x02"
        assert results[1].data is None

    def test_decimal32_validated(self, decimal32_batch: pa.RecordBatch) -> None:
        converter = ArrowModelConverter(DecimalModel, validate=True)
        results = converter.convert(decimal32_batch)
        assert results[0].amount == decimal.Decimal("123.45")
        assert results[1].amount is None

    def test_decimal64_validated(self, decimal64_batch: pa.RecordBatch) -> None:
        converter = ArrowModelConverter(DecimalModel, validate=True)
        results = converter.convert(decimal64_batch)
        assert results[0].amount == decimal.Decimal("1234567.89")
        assert results[1].amount is None

    def test_utf8view_validated(self, utf8view_batch: pa.RecordBatch) -> None:
        converter = ArrowModelConverter(NameModel, validate=True)
        results = converter.convert(utf8view_batch)
        assert results[0].name == "hello_world_test"
        assert results[1].name is None

    def test_decimal256_validated(self, decimal256_batch: pa.RecordBatch) -> None:
        converter = ArrowModelConverter(Decimal256Model, validate=True)
        results = converter.convert(decimal256_batch)
        assert results[0].big_amount == decimal.Decimal("123456789012345678901234567890.12345678")
        assert results[1].big_amount is None

    def test_time64_validated(self, time64_us_batch: pa.RecordBatch) -> None:
        converter = ArrowModelConverter(TimeModel, validate=True)
        results = converter.convert(time64_us_batch)
        assert results[0].t == datetime.time(10, 30, 0, 500123)
        assert results[1].t is None

    def test_large_binary_validated(self, large_binary_batch: pa.RecordBatch) -> None:
        """Validated path sends base64-encoded binary in JSON."""
        import base64

        converter = ArrowModelConverter(BinaryModel, validate=True)
        results = converter.convert(large_binary_batch)
        expected = base64.b64encode(b"hello")
        assert results[0].data == expected
        assert results[1].data is None

    def test_fixed_size_binary_validated(self, fixed_size_binary_batch: pa.RecordBatch) -> None:
        """Validated path sends base64-encoded binary in JSON."""
        import base64

        converter = ArrowModelConverter(FixedBinaryModel, validate=True)
        results = converter.convert(fixed_size_binary_batch)
        expected = base64.b64encode(b"\x01\x02\x03\x04")
        assert results[0].hash == expected
        assert results[1].hash is None

    def test_binaryview_validated(self, binaryview_batch: pa.RecordBatch) -> None:
        """Validated path sends base64-encoded binary in JSON."""
        import base64

        converter = ArrowModelConverter(BinaryModel, validate=True)
        results = converter.convert(binaryview_batch)
        expected = base64.b64encode(b"abc_data_padding!")
        assert results[0].data == expected
        assert results[1].data is None
