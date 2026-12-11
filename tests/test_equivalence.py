"""
arrowmodel against its reference: ``to_pylist()`` + Pydantic, on generated Arrow tables.

arrowmodel exists to be a faster way of writing

- ``[Model.model_construct(**row) for row in table.to_pylist()]`` (``validate=False``), and
- ``[Model.model_validate(row) for row in table.to_pylist()]`` (``validate=True``).

These properties generate Arrow schemas and tables (integers, floats, decimals, strings,
binaries, dates, times, timestamps with and without zones, durations, dictionaries, lists,
nested lists and structs, with nulls) and assert arrowmodel gives exactly what the reference
gives. The documented differences are applied to the reference, not hidden in the comparison:
a struct becomes a nested model built the same way, and in validated mode a NaN or infinite
float becomes ``None`` (JSON has no NaN), so validated tables draw finite floats only.
"""

from __future__ import annotations

import datetime as dt
import math
from decimal import Decimal
from typing import Any, Literal, cast

import pyarrow as pa
from hypothesis import HealthCheck, assume, given, settings
from hypothesis import strategies as st
from pydantic import BaseModel, ConfigDict, Field, create_model

from arrowmodel import model_convert

# --------------------------------------------------------------------------------------
# Column kinds: an Arrow type, a strategy for its Python values, and the field annotation
# --------------------------------------------------------------------------------------


class Kind:
    def __init__(self, arrow: pa.DataType, values: st.SearchStrategy[Any], annotation: Any) -> None:
        self.arrow = arrow
        self.values = values
        self.annotation = annotation


def _floats(width: Literal[32, 64], finite: bool) -> st.SearchStrategy[float]:
    return st.floats(width=width, allow_nan=not finite, allow_infinity=not finite)


def _trunc(unit: str) -> Any:
    """Drop the sub-unit part a coarser Arrow unit cannot hold."""

    def cut(value: Any) -> Any:
        if unit == "s":
            return value.replace(microsecond=0)
        if unit == "ms":
            return value.replace(microsecond=value.microsecond // 1000 * 1000)
        return value

    return cut


def _timedelta(unit: str) -> st.SearchStrategy[dt.timedelta]:
    scale = {"s": 1_000_000, "ms": 1000, "us": 1}[unit]
    return st.integers(-(10**15) // scale, 10**15 // scale).map(
        lambda n: dt.timedelta(microseconds=n * scale)
    )


# One range for every timestamp unit and zone: inside datetime's range after any offset.
_DATETIMES = st.datetimes(min_value=dt.datetime(1900, 1, 2), max_value=dt.datetime(2200, 1, 1))  # noqa: DTZ001


def _zoned(unit: str, zone: str) -> st.SearchStrategy[dt.datetime]:
    return _DATETIMES.map(_trunc(unit)).map(lambda d: d.replace(tzinfo=dt.UTC))


def primitive_kinds(finite: bool) -> list[Kind]:
    kinds = [
        Kind(pa.bool_(), st.booleans(), bool),
        Kind(pa.int8(), st.integers(-(2**7), 2**7 - 1), int),
        Kind(pa.int32(), st.integers(-(2**31), 2**31 - 1), int),
        Kind(pa.int64(), st.integers(-(2**63), 2**63 - 1), int),
        Kind(pa.uint8(), st.integers(0, 2**8 - 1), int),
        Kind(pa.uint64(), st.integers(0, 2**64 - 1), int),
        Kind(pa.float32(), _floats(32, finite), float),
        Kind(pa.float64(), _floats(64, finite), float),
        Kind(
            pa.decimal128(20, 5),
            st.decimals(min_value=-(10**14), max_value=10**14, places=5),
            Decimal,
        ),
        Kind(
            pa.decimal256(50, 10),
            st.decimals(min_value=-(10**39), max_value=10**39, places=10),
            Decimal,
        ),
        Kind(pa.string(), st.text(max_size=8), str),
        Kind(pa.large_string(), st.text(max_size=8), str),
        Kind(pa.string_view(), st.text(max_size=20), str),
        Kind(pa.binary(), st.binary(max_size=8), bytes),
        Kind(pa.large_binary(), st.binary(max_size=8), bytes),
        Kind(pa.binary(3), st.binary(min_size=3, max_size=3), bytes),
        Kind(pa.date32(), st.dates(), dt.date),
        Kind(pa.time32("s"), st.times().map(_trunc("s")), dt.time),
        Kind(pa.time32("ms"), st.times().map(_trunc("ms")), dt.time),
        Kind(pa.time64("us"), st.times(), dt.time),
        Kind(pa.duration("s"), _timedelta("s"), dt.timedelta),
        Kind(pa.duration("ms"), _timedelta("ms"), dt.timedelta),
        Kind(pa.duration("us"), _timedelta("us"), dt.timedelta),
    ]
    for unit in ("s", "ms", "us"):
        kinds.append(Kind(pa.timestamp(unit), _DATETIMES.map(_trunc(unit)), dt.datetime))
        for zone in ("UTC", "America/New_York", "Asia/Kolkata"):
            kinds.append(Kind(pa.timestamp(unit, tz=zone), _zoned(unit, zone), dt.datetime))
    return kinds


_struct_counter = 0

CONFIG = ConfigDict(val_json_bytes="base64")
"""Validated mode sends binary as base64 text; this opts the models into decoding it.

Without it a ``bytes`` field gets the base64 text itself (see
``test_binary_validated_base64bytes``), which ``model_validate`` on the row would not.
"""


def _list_kind(inner: Kind, large: bool) -> Kind:
    arrow = pa.large_list(inner.arrow) if large else pa.list_(inner.arrow)
    return Kind(
        arrow, st.lists(st.none() | inner.values, max_size=3), list[inner.annotation | None]
    )


def _struct_kind(members: list[tuple[Kind, str]]) -> Kind:
    """
    A Struct column and its nested model; each member is ``plain``, ``by_alias`` or ``by_name``.

    An aliased member has ``alias="a<name>"``. Its Struct child is named after the alias
    (``by_alias``) or the field name (``by_name``), so both lookups reach the nested model:
    ``model_construct`` reads the field name too, ``model_validate`` ignores it.
    """
    global _struct_counter  # noqa: PLW0603 - unique class names only
    _struct_counter += 1
    names = [f"m{index}" for index in range(len(members))]
    nested = create_model(  # pyright: ignore[reportCallIssue, reportUnknownVariableType]
        f"Nested{_struct_counter}",
        __config__=CONFIG,
        **{  # pyright: ignore[reportArgumentType]
            name: (
                kind.annotation | None,
                None if how == "plain" else Field(None, alias=f"a{name}"),
            )
            for name, (kind, how) in zip(names, members, strict=True)
        },
    )
    keys = [
        f"a{name}" if how == "by_alias" else name
        for name, (_, how) in zip(names, members, strict=True)
    ]
    arrow = pa.struct([(key, kind.arrow) for key, (kind, _) in zip(keys, members, strict=True)])
    values = st.fixed_dictionaries(
        {key: st.none() | kind.values for key, (kind, _) in zip(keys, members, strict=True)}
    )
    return Kind(arrow, values, nested)


DICTIONARY = Kind(pa.dictionary(pa.int32(), pa.string()), st.sampled_from(["a", "bb", "ccc"]), str)


def kinds(finite: bool) -> st.SearchStrategy[Kind]:
    prims = st.sampled_from([*primitive_kinds(finite), DICTIONARY])
    lists = st.builds(_list_kind, prims, st.booleans())
    nested_lists = st.builds(_list_kind, lists, st.booleans())
    structs = st.builds(
        _struct_kind,
        st.lists(
            st.tuples(prims | lists, st.sampled_from(["plain", "by_alias", "by_name"])),
            min_size=1,
            max_size=3,
        ),
    )
    return prims | lists | nested_lists | structs


ALIASES = ("none", "alias", "validation_alias")
"""How a generated field is named: by its field name only, or with one kind of alias."""

COLUMN_SETS = {"lookup": ("lookup",), "name": ("name",), "both": ("lookup", "name"), "neither": ()}
"""Which columns an aliased field gets: its alias, its field name, both, or neither."""


@st.composite
def models_and_tables(draw: st.DrawFn, finite: bool) -> tuple[type[BaseModel], pa.Table]:
    """
    A model of optional fields and a table for it, with aliases and alias config drawn too.

    Each field ``c<n>`` has no alias, ``alias="a<n>"`` or ``validation_alias="v<n>"``, and the
    model draws ``validate_by_name`` and ``validate_by_alias``. An aliased field's column is
    named after the alias, the field name, both (with different values) or neither, in any
    column order, so the tests check which column each path reads.

    Not drawn, because arrowmodel's fast path differs from ``model_construct`` there (it picks
    columns as validation does): a field-name column for an aliased field without
    ``validate_by_name``, which ``model_construct`` reads and arrowmodel ignores; and a field
    with both ``alias`` and ``validation_alias``, where arrowmodel reads only the latter.
    """
    columns = draw(st.lists(kinds(finite), min_size=1, max_size=5))
    rows = draw(st.integers(0, 6))
    by_name = draw(st.booleans())
    by_alias = draw(st.booleans()) if by_name else True  # Pydantic needs one of the two
    fields: dict[str, Any] = {}
    named_arrays: list[tuple[str, Any]] = []
    for index, kind in enumerate(columns):
        name = f"c{index}"
        how = draw(st.sampled_from(ALIASES))
        if how == "none":
            fields[name] = (kind.annotation | None, None)
            column_names = [name]
        else:
            lookup = f"{how[0]}{index}"
            field = (
                Field(None, alias=lookup)
                if how == "alias"
                else Field(None, validation_alias=lookup)
            )
            fields[name] = (kind.annotation | None, field)
            sets = [key for key in COLUMN_SETS if by_name or key != "name"]
            chosen = COLUMN_SETS[draw(st.sampled_from(sets))]
            column_names = [lookup if which == "lookup" else name for which in chosen]
        for column_name in column_names:
            values = draw(st.lists(st.none() | kind.values, min_size=rows, max_size=rows))
            named_arrays.append((column_name, pa.array(values, kind.arrow)))
    assume(named_arrays)
    named_arrays = draw(st.permutations(named_arrays))
    model: type[BaseModel] = create_model(
        "Row",
        __config__=ConfigDict(
            val_json_bytes="base64", validate_by_name=by_name, validate_by_alias=by_alias
        ),
        **fields,
    )
    table = pa.Table.from_arrays(
        [array for _, array in named_arrays], names=[name for name, _ in named_arrays]
    )
    # pyarrow 24 builds invalid dictionary indices under a null struct row (index 0 into an
    # empty dictionary); that is a pyarrow bug, not input arrowmodel promises to handle.
    assume(_is_valid(table))
    if rows > 1 and draw(st.booleans()):
        cut = draw(st.integers(1, rows - 1))
        table = pa.concat_tables([table.slice(0, cut), table.slice(cut)])  # two batches
    return model, table


def _is_valid(table: pa.Table) -> bool:
    try:
        table.validate(full=True)
    except pa.ArrowInvalid:
        return False
    return True


# --------------------------------------------------------------------------------------
# The reference, and an exact comparison
# --------------------------------------------------------------------------------------


def _construct(model: type[BaseModel], row: dict[str, Any]) -> BaseModel:
    """``model_construct`` all the way down: a struct becomes the nested model, built alike."""
    values: dict[str, Any] = {}
    for key, value in row.items():
        values[key] = _construct_value(_field_for_key(model, key).annotation, value)
    return model.model_construct(**values)


def _field_for_key(model: type[BaseModel], key: str) -> Any:
    """The field a row key names: by alias, validation alias or field name."""
    for name, field in model.model_fields.items():
        if key in (field.alias, field.validation_alias, name):
            return field
    raise KeyError(key)


def _construct_value(annotation: Any, value: Any) -> Any:
    if value is None:
        return None
    nested = _nested_model(annotation)
    if nested is not None and isinstance(value, dict):
        return _construct(nested, cast("dict[str, Any]", value))
    if isinstance(value, list):
        inner = _list_item(annotation)
        return [_construct_value(inner, item) for item in cast("list[Any]", value)]
    return value


def _nested_model(annotation: Any) -> type[BaseModel] | None:
    for candidate in (annotation, *getattr(annotation, "__args__", ())):
        if isinstance(candidate, type) and issubclass(candidate, BaseModel):
            return candidate
    return None


def _list_item(annotation: Any) -> Any:
    for candidate in (annotation, *getattr(annotation, "__args__", ())):
        if getattr(candidate, "__origin__", None) is list:
            return candidate.__args__[0]
    return None


def same(value: Any) -> Any:
    """A comparison key that is exact: type, NaN, -0.0, Decimal exponent and UTC offset count."""
    if isinstance(value, BaseModel):
        return (
            type(value).__name__,
            tuple(sorted(value.model_fields_set)),
            tuple((name, same(getattr(value, name))) for name in type(value).model_fields),
        )
    if isinstance(value, list):
        return ("list", tuple(same(item) for item in cast("list[Any]", value)))
    if isinstance(value, float):
        return ("float", "nan" if math.isnan(value) else value.hex())
    if isinstance(value, dt.datetime):
        return ("datetime", value.isoformat(), value.utcoffset())
    if isinstance(value, Decimal):
        return ("Decimal", value.as_tuple())
    return (type(value).__name__, value)


def _minute_offsets(value: Any) -> Any:
    """
    Apply the documented validated-mode difference for offsets with seconds.

    Validated mode sends an aware timestamp whose zone offset has seconds (historic local mean
    time, e.g. +05:21:10) as UTC, because Pydantic cannot parse it.
    """
    if isinstance(value, dict):
        return {k: _minute_offsets(v) for k, v in cast("dict[str, Any]", value).items()}
    if isinstance(value, list):
        return [_minute_offsets(v) for v in cast("list[Any]", value)]
    if (
        isinstance(value, dt.datetime)
        and (offset := value.utcoffset()) is not None
        and offset.total_seconds() % 60
    ):
        return value.astimezone(dt.UTC)
    return value


SETTINGS = settings(max_examples=300, deadline=None, suppress_health_check=[HealthCheck.too_slow])


@SETTINGS
@given(models_and_tables(finite=False))
def test_fast_path_equals_to_pylist_and_model_construct(
    case: tuple[type[BaseModel], pa.Table],
) -> None:
    model, table = case
    expected = [_construct(model, row) for row in table.to_pylist()]
    assert [same(m) for m in model_convert(model, table)] == [same(m) for m in expected]


@SETTINGS
@given(models_and_tables(finite=True))
def test_validated_path_equals_to_pylist_and_model_validate(
    case: tuple[type[BaseModel], pa.Table],
) -> None:
    model, table = case
    expected = [model.model_validate(_minute_offsets(row)) for row in table.to_pylist()]
    actual = model_convert(model, table, validate=True)
    assert [same(m) for m in actual] == [same(m) for m in expected]
