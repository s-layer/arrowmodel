"""
Conversion correctness tests.

Covers schema matching and aliases, primitive, temporal, dictionary, null,
list and struct types, the validated path, and the convert/iter API.
"""

from __future__ import annotations

import datetime
from typing import Any, cast
from zoneinfo import ZoneInfo

import pyarrow as pa
import pytest
from pydantic import (
    AliasChoices,
    AliasGenerator,
    AliasPath,
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
)

from arrowmodel import ArrowModelConverter, _column_lookups, model_convert


class IntModel(BaseModel):
    i8: int
    i16: int
    i32: int
    i64: int


class IntModelSmall(BaseModel):
    id: int


class UIntModel(BaseModel):
    u8: int
    u16: int
    u32: int
    u64: int


class FloatModel(BaseModel):
    f32: float
    f64: float


class BoolModel(BaseModel):
    flag: bool


class StringModel(BaseModel):
    name: str


class MixedModel(BaseModel):
    id: int
    name: str
    score: float
    active: bool


class NullableModel(BaseModel):
    id: int
    name: str | None = None
    score: float | None = None


class TestSchemaMapping:
    """Tests for Arrow schema <-> Pydantic model cross-referencing."""

    def test_matches_arrow_columns_to_model_fields(self, mixed_batch: pa.RecordBatch) -> None:
        """Converter maps Arrow column names to Pydantic model fields."""
        converter = ArrowModelConverter(MixedModel)
        results = converter.convert(mixed_batch)
        assert len(results) == 3
        assert results[0].id == 1
        assert results[0].name == "alice"
        assert results[0].score == 9.5
        assert results[0].active is True

    def test_raises_on_missing_field(self) -> None:
        """ValueError when Arrow schema lacks a required model field."""
        batch = pa.record_batch({"x": [1, 2, 3]})
        converter = ArrowModelConverter(MixedModel)
        with pytest.raises(ValueError, match="missing required columns"):
            converter.convert(batch)

    def test_mapping_reuse_across_batches(self, mixed_batch: pa.RecordBatch) -> None:
        """Converter can be reused across multiple batches."""
        converter = ArrowModelConverter(MixedModel)
        results1 = converter.convert(mixed_batch)
        results2 = converter.convert(mixed_batch)
        assert len(results1) == 3
        assert len(results2) == 3
        assert results1[0].id == results2[0].id
        assert results1[2].name == results2[2].name


class TestPrimitiveTypes:
    """Tests for primitive Arrow type conversions."""

    def test_int_types(self, int_batch: pa.RecordBatch) -> None:
        """Int8, Int16, Int32, Int64 -> Python int."""
        converter = ArrowModelConverter(IntModel)
        results = converter.convert(int_batch)
        assert results[0].i8 == 1
        assert results[1].i8 == -1
        assert results[2].i64 == 9223372036854775807
        # Verify all values are int type
        for result in results:
            assert isinstance(result.i8, int)
            assert isinstance(result.i16, int)
            assert isinstance(result.i32, int)
            assert isinstance(result.i64, int)

    def test_uint_types(self, uint_batch: pa.RecordBatch) -> None:
        """UInt8, UInt16, UInt32, UInt64 -> Python int."""
        converter = ArrowModelConverter(UIntModel)
        results = converter.convert(uint_batch)
        assert results[2].u8 == 255
        assert results[2].u64 == 18446744073709551615
        # Verify all values are int type
        for result in results:
            assert isinstance(result.u8, int)
            assert isinstance(result.u16, int)
            assert isinstance(result.u32, int)
            assert isinstance(result.u64, int)

    def test_float_types(self, float_batch: pa.RecordBatch) -> None:
        """Float32, Float64 -> Python float."""
        converter = ArrowModelConverter(FloatModel)
        results = converter.convert(float_batch)
        assert results[0].f32 == pytest.approx(1.5)
        assert results[0].f64 == 1.5
        assert results[1].f32 == pytest.approx(-2.5)
        assert results[2].f64 == 0.0
        # Verify all values are float type
        for result in results:
            assert isinstance(result.f32, float)
            assert isinstance(result.f64, float)

    def test_bool_type(self, bool_batch: pa.RecordBatch) -> None:
        """Boolean -> Python bool (not truthy ints)."""
        converter = ArrowModelConverter(BoolModel)
        results = converter.convert(bool_batch)
        assert results[0].flag is True
        assert results[1].flag is False
        assert results[2].flag is True
        # Verify values are exactly True/False, not truthy ints
        for result in results:
            assert type(result.flag) is bool

    def test_string_types(self, string_batch: pa.RecordBatch) -> None:
        """Utf8 -> Python str."""
        converter = ArrowModelConverter(StringModel)
        results = converter.convert(string_batch)
        assert results[0].name == "alice"
        assert results[1].name == "bob"
        assert results[2].name == "charlie"
        # Verify all values are str type
        for result in results:
            assert isinstance(result.name, str)


class TestNullHandling:
    """Tests for null detection and handling."""

    def test_null_produces_none(self, nullable_batch: pa.RecordBatch) -> None:
        """Null values produce None in model instances."""
        converter = ArrowModelConverter(NullableModel)
        results = converter.convert(nullable_batch)
        assert results[1].name is None
        assert results[1].score is None
        assert results[0].name == "alice"

    def test_non_null_values_correct(self, nullable_batch: pa.RecordBatch) -> None:
        """Non-null values are correctly extracted alongside nulls."""
        converter = ArrowModelConverter(NullableModel)
        results = converter.convert(nullable_batch)
        assert results[0].id == 1
        assert results[0].score == 9.5
        assert results[2].name == "charlie"
        assert results[2].score == 7.5

    def test_all_null_column(self, all_null_batch: pa.RecordBatch) -> None:
        """Entirely null columns produce all None values."""
        converter = ArrowModelConverter(NullableModel)
        results = converter.convert(all_null_batch)
        assert len(results) == 2
        for result in results:
            assert result.name is None
            assert result.score is None
        # Non-null column still correct
        assert results[0].id == 1
        assert results[1].id == 2


class TestAPI:
    """Tests for the public API contract."""

    def test_constructor_accepts_model_class(self) -> None:
        """ArrowModelConverter(Model) constructor works."""
        converter = ArrowModelConverter(MixedModel)
        assert converter is not None

    def test_constructor_accepts_validate_flag(self) -> None:
        """ArrowModelConverter(Model, validate=True) constructor works."""
        converter = ArrowModelConverter(MixedModel, validate=True)
        assert converter is not None

    def test_convert_returns_list(self, mixed_batch: pa.RecordBatch) -> None:
        """convert() returns list[Model] from RecordBatch."""
        results = ArrowModelConverter(MixedModel).convert(mixed_batch)
        assert isinstance(results, list)
        assert len(results) == 3
        assert isinstance(results[0], MixedModel)


class TestUnsupportedInput:
    """convert()/iter() reject inputs that are not a RecordBatch or Table with a clear TypeError."""

    @staticmethod
    def _inputs() -> dict[str, Any]:
        return {
            "array": pa.array([1, 2]),
            "chunked_array": pa.chunked_array([[1, 2]]),
            "list_of_dicts": [{"id": 1}],
        }

    @pytest.mark.parametrize("kind", ["array", "chunked_array", "list_of_dicts"])
    @pytest.mark.parametrize("method", ["convert", "iter"])
    def test_raises_type_error(self, kind: str, method: str) -> None:
        data = self._inputs()[kind]
        converter = ArrowModelConverter(IntModelSmall)
        with pytest.raises(TypeError, match="RecordBatch or Table") as exc_info:
            list(getattr(converter, method)(data))
        assert type(data).__name__ in str(exc_info.value)

    def test_error_names_streams_as_supported(self) -> None:
        with pytest.raises(TypeError, match="RecordBatchReader or a Polars DataFrame"):
            ArrowModelConverter(IntModelSmall).convert(cast("Any", [{"id": 1}]))

    def test_supported_inputs_still_work(self) -> None:
        batch = pa.record_batch({"id": [1, 2]})
        converter = ArrowModelConverter(IntModelSmall)
        assert [m.id for m in converter.convert(batch)] == [1, 2]
        assert [m.id for m in converter.convert(pa.Table.from_batches([batch]))] == [1, 2]
        assert [m.id for m in converter.iter(batch)] == [1, 2]


class TestEndToEnd:
    """Integration tests for end-to-end conversion correctness."""

    def test_empty_batch(self) -> None:
        """Empty RecordBatch produces empty list."""
        batch = pa.record_batch(
            {
                "id": pa.array([], type=pa.int64()),
                "name": pa.array([], type=pa.string()),
                "score": pa.array([], type=pa.float64()),
                "active": pa.array([], type=pa.bool_()),
            }
        )
        converter = ArrowModelConverter(MixedModel)
        results = converter.convert(batch)
        assert results == []

    def test_single_row(self) -> None:
        """Single-row RecordBatch converts correctly."""
        batch = pa.record_batch(
            {
                "id": pa.array([42], type=pa.int64()),
                "name": pa.array(["single"]),
                "score": pa.array([99.9], type=pa.float64()),
                "active": pa.array([True]),
            }
        )
        converter = ArrowModelConverter(MixedModel)
        results = converter.convert(batch)
        assert len(results) == 1
        assert results[0].id == 42
        assert results[0].name == "single"
        assert results[0].score == 99.9
        assert results[0].active is True

    def test_large_batch(self) -> None:
        """Large batch (10k rows) converts correctly."""
        n = 10_000
        batch = pa.record_batch(
            {
                "id": pa.array(list(range(n)), type=pa.int64()),
                "name": pa.array([f"item_{i}" for i in range(n)]),
                "score": pa.array([float(i) for i in range(n)], type=pa.float64()),
                "active": pa.array([i % 2 == 0 for i in range(n)]),
            }
        )
        converter = ArrowModelConverter(MixedModel)
        results = converter.convert(batch)
        assert len(results) == n
        # Spot-check first and last
        assert results[0].id == 0
        assert results[0].name == "item_0"
        assert results[-1].id == n - 1
        assert results[-1].name == f"item_{n - 1}"


# ---------------------------------------------------------------------------
# Models for alias resolution and schema validation
# ---------------------------------------------------------------------------


class ValidationAliasModel(BaseModel):
    user_id: int = Field(validation_alias="userId")
    display_name: str = Field(validation_alias="displayName")


class AliasModel(BaseModel):
    user_id: int = Field(alias="userId")
    display_name: str = Field(alias="displayName")


class MixedAliasModel(BaseModel):
    user_id: int = Field(validation_alias="userId")
    display_name: str = Field(alias="displayName")
    email: str  # no alias


class PopulateByNameModel(BaseModel):
    model_config = ConfigDict(populate_by_name=True)
    user_id: int = Field(alias="userId")


class ValidateByNameModel(BaseModel):
    model_config = ConfigDict(validate_by_name=True)
    user_id: int = Field(alias="userId")


class NameOnlyModel(BaseModel):
    model_config = ConfigDict(validate_by_alias=False, validate_by_name=True)
    user_id: int = Field(alias="userId")


class SwappedAliasModel(BaseModel):
    a: int = Field(alias="b")
    b: int = Field(alias="c")


class AliasDefaultModel(BaseModel):
    user_id: int = Field(-1, alias="userId")


class AliasAndValidationAliasModel(BaseModel):
    x: int = Field(alias="A", validation_alias="V")


class AliasAndValidationAliasByNameModel(BaseModel):
    model_config = ConfigDict(validate_by_name=True)
    x: int = Field(alias="A", validation_alias="V")


class SharedColumnModel(BaseModel):
    """Field ``a``'s alias is field ``b``'s name, so both fields look for column ``b``."""

    a: int = Field(alias="b")
    b: int = 0


class AliasPathModel(BaseModel):
    nested_val: str = Field(validation_alias=AliasPath("data", "value"))


class AliasChoicesModel(BaseModel):
    value: str = Field(validation_alias=AliasChoices("val", "value"))


class AliasGeneratorModel(BaseModel):
    model_config = ConfigDict(
        alias_generator=AliasGenerator(validation_alias=lambda field_name: field_name.upper())
    )
    user_id: int


class OptionalFieldModel(BaseModel):
    id: int
    name: str = "default_name"
    score: float | None = None


# ---------------------------------------------------------------------------
# _column_lookups and _resolve_columns
# ---------------------------------------------------------------------------


class TestColumnLookups:
    """
    Tests for _column_lookups: the columns each field reads, first choice first.

    ``validate=True`` follows ``model_validate``; ``validate=False`` follows
    ``model_construct``, which tries the alias, the validation alias, then the field name.
    """

    def test_validation_alias_str_returns_alias_to_field(self) -> None:
        assert _column_lookups(ValidationAliasModel, validate=True) == {
            "user_id": ["userId"],
            "display_name": ["displayName"],
        }
        assert _column_lookups(ValidationAliasModel, validate=False) == {
            "user_id": ["userId", "user_id"],
            "display_name": ["displayName", "display_name"],
        }

    def test_alias_fallback_returns_alias_to_field(self) -> None:
        assert _column_lookups(AliasModel, validate=True) == {
            "user_id": ["userId"],
            "display_name": ["displayName"],
        }
        assert _column_lookups(AliasModel, validate=False) == {
            "user_id": ["userId", "user_id"],
            "display_name": ["displayName", "display_name"],
        }

    @pytest.mark.parametrize("validate", [False, True])
    def test_no_alias_returns_field_name_to_field_name(self, validate: bool) -> None:
        assert _column_lookups(MixedModel, validate=validate) == {
            "id": ["id"],
            "name": ["name"],
            "score": ["score"],
            "active": ["active"],
        }

    @pytest.mark.parametrize("validate", [False, True])
    def test_alias_path_raises_not_implemented(self, validate: bool) -> None:
        with pytest.raises(NotImplementedError, match="AliasPath"):
            _column_lookups(AliasPathModel, validate=validate)

    @pytest.mark.parametrize("validate", [False, True])
    def test_alias_choices_raises_not_implemented(self, validate: bool) -> None:
        with pytest.raises(NotImplementedError, match="AliasChoices"):
            _column_lookups(AliasChoicesModel, validate=validate)

    @pytest.mark.parametrize("validate", [False, True])
    def test_alias_generator_raises_not_implemented(self, validate: bool) -> None:
        with pytest.raises(NotImplementedError, match="AliasGenerator"):
            _column_lookups(AliasGeneratorModel, validate=validate)

    @pytest.mark.parametrize("validate", [False, True])
    def test_populate_by_name_adds_both_entries(self, validate: bool) -> None:
        assert _column_lookups(PopulateByNameModel, validate=validate) == {
            "user_id": ["userId", "user_id"]
        }

    @pytest.mark.parametrize("validate", [False, True])
    def test_validate_by_name_adds_both_entries(self, validate: bool) -> None:
        assert _column_lookups(ValidateByNameModel, validate=validate) == {
            "user_id": ["userId", "user_id"]
        }

    @pytest.mark.parametrize("validate", [False, True])
    def test_populate_by_name_does_not_overwrite_alias(self, validate: bool) -> None:
        """The alias comes before the field name, so it wins when both columns exist."""
        assert _column_lookups(PopulateByNameModel, validate=validate)["user_id"][0] == "userId"

    def test_validate_by_alias_false(self) -> None:
        """Validation ignores the alias under this config; model_construct does not."""
        assert _column_lookups(NameOnlyModel, validate=True) == {"user_id": ["user_id"]}
        assert _column_lookups(NameOnlyModel, validate=False) == {"user_id": ["userId", "user_id"]}

    def test_alias_and_validation_alias(self) -> None:
        """Validation reads only the validation alias; model_construct tries all three."""
        assert _column_lookups(AliasAndValidationAliasModel, validate=True) == {"x": ["V"]}
        assert _column_lookups(AliasAndValidationAliasModel, validate=False) == {
            "x": ["A", "V", "x"]
        }
        assert _column_lookups(AliasAndValidationAliasByNameModel, validate=True) == {
            "x": ["V", "x"]
        }

    def test_alias_equal_to_field_name_listed_once(self) -> None:
        class Same(BaseModel):
            model_config = ConfigDict(validate_by_name=True)
            x: int = Field(alias="x")

        assert _column_lookups(Same, validate=True) == {"x": ["x"]}
        assert _column_lookups(Same, validate=False) == {"x": ["x"]}


class TestResolveColumns:
    """Tests for ArrowModelConverter._resolve_columns."""

    def test_all_required_fields_present(self) -> None:
        converter = ArrowModelConverter(MixedModel)
        schema = pa.schema(
            [
                ("id", pa.int64()),
                ("name", pa.utf8()),
                ("score", pa.float64()),
                ("active", pa.bool_()),
            ]
        )
        field_specs = converter._resolve_columns(schema)
        assert len(field_specs) == 4

    def test_missing_required_field_raises_value_error(self) -> None:
        converter = ArrowModelConverter(MixedModel)
        schema = pa.schema([("id", pa.int64())])
        with pytest.raises(ValueError, match="missing required columns"):
            converter._resolve_columns(schema)

    def test_optional_field_missing_skips(self) -> None:
        converter = ArrowModelConverter(OptionalFieldModel)
        schema = pa.schema([("id", pa.int64())])
        field_specs = converter._resolve_columns(schema)
        assert len(field_specs) == 1
        assert field_specs[0][1] == "id"

    def test_extra_arrow_columns_ignored(self) -> None:
        converter = ArrowModelConverter(MixedModel)
        schema = pa.schema(
            [
                ("id", pa.int64()),
                ("name", pa.utf8()),
                ("score", pa.float64()),
                ("active", pa.bool_()),
                ("extra_col", pa.int64()),
            ]
        )
        field_specs = converter._resolve_columns(schema)
        assert len(field_specs) == 4
        field_names = [fs[1] for fs in field_specs]
        assert "extra_col" not in field_names


# ---------------------------------------------------------------------------
# End-to-end alias resolution and schema validation
# ---------------------------------------------------------------------------


class TestAliasResolution:
    """End-to-end tests for alias-aware conversion via ArrowModelConverter.convert()."""

    @pytest.mark.parametrize("validate", [False, True])
    def test_validation_alias_priority(self, validate: bool) -> None:
        """validation_alias str field matches Arrow column."""
        batch = pa.record_batch({"userId": [1, 2], "displayName": ["a", "b"]})
        results = ArrowModelConverter(ValidationAliasModel, validate=validate).convert(batch)
        assert len(results) == 2
        assert results[0].user_id == 1
        assert results[0].display_name == "a"
        assert results[1].user_id == 2
        assert results[1].display_name == "b"

    @pytest.mark.parametrize("validate", [False, True])
    def test_alias_fallback(self, validate: bool) -> None:
        """Alias (no validation_alias) matches Arrow column."""
        batch = pa.record_batch({"userId": [1, 2], "displayName": ["a", "b"]})
        results = ArrowModelConverter(AliasModel, validate=validate).convert(batch)
        assert results[0].user_id == 1
        assert results[0].display_name == "a"

    @pytest.mark.parametrize("validate", [False, True])
    def test_field_name_fallback(self, validate: bool) -> None:
        """field_name used when no aliases."""
        batch = pa.record_batch({"id": [1], "name": ["x"], "score": [1.0], "active": [True]})
        results = ArrowModelConverter(MixedModel, validate=validate).convert(batch)
        assert results[0].id == 1

    @pytest.mark.parametrize("validate", [False, True])
    def test_mixed_alias_types(self, validate: bool) -> None:
        """validation_alias, alias, and field_name all work together."""
        batch = pa.record_batch({"userId": [1], "displayName": ["a"], "email": ["x@y.z"]})
        results = ArrowModelConverter(MixedAliasModel, validate=validate).convert(batch)
        assert results[0].user_id == 1
        assert results[0].display_name == "a"
        assert results[0].email == "x@y.z"

    @pytest.mark.parametrize("validate", [False, True])
    def test_populate_by_name(self, validate: bool) -> None:
        """populate_by_name=True accepts both alias and field_name."""
        # With alias column name
        batch_alias = pa.record_batch({"userId": [1, 2]})
        results = ArrowModelConverter(PopulateByNameModel, validate=validate).convert(batch_alias)
        assert results[0].user_id == 1

        # With field name column name
        batch_field = pa.record_batch({"user_id": [3, 4]})
        results = ArrowModelConverter(PopulateByNameModel, validate=validate).convert(batch_field)
        assert results[0].user_id == 3

    @pytest.mark.parametrize("validate", [False, True])
    def test_validate_by_name(self, validate: bool) -> None:
        """validate_by_name=True accepts both alias and field_name."""
        batch_alias = pa.record_batch({"userId": [1, 2]})
        results = ArrowModelConverter(ValidateByNameModel, validate=validate).convert(batch_alias)
        assert results[0].user_id == 1

        batch_field = pa.record_batch({"user_id": [3, 4]})
        results = ArrowModelConverter(ValidateByNameModel, validate=validate).convert(batch_field)
        assert results[0].user_id == 3

    @pytest.mark.parametrize("validate", [False, True])
    def test_alias_naming_another_field(self, validate: bool) -> None:
        """A field's alias may be another field's name; each column feeds its own field."""
        batch = pa.record_batch({"b": [1], "c": [2]})
        results = ArrowModelConverter(SwappedAliasModel, validate=validate).convert(batch)
        assert results[0].model_dump() == {"a": 1, "b": 2}

    @pytest.mark.parametrize("validate", [False, True])
    def test_validate_by_alias_false_both_columns(self, validate: bool) -> None:
        """
        With validate_by_alias=False, each path reads the column its Pydantic call reads.

        ``model_validate`` ignores the alias under this config, so the validated
        path reads ``user_id``; ``model_construct`` always reads the alias first,
        so the fast path reads ``userId``.
        """
        batch = pa.record_batch({"userId": [1], "user_id": [2]})
        row = batch.to_pylist()[0]
        results = ArrowModelConverter(NameOnlyModel, validate=validate).convert(batch)
        expected = (
            NameOnlyModel.model_validate(row) if validate else NameOnlyModel.model_construct(**row)
        )
        assert results[0].user_id == expected.user_id == (2 if validate else 1)

    def test_validate_by_alias_false_alias_only_validated_raises(self) -> None:
        """With validate_by_alias=False, the validated path does not accept the alias column."""
        batch = pa.record_batch({"userId": [1]})
        with pytest.raises(ValueError, match="user_id"):
            ArrowModelConverter(NameOnlyModel, validate=True).convert(batch)

    def test_validate_by_alias_false_alias_only_fast_path(self) -> None:
        """The fast path reads the alias column, as ``model_construct`` does."""
        batch = pa.record_batch({"userId": [1]})
        results = ArrowModelConverter(NameOnlyModel).convert(batch)
        assert results[0].user_id == NameOnlyModel.model_construct(**batch.to_pylist()[0]).user_id
        assert results[0].user_id == 1

    @pytest.mark.parametrize("validate", [False, True])
    def test_validate_by_alias_false_name_only(self, validate: bool) -> None:
        """With validate_by_alias=False, both paths read the field-name column."""
        batch = pa.record_batch({"user_id": [3]})
        results = ArrowModelConverter(NameOnlyModel, validate=validate).convert(batch)
        assert results[0].user_id == 3

    def test_alias_field_name_column_fast_path(self) -> None:
        """
        The fast path reads an aliased field's field-name column, as ``model_construct`` does.

        ``model_construct`` falls back to the field name whatever the config, so a
        batch with only ``user_id`` fills the field even without ``populate_by_name``.
        """
        batch = pa.record_batch({"user_id": [3], "display_name": ["d"]})
        expected = AliasModel.model_construct(**batch.to_pylist()[0])
        assert (expected.user_id, expected.display_name) == (3, "d")
        results = ArrowModelConverter(AliasModel).convert(batch)
        assert results[0].model_dump() == {"user_id": 3, "display_name": "d"}
        assert results[0].model_fields_set == expected.model_fields_set

    def test_alias_field_name_column_validated_raises(self) -> None:
        """Without ``validate_by_name``, the validated path does not read the field-name column."""
        batch = pa.record_batch({"user_id": [3], "display_name": ["d"]})
        with pytest.raises(ValueError, match="'userId', 'displayName'"):
            ArrowModelConverter(AliasModel, validate=True).convert(batch)

    @pytest.mark.parametrize("validate", [False, True])
    def test_alias_field_name_column_with_default(self, validate: bool) -> None:
        """
        A defaulted aliased field: the fast path reads ``user_id``, validation ignores it.

        Each path gives what its Pydantic call gives on the ``to_pylist()`` row, including
        ``model_fields_set``.
        """
        batch = pa.record_batch({"user_id": [3]})
        row = batch.to_pylist()[0]
        expected = (
            AliasDefaultModel.model_validate(row)
            if validate
            else AliasDefaultModel.model_construct(**row)
        )
        results = ArrowModelConverter(AliasDefaultModel, validate=validate).convert(batch)
        assert results[0].user_id == expected.user_id == (-1 if validate else 3)
        assert results[0].model_fields_set == expected.model_fields_set

    @pytest.mark.parametrize("validate", [False, True])
    def test_alias_and_validation_alias_both_columns(self, validate: bool) -> None:
        """
        With ``alias`` and ``validation_alias``, each path reads the column its Pydantic call reads.

        ``model_construct`` tries the alias first; validation uses only the validation alias.
        """
        batch = pa.record_batch({"A": [1], "V": [2], "x": [3]})
        row = batch.to_pylist()[0]
        model = AliasAndValidationAliasModel
        expected = model.model_validate(row) if validate else model.model_construct(**row)
        results = ArrowModelConverter(model, validate=validate).convert(batch)
        assert results[0].x == expected.x == (2 if validate else 1)

    @pytest.mark.parametrize(
        ("columns", "expected"),
        [({"A": [1]}, 1), ({"V": [2]}, 2), ({"x": [3]}, 3), ({"V": [2], "x": [3]}, 2)],
    )
    def test_alias_and_validation_alias_fast_path_fallbacks(
        self, columns: dict[str, list[int]], expected: int
    ) -> None:
        """The fast path falls back from the alias to the validation alias to the field name."""
        batch = pa.record_batch(columns)
        reference = AliasAndValidationAliasModel.model_construct(**batch.to_pylist()[0])
        assert reference.x == expected
        results = ArrowModelConverter(AliasAndValidationAliasModel).convert(batch)
        assert results[0].x == expected

    @pytest.mark.parametrize("columns", [{"A": [1]}, {"x": [3]}])
    def test_alias_and_validation_alias_validated_reads_validation_alias_only(
        self, columns: dict[str, list[int]]
    ) -> None:
        """Validation ignores ``alias`` once ``validation_alias`` is set, so neither counts."""
        batch = pa.record_batch(columns)
        with pytest.raises(ValueError, match="'V'"):
            ArrowModelConverter(AliasAndValidationAliasModel, validate=True).convert(batch)

    @pytest.mark.parametrize("validate", [False, True])
    def test_alias_and_validation_alias_by_name(self, validate: bool) -> None:
        """With ``validate_by_name``, validation reads the field name after the validation alias."""
        model = AliasAndValidationAliasByNameModel
        for columns in ({"A": [1], "x": [3]}, {"V": [2], "x": [3]}):
            batch = pa.record_batch(columns)
            row = batch.to_pylist()[0]
            expected = model.model_validate(row) if validate else model.model_construct(**row)
            results = ArrowModelConverter(model, validate=validate).convert(batch)
            assert results[0].x == expected.x

    @pytest.mark.parametrize("validate", [False, True])
    def test_column_read_by_two_fields(self, validate: bool) -> None:
        """
        A column two fields look for goes where Pydantic sends it.

        Validation gives it to both fields; ``model_construct`` gives it to the first
        field only (it pops the keyword), so ``b`` keeps its default.
        """
        batch = pa.record_batch({"b": [7]})
        row = batch.to_pylist()[0]
        model = SharedColumnModel
        expected = model.model_validate(row) if validate else model.model_construct(**row)
        results = ArrowModelConverter(model, validate=validate).convert(batch)
        assert (
            results[0].model_dump()
            == expected.model_dump()
            == ({"a": 7, "b": 7} if validate else {"a": 7, "b": 0})
        )
        assert results[0].model_fields_set == expected.model_fields_set

    @pytest.mark.parametrize("validate", [False, True])
    def test_missing_column_read_by_two_fields_raises(self, validate: bool) -> None:
        """
        A required field whose alias is another field's name still counts as missing.

        The old ``{column: field}`` map kept only one field per column name, so the
        required ``a`` (alias ``b``) went unchecked and no ``ValueError`` was raised.
        """
        batch = pa.record_batch({"z": [1]})
        with pytest.raises(ValueError, match=r"missing required columns: \['b'\]\."):
            ArrowModelConverter(SharedColumnModel, validate=validate).convert(batch)

    def test_missing_column_named_once_for_two_fields(self) -> None:
        """Two required fields looking for one absent column name it once in the error."""

        class BothRequired(BaseModel):
            a: int = Field(alias="b")
            b: int

        batch = pa.record_batch({"z": [1]})
        with pytest.raises(ValueError, match=r"missing required columns: \['b'\]\."):
            ArrowModelConverter(BothRequired, validate=True).convert(batch)

    @pytest.mark.parametrize("validate", [False, True])
    def test_column_taken_by_earlier_required_field(self, validate: bool) -> None:
        """
        On the fast path a required field whose only column an earlier field took is left out.

        ``model_construct`` pops ``b`` for ``a``, so ``b`` is not set and no error is raised;
        validation reads ``b`` for both fields.
        """

        class BothRequired(BaseModel):
            a: int = Field(alias="b")
            b: int

        batch = pa.record_batch({"b": [7]})
        row = batch.to_pylist()[0]
        expected = (
            BothRequired.model_validate(row) if validate else BothRequired.model_construct(**row)
        )
        result = ArrowModelConverter(BothRequired, validate=validate).convert(batch)[0]
        assert result.__dict__ == expected.__dict__ == ({"a": 7, "b": 7} if validate else {"a": 7})
        assert result.model_fields_set == expected.model_fields_set

    def test_struct_column_read_by_two_fields_validated(self) -> None:
        """
        On the validated path a Struct column two fields read takes the model of either.

        ``a`` reads ``b`` as a dict, ``b`` as ``Inner``; the Struct still needs ``Inner`` to
        be converted, whichever field comes first.
        """

        class Inner(BaseModel):
            v: int

        class DictFirst(BaseModel):
            a: dict[str, Any] = Field(alias="b")
            b: Inner

        batch = pa.record_batch({"b": pa.array([{"v": 1}])})
        expected = DictFirst.model_validate(batch.to_pylist()[0])
        result = ArrowModelConverter(DictFirst, validate=True).convert(batch)[0]
        assert result.model_dump() == expected.model_dump() == {"a": {"v": 1}, "b": {"v": 1}}

    @pytest.mark.parametrize("validate", [False, True])
    def test_duplicated_lookup_column_does_not_fall_back(self, validate: bool) -> None:
        """
        A field whose preferred column name is duplicated does not read a later name instead.

        Pydantic would read the duplicated ``userId`` (``to_pylist`` keeps the last one), so
        reading ``user_id`` would give a different value; the field counts as missing.
        """
        batch = pa.RecordBatch.from_arrays(
            [pa.array([1]), pa.array([2]), pa.array([3])], names=["userId", "userId", "user_id"]
        )
        with pytest.raises(ValueError, match=r"missing required columns: \['userId'\]"):
            ArrowModelConverter(PopulateByNameModel, validate=validate).convert(batch)

    def test_duplicated_lookup_after_taken_column_raises(self) -> None:
        """
        A duplicated lookup name stops the walk even after an earlier name was taken.

        ``a`` takes ``A``; ``b`` then meets the duplicated ``V``, which ``model_construct``
        would read. arrowmodel cannot pick a duplicate, so the required ``b`` is reported
        missing (naming ``V``) rather than silently left out.
        """

        class TakenThenDuplicated(BaseModel):
            a: int = Field(alias="A")
            b: int = Field(alias="A", validation_alias="V")

        batch = pa.RecordBatch.from_arrays(
            [pa.array([1]), pa.array([2]), pa.array([3])], names=["A", "V", "V"]
        )
        with pytest.raises(ValueError, match=r"missing required columns: \['V'\]"):
            ArrowModelConverter(TakenThenDuplicated).convert(batch)

    def test_alias_path_raises(self) -> None:
        """AliasPath raises NotImplementedError at init."""
        with pytest.raises(NotImplementedError, match="AliasPath"):
            ArrowModelConverter(AliasPathModel)

    def test_alias_choices_raises(self) -> None:
        """AliasChoices raises NotImplementedError at init."""
        with pytest.raises(NotImplementedError, match="AliasChoices"):
            ArrowModelConverter(AliasChoicesModel)

    def test_alias_generator_raises(self) -> None:
        """AliasGenerator raises NotImplementedError at init."""
        with pytest.raises(NotImplementedError, match="AliasGenerator"):
            ArrowModelConverter(AliasGeneratorModel)


class TestSchemaValidation:
    """End-to-end tests for schema validation behavior."""

    def test_missing_required_field_raises(self) -> None:
        """Convert with batch missing required field raises ValueError."""
        batch = pa.record_batch({"id": [1, 2]})
        converter = ArrowModelConverter(MixedModel)
        with pytest.raises(ValueError, match="missing required columns"):
            converter.convert(batch)

    def test_missing_multiple_fields_lists_all(self) -> None:
        """The ValueError lists every missing required column, in field order."""
        batch = pa.record_batch({"wrong": [1, 2]})
        converter = ArrowModelConverter(MixedModel)
        with pytest.raises(
            ValueError, match=r"missing required columns: \['id', 'name', 'score', 'active'\]"
        ):
            converter.convert(batch)

    def test_optional_field_missing_uses_default(self) -> None:
        """Optional fields missing from Arrow use Pydantic defaults."""
        batch = pa.record_batch({"id": [1, 2]})
        results = ArrowModelConverter(OptionalFieldModel).convert(batch)
        assert len(results) == 2
        assert results[0].id == 1
        assert results[0].name == "default_name"
        assert results[0].score is None

    def test_extra_columns_ignored(self) -> None:
        """Extra Arrow columns not in model are silently ignored."""
        batch = pa.record_batch(
            {
                "id": [1],
                "name": ["a"],
                "score": [1.0],
                "active": [True],
                "extra_col": [999],
            }
        )
        results = ArrowModelConverter(MixedModel).convert(batch)
        assert len(results) == 1
        assert results[0].id == 1
        assert not hasattr(results[0], "extra_col")


# ---------------------------------------------------------------------------
# Table input and model_convert
# ---------------------------------------------------------------------------


class TestTableInput:
    """Tests for accepting a pyarrow Table as input."""

    def test_table_conversion(self) -> None:
        """Table with single batch converts correctly."""
        table = pa.table(
            {
                "id": [1, 2, 3],
                "name": ["a", "b", "c"],
                "score": [1.0, 2.0, 3.0],
                "active": [True, False, True],
            }
        )
        results = ArrowModelConverter(MixedModel).convert(table)
        assert len(results) == 3
        assert results[0].id == 1
        assert results[0].name == "a"
        assert results[2].active is True

    def test_multi_batch_table(self) -> None:
        """Table with multiple batches processes all rows."""
        batch1 = pa.record_batch(
            {"id": [1, 2], "name": ["a", "b"], "score": [1.0, 2.0], "active": [True, False]}
        )
        batch2 = pa.record_batch({"id": [3], "name": ["c"], "score": [3.0], "active": [True]})
        batch3 = pa.record_batch(
            {
                "id": [4, 5, 6],
                "name": ["d", "e", "f"],
                "score": [4.0, 5.0, 6.0],
                "active": [False, True, False],
            }
        )
        table = pa.Table.from_batches([batch1, batch2, batch3])
        results = ArrowModelConverter(MixedModel).convert(table)
        assert len(results) == 6
        assert results[0].id == 1
        assert results[2].id == 3
        assert results[5].id == 6
        assert results[5].name == "f"

    def test_empty_table(self) -> None:
        """Empty Table returns empty list."""
        table = pa.table(
            {
                "id": pa.array([], type=pa.int64()),
                "name": pa.array([], type=pa.string()),
                "score": pa.array([], type=pa.float64()),
                "active": pa.array([], type=pa.bool_()),
            }
        )
        results = ArrowModelConverter(MixedModel).convert(table)
        assert results == []

    def test_table_with_aliases(self) -> None:
        """Table conversion respects alias resolution."""
        table = pa.table({"userId": [1, 2], "displayName": ["a", "b"]})
        results = ArrowModelConverter(ValidationAliasModel).convert(table)
        assert len(results) == 2
        assert results[0].user_id == 1
        assert results[1].display_name == "b"


class TestModelConvert:
    """Tests for model_convert convenience function."""

    def test_model_convert_record_batch(self) -> None:
        """model_convert works with RecordBatch."""
        batch = pa.record_batch(
            {"id": [1, 2], "name": ["a", "b"], "score": [1.0, 2.0], "active": [True, False]}
        )
        results = model_convert(MixedModel, batch)
        assert len(results) == 2
        assert results[0].id == 1
        assert isinstance(results[0], MixedModel)

    def test_model_convert_table(self) -> None:
        """model_convert works with Table."""
        table = pa.table(
            {
                "id": [1, 2, 3],
                "name": ["a", "b", "c"],
                "score": [1.0, 2.0, 3.0],
                "active": [True, False, True],
            }
        )
        results = model_convert(MixedModel, table)
        assert len(results) == 3
        assert results[2].name == "c"
        assert isinstance(results[0], MixedModel)

    def test_model_convert_validated_record_batch(self) -> None:
        """model_convert(validate=True) works with RecordBatch."""
        batch = pa.record_batch(
            {"id": [1, 2], "name": ["a", "b"], "score": [1.0, 2.0], "active": [True, False]}
        )
        results = model_convert(MixedModel, batch, validate=True)
        assert len(results) == 2
        assert results[0].id == 1
        assert results[1].name == "b"
        assert isinstance(results[0], MixedModel)

    def test_model_convert_validated_table(self) -> None:
        """model_convert(validate=True) works with Table."""
        table = pa.table(
            {
                "id": [1, 2, 3],
                "name": ["a", "b", "c"],
                "score": [1.0, 2.0, 3.0],
                "active": [True, False, True],
            }
        )
        results = model_convert(MixedModel, table, validate=True)
        assert len(results) == 3
        assert results[0].id == 1
        assert results[2].name == "c"
        assert isinstance(results[0], MixedModel)


# ---------------------------------------------------------------------------
# Temporal, dictionary, and null types
# ---------------------------------------------------------------------------


class DateModel(BaseModel):
    event_date: datetime.date | None = None


class TimestampModel(BaseModel):
    created_at: datetime.datetime | None = None


class DurationModel(BaseModel):
    elapsed: datetime.timedelta | None = None


class DictStringModel(BaseModel):
    category: str


class DictIntModel(BaseModel):
    code: int


class NullFieldModel(BaseModel):
    id: int
    nothing: None = None


class TestTemporalTypes:
    """Tests for temporal type conversions."""

    def test_date32(self, date32_batch: pa.RecordBatch) -> None:
        """Date32 column produces datetime.date values."""
        results = ArrowModelConverter(DateModel).convert(date32_batch)
        assert len(results) == 3
        assert results[0].event_date == datetime.date(2024, 1, 15)
        assert results[1].event_date is None
        assert results[2].event_date == datetime.date(2020, 6, 30)
        assert isinstance(results[0].event_date, datetime.date)

    def test_timestamp_naive_microsecond(self, timestamp_us_batch: pa.RecordBatch) -> None:
        """Timestamp(us, None) produces naive datetime.datetime."""
        results = ArrowModelConverter(TimestampModel).convert(timestamp_us_batch)
        assert len(results) == 3
        created_at = results[0].created_at
        assert created_at is not None
        assert created_at == datetime.datetime(2024, 1, 15, 10, 30, 0, 123456)
        assert created_at.tzinfo is None
        assert results[1].created_at is None
        assert results[2].created_at == datetime.datetime(2020, 6, 30, 23, 59, 59, 999999)

    def test_timestamp_naive_second(self) -> None:
        """Timestamp(s, None) produces naive datetime with zero microseconds."""
        batch = pa.record_batch(
            {
                "created_at": pa.array(
                    [datetime.datetime(2024, 1, 15, 10, 30, 0)],
                    type=pa.timestamp("s"),
                ),
            }
        )
        results = ArrowModelConverter(TimestampModel).convert(batch)
        created_at = results[0].created_at
        assert created_at is not None
        assert created_at == datetime.datetime(2024, 1, 15, 10, 30, 0)
        assert created_at.microsecond == 0

    def test_timestamp_aware(self) -> None:
        """Timestamp with UTC timezone produces aware datetime."""
        batch = pa.record_batch(
            {
                "created_at": pa.array(
                    [datetime.datetime(2024, 1, 15, 10, 30, 0)],
                    type=pa.timestamp("us", tz="UTC"),
                ),
            }
        )
        results = ArrowModelConverter(TimestampModel).convert(batch)
        created_at = results[0].created_at
        assert created_at is not None
        assert created_at == datetime.datetime(2024, 1, 15, 10, 30, tzinfo=ZoneInfo("UTC"))
        assert created_at.tzinfo == ZoneInfo("UTC")

    def test_timestamp_aware_iana(self, timestamp_tz_batch: pa.RecordBatch) -> None:
        """Timestamp with IANA timezone preserves both the zone and the instant."""
        results = ArrowModelConverter(TimestampModel).convert(timestamp_tz_batch)
        assert results[0].created_at is not None
        assert results[0].created_at.tzinfo == ZoneInfo("America/New_York")
        # The absolute instant must match what pyarrow itself materializes --
        # attaching the zone to the UTC wall-clock (instead of converting the
        # instant into the zone) would silently shift the time by the offset.
        expected = timestamp_tz_batch.to_pylist()[0]["created_at"]
        assert results[0].created_at == expected
        assert results[0].created_at.astimezone(datetime.UTC) == expected.astimezone(datetime.UTC)

    @pytest.mark.parametrize("validate", [False, True])
    @pytest.mark.parametrize("zone", ["+05:30", "-03:30", "+00:00"])
    def test_timestamp_fixed_offset(self, zone: str, validate: bool) -> None:
        """Preserve both the instant and the local clock for numeric offsets."""
        batch = pa.record_batch({"created_at": pa.array([0], type=pa.timestamp("us", tz=zone))})
        expected = batch.to_pylist()[0]["created_at"]
        actual = model_convert(TimestampModel, batch, validate=validate)[0].created_at
        assert actual is not None
        assert actual.isoformat() == expected.isoformat()

    def test_timestamp_aware_fast_and_validated_agree(
        self, timestamp_tz_batch: pa.RecordBatch
    ) -> None:
        """Fast and validated paths must resolve tz-aware timestamps to the same instant."""
        fast = ArrowModelConverter(TimestampModel).convert(timestamp_tz_batch)[0]
        validated = ArrowModelConverter(TimestampModel, validate=True).convert(timestamp_tz_batch)[
            0
        ]
        assert fast.created_at == validated.created_at

    def test_timestamp_aware_validated_keeps_the_zones_wall_clock(
        self, timestamp_tz_batch: pa.RecordBatch
    ) -> None:
        """
        Validated mode gives the column zone's local time and offset, not the UTC clock.

        That is what ``model_validate`` on ``to_pylist()`` gives. JSON carries an offset,
        not a zone name, so the tzinfo is a fixed offset.
        """
        expected = timestamp_tz_batch.to_pylist()[0]["created_at"]
        validated = ArrowModelConverter(TimestampModel, validate=True).convert(timestamp_tz_batch)
        created_at = validated[0].created_at
        assert created_at is not None
        assert created_at.isoformat() == expected.isoformat() == "2024-01-15T05:30:00-05:00"
        assert created_at.utcoffset() == datetime.timedelta(hours=-5)

    def test_timestamp_aware_validated_offset_with_seconds_goes_as_utc(self) -> None:
        """
        Validated mode sends an instant whose zone offset has seconds as UTC.

        Pydantic cannot parse an offset with seconds, such as Kolkata's 1900 offset (+05:21:10,
        Madras time, until 1906), so those instants keep the instant and lose the local clock.
        """
        instant = datetime.datetime(1900, 6, 1, 12, 0, tzinfo=datetime.UTC)
        batch = pa.record_batch(
            {"created_at": pa.array([instant], type=pa.timestamp("us", tz="Asia/Kolkata"))}
        )
        local = batch.to_pylist()[0]["created_at"]
        assert local.utcoffset().total_seconds() % 60 != 0  # the case under test
        fast = ArrowModelConverter(TimestampModel).convert(batch)[0]
        validated = ArrowModelConverter(TimestampModel, validate=True).convert(batch)[0]
        fast, validated = fast.created_at, validated.created_at
        assert fast == validated == instant
        assert fast is not None and fast.utcoffset() == local.utcoffset()
        assert validated is not None and validated.utcoffset() == datetime.timedelta(0)

    @pytest.mark.parametrize(
        ("instant", "zone"),
        [
            (datetime.datetime(9999, 12, 31, 23, 0, tzinfo=datetime.UTC), "Asia/Kolkata"),
            (datetime.datetime(1, 1, 1, 0, 0, tzinfo=datetime.UTC), "America/New_York"),
        ],
    )
    def test_timestamp_aware_validated_outside_datetime_range_goes_as_utc(
        self, instant: datetime.datetime, zone: str
    ) -> None:
        """Validated mode sends an instant whose local time is past year 1 or 9999 as UTC."""
        batch = pa.record_batch(
            {"created_at": pa.array([instant], type=pa.timestamp("us", tz=zone))}
        )
        validated = ArrowModelConverter(TimestampModel, validate=True).convert(batch)[0]
        assert validated.created_at == instant
        assert validated.created_at is not None
        assert validated.created_at.utcoffset() == datetime.timedelta(0)

    @pytest.mark.parametrize("zone", ["UTC", "Etc/UTC"])
    def test_timestamp_utc_validated(self, zone: str) -> None:
        """Validated mode sends a UTC column's instants as UTC, as the fast path gives them."""
        instant = datetime.datetime(2024, 1, 15, 10, 30, 0, 123456, tzinfo=datetime.UTC)
        batch = pa.record_batch(
            {"created_at": pa.array([instant, None], type=pa.timestamp("us", tz=zone))}
        )
        fast = ArrowModelConverter(TimestampModel).convert(batch)
        validated = ArrowModelConverter(TimestampModel, validate=True).convert(batch)
        assert [m.created_at for m in validated] == [instant, None]
        for f, v in zip(fast, validated, strict=True):
            f_at, v_at = f.created_at, v.created_at
            assert (f_at.isoformat() if f_at else None) == (v_at.isoformat() if v_at else None)

    def test_nanosecond_truncation(self, timestamp_ns_batch: pa.RecordBatch) -> None:
        """Nanosecond timestamp truncates to microsecond precision."""
        results = ArrowModelConverter(TimestampModel).convert(timestamp_ns_batch)
        # 1705312200123456789 ns: the trailing 789 ns are dropped, not rounded up.
        assert [r.created_at for r in results] == [datetime.datetime(2024, 1, 15, 9, 50, 0, 123456)]

    def test_duration(self, duration_batch: pa.RecordBatch) -> None:
        """Duration(us) produces datetime.timedelta values."""
        results = ArrowModelConverter(DurationModel).convert(duration_batch)
        assert len(results) == 3
        assert results[0].elapsed == datetime.timedelta(hours=1)
        assert results[1].elapsed is None
        assert results[2].elapsed == datetime.timedelta(seconds=1)


class TestDictionaryType:
    """Tests for dictionary-encoded column decoding."""

    def test_dictionary_string(self, dict_string_batch: pa.RecordBatch) -> None:
        """Dictionary(Int32, Utf8) resolves to str values."""
        results = ArrowModelConverter(DictStringModel).convert(dict_string_batch)
        assert len(results) == 3
        assert results[0].category == "a"
        assert results[1].category == "b"
        assert results[2].category == "a"
        assert isinstance(results[0].category, str)

    def test_dictionary_int(self, dict_int_batch: pa.RecordBatch) -> None:
        """Dictionary(Int8, Int64) resolves to int values."""
        results = ArrowModelConverter(DictIntModel).convert(dict_int_batch)
        assert len(results) == 3
        assert results[0].code == 100
        assert results[1].code == 200
        assert results[2].code == 100

    def test_dictionary_with_nulls(self) -> None:
        """Dictionary column with null entries produces None."""

        class DictNullableModel(BaseModel):
            category: str | None = None

        batch = pa.record_batch(
            {
                "category": pa.array(["a", None, "b"]).dictionary_encode(),
            }
        )
        results = ArrowModelConverter(DictNullableModel).convert(batch)
        assert len(results) == 3
        assert results[0].category == "a"
        assert results[1].category is None
        assert results[2].category == "b"

    @pytest.mark.parametrize("validate", [False, True])
    def test_dictionary_inside_a_list(self, validate: bool) -> None:
        """A list of dictionary-encoded strings decodes like a list of strings."""

        class TagsModel(BaseModel):
            tags: list[str | None] | None = None

        values = cast("pa.Array[Any]", pa.array(["a", None, "b", "a"]).dictionary_encode())
        batch = pa.record_batch({"tags": pa.ListArray.from_arrays([0, 2, 2, 4], values)})
        results = ArrowModelConverter(TagsModel, validate=validate).convert(batch)
        assert [r.tags for r in results] == [["a", None], [], ["b", "a"]]

    @pytest.mark.parametrize("validate", [False, True])
    def test_dictionary_inside_a_struct(self, validate: bool) -> None:
        """A dictionary-encoded struct member decodes like a plain one."""

        class Inner(BaseModel):
            label: str | None = None
            n: int | None = None

        class Outer(BaseModel):
            inner: Inner | None = None

        labels = cast("pa.Array[Any]", pa.array(["x", None, "y"]).dictionary_encode())
        struct = pa.StructArray.from_arrays([labels, pa.array([1, 2, 3])], ["label", "n"])
        results = ArrowModelConverter(Outer, validate=validate).convert(
            pa.record_batch({"inner": struct})
        )
        assert [r.inner for r in results] == [
            Inner(label="x", n=1),
            Inner(label=None, n=2),
            Inner(label="y", n=3),
        ]

    @pytest.mark.parametrize("validate", [False, True])
    def test_dictionary_inside_a_map(self, validate: bool) -> None:
        """Dictionary-encoded map values decode like plain ones."""

        class Row(BaseModel):
            tags: list[tuple[str, str | None]] | None = None

        values = cast("pa.Array[Any]", pa.array(["x", "y", None]).dictionary_encode())
        tags = cast(
            "pa.Array[Any]",
            pa.MapArray.from_arrays(
                pa.array([0, 2, 3], pa.int32()), pa.array(["a", "b", "c"]), values
            ),
        )
        results = ArrowModelConverter(Row, validate=validate).convert(
            pa.record_batch({"tags": tags})
        )
        assert [r.tags for r in results] == [[("a", "x"), ("b", "y")], [("c", None)]]

    @pytest.mark.parametrize("validate", [False, True])
    def test_dictionary_inside_a_fixed_size_list(self, validate: bool) -> None:
        """A fixed-size list of dictionary-encoded values decodes like a plain one."""

        class Row(BaseModel):
            pair: list[str | None] | None = None

        values = cast("pa.Array[Any]", pa.array(["x", None, "y", "x"]).dictionary_encode())
        pairs = cast("pa.Array[Any]", pa.FixedSizeListArray.from_arrays(values, 2))
        results = ArrowModelConverter(Row, validate=validate).convert(
            pa.record_batch({"pair": pairs})
        )
        assert [r.pair for r in results] == [["x", None], ["y", "x"]]

    @pytest.mark.parametrize("validate", [False, True])
    def test_polars_list_of_categorical(self, validate: bool) -> None:
        """Polars exports List(Categorical) with UInt32 keys and view strings."""
        pl = pytest.importorskip("polars")

        class Row(BaseModel):
            labels: list[str | None] | None = None

        frame = pl.DataFrame(
            {"labels": [["a", "b"], None, ["b", None]]},
            schema={"labels": pl.List(pl.Categorical)},
        )
        results = ArrowModelConverter(Row, validate=validate).convert(frame)
        assert [r.labels for r in results] == frame.to_dict(as_series=False)["labels"]

    @pytest.mark.parametrize("validate", [False, True])
    def test_invalid_nested_dictionary_raises(self, validate: bool) -> None:
        """
        A nested dictionary key past the dictionary's end raises ValueError, not a panic.

        pyarrow builds one: a struct with a dictionary member and only a null row gets key 0
        into an empty dictionary.
        """

        class Inner(BaseModel):
            a: str | None = None

        class Outer(BaseModel):
            inner: Inner | None = None

        struct = pa.array([None], type=pa.struct([("a", pa.dictionary(pa.int32(), pa.string()))]))
        with pytest.raises(ValueError, match="Invalid Arrow data"):
            ArrowModelConverter(Outer, validate=validate).convert(
                pa.record_batch({"inner": struct})
            )


class TestNullType:
    """Tests for null type column handling."""

    def test_null_type(self) -> None:
        """Null type column produces None for every row."""
        batch = pa.record_batch(
            {
                "id": pa.array([1, 2, 3], type=pa.int64()),
                "nothing": pa.array([None, None, None], type=pa.null()),
            }
        )
        results = ArrowModelConverter(NullFieldModel).convert(batch)
        assert len(results) == 3
        assert results[0].id == 1
        assert results[0].nothing is None
        assert results[1].id == 2
        assert results[1].nothing is None
        assert results[2].id == 3
        assert results[2].nothing is None

    def test_null_type_all_rows_none(self) -> None:
        """Every row in a null-typed column returns None."""
        batch = pa.record_batch(
            {
                "id": pa.array([10, 20], type=pa.int64()),
                "nothing": pa.array([None, None], type=pa.null()),
            }
        )
        results = ArrowModelConverter(NullFieldModel).convert(batch)
        assert len(results) == 2
        for result in results:
            assert result.nothing is None


# ---------------------------------------------------------------------------
# List, LargeList, and Struct types
# ---------------------------------------------------------------------------


class AddressModel(BaseModel):
    city: str
    zip_code: int


class PersonModel(BaseModel):
    name: str
    address: AddressModel | None = None


class ListIntModel(BaseModel):
    values: list[int] | None = None


class ListStrModel(BaseModel):
    tags: list[str]


class NestedListModel(BaseModel):
    matrix: list[list[int]] | None = None


class InnerModel(BaseModel):
    x: int


class OuterModel(BaseModel):
    inner: InnerModel | None = None


class PolylineModel(BaseModel):
    """A model whose field is a list of nested models."""

    points: list[InnerModel] | None = None


class GridModel(BaseModel):
    """A model whose field is a list of lists of nested models."""

    cells: list[list[InnerModel]] | None = None


class ShapeModel(BaseModel):
    """A model whose struct field itself contains a list of nested models."""

    outline: PolylineModel | None = None


class TestListTypes:
    """Tests for List and LargeList type conversions."""

    def test_list_int(self, list_int_batch: pa.RecordBatch) -> None:
        """List(Int64) produces Python lists of ints."""
        results = ArrowModelConverter(ListIntModel).convert(list_int_batch)
        assert len(results) == 3
        assert results[0].values == [1, 2, 3]
        assert results[1].values == [4, 5]
        assert results[2].values == [6]
        assert isinstance(results[0].values, list)

    def test_list_string(self, list_str_batch: pa.RecordBatch) -> None:
        """List(Utf8) produces Python lists of strings."""
        results = ArrowModelConverter(ListStrModel).convert(list_str_batch)
        assert len(results) == 2
        assert results[0].tags == ["a", "b"]
        assert results[1].tags == ["c"]

    def test_list_with_nulls(self) -> None:
        """Null list entries produce None."""
        batch = pa.record_batch(
            {
                "values": pa.array([[1, 2], None, [3]], type=pa.list_(pa.int64())),
            }
        )
        results = ArrowModelConverter(ListIntModel).convert(batch)
        assert len(results) == 3
        assert results[0].values == [1, 2]
        assert results[1].values is None
        assert results[2].values == [3]

    def test_list_empty_sublist(self) -> None:
        """Empty sublists produce empty Python lists."""
        batch = pa.record_batch(
            {
                "values": pa.array([[], [1]], type=pa.list_(pa.int64())),
            }
        )
        results = ArrowModelConverter(ListIntModel).convert(batch)
        assert len(results) == 2
        assert results[0].values == []
        assert results[1].values == [1]

    def test_large_list(self) -> None:
        """LargeList(Int64) produces same results as List."""
        batch = pa.record_batch(
            {
                "values": pa.array([[1, 2], [3]], type=pa.large_list(pa.int64())),
            }
        )
        results = ArrowModelConverter(ListIntModel).convert(batch)
        assert len(results) == 2
        assert results[0].values == [1, 2]
        assert results[1].values == [3]
        assert isinstance(results[0].values, list)

    def test_nested_list(self) -> None:
        """List(List(Int32)) produces nested Python lists."""
        batch = pa.record_batch(
            {
                "matrix": pa.array(
                    [[[1, 2], [3]], [[4]]],
                    type=pa.list_(pa.list_(pa.int32())),
                ),
            }
        )
        results = ArrowModelConverter(NestedListModel).convert(batch)
        assert len(results) == 2
        assert results[0].matrix == [[1, 2], [3]]
        assert results[1].matrix == [[4]]


class TestStructTypes:
    """Tests for Struct type conversions to nested Pydantic models."""

    def test_struct_basic(self, struct_batch: pa.RecordBatch) -> None:
        """Struct column produces nested Pydantic model instances."""
        results = ArrowModelConverter(PersonModel).convert(struct_batch)
        assert len(results) == 2
        assert results[0].name == "Alice"
        assert results[0].address is not None
        assert results[0].address.city == "NYC"
        assert results[0].address.zip_code == 10001
        assert isinstance(results[0].address, AddressModel)
        assert results[1].name == "Bob"
        assert results[1].address is not None
        assert results[1].address.city == "LA"
        assert results[1].address.zip_code == 90001

    def test_struct_null(self) -> None:
        """Null struct row produces None for the nested model."""
        # Create a struct array with an explicit null at row index 1
        cities = pa.array(["NYC", None, "LA"])
        zips = pa.array([10001, 0, 90001], type=pa.int32())
        struct_arr = pa.StructArray.from_arrays(
            [cities, zips],
            names=["city", "zip_code"],
            mask=pa.array([False, True, False]),  # row 1 is null struct
        )
        batch = pa.record_batch(
            {
                "name": pa.array(["Alice", "Bob", "Charlie"]),
                "address": struct_arr,
            }
        )
        results = ArrowModelConverter(PersonModel).convert(batch)
        assert len(results) == 3
        assert results[0].address is not None
        assert results[0].address.city == "NYC"
        assert results[1].address is None  # null struct -> None
        assert results[2].address is not None
        assert results[2].address.city == "LA"

    def test_struct_with_nullable_child(self) -> None:
        """Struct with nullable child fields propagates None correctly."""
        cities = pa.array(["NYC", None])
        zips = pa.array([10001, 90001], type=pa.int32())
        struct_arr = pa.StructArray.from_arrays(
            [cities, zips],
            names=["city", "zip_code"],
        )
        batch = pa.record_batch(
            {
                "name": pa.array(["Alice", "Bob"]),
                "address": struct_arr,
            }
        )
        results = ArrowModelConverter(PersonModel).convert(batch)
        assert len(results) == 2
        assert results[0].address is not None
        assert results[0].address.city == "NYC"
        # Struct is not null, but child city is null
        assert results[1].address is not None
        assert results[1].address.city is None
        assert results[1].address.zip_code == 90001

    def test_struct_nested(self) -> None:
        """Struct containing another Struct produces doubly-nested models."""
        # Build inner struct: InnerModel with field x
        inner_struct = pa.StructArray.from_arrays(
            [pa.array([10, 20], type=pa.int32())],
            names=["x"],
        )
        # Build outer struct: OuterModel with field inner
        outer_struct = pa.StructArray.from_arrays(
            [inner_struct],
            names=["inner"],
        )
        batch = pa.record_batch({"outer": outer_struct})

        class DeepModel(BaseModel):
            outer: OuterModel | None = None

        results = ArrowModelConverter(DeepModel).convert(batch)
        assert len(results) == 2
        assert results[0].outer is not None
        assert isinstance(results[0].outer, OuterModel)
        assert results[0].outer.inner is not None
        assert isinstance(results[0].outer.inner, InnerModel)
        assert results[0].outer.inner.x == 10
        second = results[1].outer
        assert second is not None and second.inner is not None
        assert second.inner.x == 20

    def test_struct_fields_set(self, struct_batch: pa.RecordBatch) -> None:
        """Nested model has correct model_fields_set (model_construct was used)."""
        results = ArrowModelConverter(PersonModel).convert(struct_batch)
        # The nested model should have been constructed via model_construct
        assert results[0].address is not None
        # model_construct sets model_fields_set to the kwargs keys
        assert results[0].address.model_fields_set == {"city", "zip_code"}

    @pytest.mark.parametrize("validate", [False, True])
    def test_struct_field_matched_by_alias(self, validate: bool) -> None:
        """A nested model inside a Struct is found when its Arrow field matches by alias."""

        class AliasedOuter(BaseModel):
            inner: InnerModel = Field(alias="Inner")

        class Top(BaseModel):
            outer: AliasedOuter

        inner = pa.StructArray.from_arrays([pa.array([10])], names=["x"])
        batch = pa.record_batch({"outer": pa.StructArray.from_arrays([inner], names=["Inner"])})
        results = ArrowModelConverter(Top, validate=validate).convert(batch)
        assert results[0].outer.inner == InnerModel(x=10)


class TestListOfModel:
    """Nested Pydantic models inside List/FixedSizeList/Map containers."""

    _POINT_STRUCT = pa.struct([("x", pa.int64())])

    @pytest.mark.parametrize("validate", [False, True])
    def test_list_of_model(self, validate: bool) -> None:
        """list[NestedModel] (Arrow List(Struct)) builds a list of model instances."""
        batch = pa.record_batch(
            {
                "points": pa.array(
                    [[{"x": 1}, {"x": 2}], None, []],
                    type=pa.list_(self._POINT_STRUCT),
                ),
            }
        )
        results = ArrowModelConverter(PolylineModel, validate=validate).convert(batch)
        # Pydantic __eq__ compares class as well as fields, so equality here also
        # confirms the elements are InnerModel instances (not raw dicts).
        assert results[0].points == [InnerModel(x=1), InnerModel(x=2)]
        assert results[1].points is None  # null list -> None
        assert results[2].points == []  # empty list -> []

    @pytest.mark.parametrize("validate", [False, True])
    def test_nested_list_of_model(self, validate: bool) -> None:
        """list[list[NestedModel]] threads the leaf model through both list layers."""
        batch = pa.record_batch(
            {
                "cells": pa.array(
                    [[[{"x": 1}], [{"x": 2}, {"x": 3}]]],
                    type=pa.list_(pa.list_(self._POINT_STRUCT)),
                ),
            }
        )
        results = ArrowModelConverter(GridModel, validate=validate).convert(batch)
        assert results[0].cells == [[InnerModel(x=1)], [InnerModel(x=2), InnerModel(x=3)]]

    @pytest.mark.parametrize("validate", [False, True])
    def test_large_list_of_model(self, validate: bool) -> None:
        """large_list[NestedModel] behaves like list[NestedModel]."""
        batch = pa.record_batch(
            {
                "points": pa.array([[{"x": 7}]], type=pa.large_list(self._POINT_STRUCT)),
            }
        )
        results = ArrowModelConverter(PolylineModel, validate=validate).convert(batch)
        assert results[0].points == [InnerModel(x=7)]

    @pytest.mark.parametrize("validate", [False, True])
    def test_fixed_size_list_of_model(self, validate: bool) -> None:
        """fixed_size_list[NestedModel] builds a list of model instances."""
        batch = pa.record_batch(
            {
                "points": pa.array(
                    [[{"x": 1}, {"x": 2}]],
                    type=pa.list_(self._POINT_STRUCT, 2),
                ),
            }
        )
        results = ArrowModelConverter(PolylineModel, validate=validate).convert(batch)
        assert results[0].points == [InnerModel(x=1), InnerModel(x=2)]

    @pytest.mark.parametrize("validate", [False, True])
    def test_struct_field_with_list_of_model(self, validate: bool) -> None:
        """A struct field that itself contains list[NestedModel] resolves recursively."""
        poly_ty = pa.struct([("points", pa.list_(self._POINT_STRUCT))])
        batch = pa.record_batch({"outline": pa.array([{"points": [{"x": 9}]}], type=poly_ty)})
        results = ArrowModelConverter(ShapeModel, validate=validate).convert(batch)
        assert results[0].outline is not None
        assert results[0].outline.points == [InnerModel(x=9)]

    def test_struct_without_model_raises_actionable_error(self) -> None:
        """A Struct column with no model annotation raises a message that names the fix."""

        class NoModel(BaseModel):
            points: list[int] | None = None  # int, not a model, but Arrow col is List(Struct)

        batch = pa.record_batch(
            {"points": pa.array([[{"x": 1}]], type=pa.list_(self._POINT_STRUCT))}
        )
        with pytest.raises(TypeError, match="has no matching"):
            ArrowModelConverter(NoModel).convert(batch)


# ---------------------------------------------------------------------------
# Validated path
# ---------------------------------------------------------------------------


class ValidatedMixedModel(BaseModel):
    id: int
    name: str
    score: float
    active: bool


class ValidatedNullableModel(BaseModel):
    id: int
    name: str | None = None
    score: float | None = None


class ValidatedDateModel(BaseModel):
    event_date: datetime.date | None = None


class ValidatedTimestampModel(BaseModel):
    created_at: datetime.datetime | None = None


class ValidatedDurationModel(BaseModel):
    elapsed: datetime.timedelta | None = None


class ValidatedListModel(BaseModel):
    values: list[int] | None = None


class ValidatedPersonModel(BaseModel):
    name: str
    address: AddressModel | None = None


class ValidatedNanModel(BaseModel):
    value: float | None = None


class ValidatedDictModel(BaseModel):
    category: str


class StrictAgeModel(BaseModel):
    age: int


class TestValidatedPath:
    """Tests for the validated conversion path."""

    def test_validated_primitives(self) -> None:
        """validate=True with primitive types produces correct model instances."""
        batch = pa.record_batch(
            {
                "id": pa.array([1, 2], type=pa.int64()),
                "name": pa.array(["alice", "bob"]),
                "score": pa.array([9.5, 8.0], type=pa.float64()),
                "active": pa.array([True, False]),
            }
        )
        converter = ArrowModelConverter(ValidatedMixedModel, validate=True)
        results = converter.convert(batch)
        assert len(results) == 2
        assert results[0].id == 1
        assert results[0].name == "alice"
        assert results[0].score == 9.5
        assert results[0].active is True
        assert results[1].id == 2
        assert results[1].name == "bob"
        assert results[1].active is False
        assert isinstance(results[0], ValidatedMixedModel)

    def test_validated_null_handling(self) -> None:
        """validate=True with null values produces None fields."""
        batch = pa.record_batch(
            {
                "id": pa.array([1, 2], type=pa.int64()),
                "name": pa.array(["alice", None]),
                "score": pa.array([9.5, None], type=pa.float64()),
            }
        )
        converter = ArrowModelConverter(ValidatedNullableModel, validate=True)
        results = converter.convert(batch)
        assert len(results) == 2
        assert results[0].name == "alice"
        assert results[0].score == 9.5
        assert results[1].name is None
        assert results[1].score is None

    def test_validated_date32(self) -> None:
        """validate=True with Date32 produces correct datetime.date."""
        batch = pa.record_batch(
            {
                "event_date": pa.array([datetime.date(2024, 1, 15), None], type=pa.date32()),
            }
        )
        converter = ArrowModelConverter(ValidatedDateModel, validate=True)
        results = converter.convert(batch)
        assert len(results) == 2
        assert results[0].event_date == datetime.date(2024, 1, 15)
        assert isinstance(results[0].event_date, datetime.date)
        assert results[1].event_date is None

    def test_validated_timestamp_naive(self) -> None:
        """validate=True with naive Timestamp produces correct datetime."""
        batch = pa.record_batch(
            {
                "created_at": pa.array(
                    [datetime.datetime(2024, 1, 15, 10, 30, 0, 123456)],
                    type=pa.timestamp("us"),
                ),
            }
        )
        converter = ArrowModelConverter(ValidatedTimestampModel, validate=True)
        results = converter.convert(batch)
        assert [r.created_at for r in results] == [
            datetime.datetime(2024, 1, 15, 10, 30, 0, 123456)
        ]

    def test_validated_timestamp_aware(self) -> None:
        """validate=True with tz-aware Timestamp produces aware datetime."""
        batch = pa.record_batch(
            {
                "created_at": pa.array(
                    [datetime.datetime(2024, 1, 15, 10, 30, 0)],
                    type=pa.timestamp("us", tz="UTC"),
                ),
            }
        )
        converter = ArrowModelConverter(ValidatedTimestampModel, validate=True)
        results = converter.convert(batch)
        assert len(results) == 1
        created_at = results[0].created_at
        assert created_at == datetime.datetime(2024, 1, 15, 10, 30, tzinfo=ZoneInfo("UTC"))
        assert created_at is not None
        assert created_at.utcoffset() == datetime.timedelta(0)

    def test_validated_duration(self) -> None:
        """validate=True with Duration produces correct timedelta."""
        batch = pa.record_batch(
            {
                "elapsed": pa.array([3600000000, None, 1000000], type=pa.duration("us")),
            }
        )
        converter = ArrowModelConverter(ValidatedDurationModel, validate=True)
        results = converter.convert(batch)
        assert len(results) == 3
        assert results[0].elapsed == datetime.timedelta(hours=1)
        assert results[1].elapsed is None
        assert results[2].elapsed == datetime.timedelta(seconds=1)

    def test_validated_duration_negative(self) -> None:
        """
        Negative durations keep their sign, including sub-second ones.

        A sub-second negative duration (e.g. -500ms) has whole seconds == 0, so
        the ISO-8601 serialization must derive the sign from the full delta, not
        from the truncated seconds component.
        """
        batch = pa.record_batch(
            {
                "elapsed": pa.array([-500000, -1500000, -3600000000], type=pa.duration("us")),
            }
        )
        results = ArrowModelConverter(ValidatedDurationModel, validate=True).convert(batch)
        assert results[0].elapsed == datetime.timedelta(microseconds=-500000)
        assert results[1].elapsed == datetime.timedelta(seconds=-1, microseconds=-500000)
        assert results[2].elapsed == datetime.timedelta(hours=-1)

    def test_validated_list(self) -> None:
        """validate=True with List(Int64) produces correct Python lists."""
        batch = pa.record_batch(
            {
                "values": pa.array([[1, 2, 3], None, [4]], type=pa.list_(pa.int64())),
            }
        )
        converter = ArrowModelConverter(ValidatedListModel, validate=True)
        results = converter.convert(batch)
        assert len(results) == 3
        assert results[0].values == [1, 2, 3]
        assert results[1].values is None
        assert results[2].values == [4]

    def test_validated_struct(self) -> None:
        """validate=True with Struct produces correct nested model."""
        struct_arr = pa.StructArray.from_arrays(
            [pa.array(["NYC", "LA"]), pa.array([10001, 90001], type=pa.int32())],
            names=["city", "zip_code"],
        )
        batch = pa.record_batch({"name": pa.array(["Alice", "Bob"]), "address": struct_arr})
        converter = ArrowModelConverter(ValidatedPersonModel, validate=True)
        results = converter.convert(batch)
        assert len(results) == 2
        assert results[0].name == "Alice"
        assert results[0].address is not None
        assert results[0].address.city == "NYC"
        assert results[0].address.zip_code == 10001
        assert isinstance(results[0].address, AddressModel)

    def test_validated_table(self) -> None:
        """validate=True with Table input processes all batches."""
        batch1 = pa.record_batch(
            {
                "id": pa.array([1, 2], type=pa.int64()),
                "name": pa.array(["a", "b"]),
                "score": pa.array([1.0, 2.0], type=pa.float64()),
                "active": pa.array([True, False]),
            }
        )
        batch2 = pa.record_batch(
            {
                "id": pa.array([3], type=pa.int64()),
                "name": pa.array(["c"]),
                "score": pa.array([3.0], type=pa.float64()),
                "active": pa.array([True]),
            }
        )
        table = pa.Table.from_batches([batch1, batch2])
        converter = ArrowModelConverter(ValidatedMixedModel, validate=True)
        results = converter.convert(table)
        assert len(results) == 3
        assert results[0].id == 1
        assert results[2].id == 3

    def test_validated_dict_column(self) -> None:
        """validate=True with dictionary-encoded column works correctly."""
        batch = pa.record_batch({"category": pa.array(["a", "b", "a"]).dictionary_encode()})
        converter = ArrowModelConverter(ValidatedDictModel, validate=True)
        results = converter.convert(batch)
        assert len(results) == 3
        assert results[0].category == "a"
        assert results[1].category == "b"
        assert results[2].category == "a"

    def test_validated_nan_produces_none(self) -> None:
        """Float NaN in validated mode produces None (not crash)."""
        batch = pa.record_batch(
            {"value": pa.array([float("nan"), 1.5, float("inf")], type=pa.float64())}
        )
        converter = ArrowModelConverter(ValidatedNanModel, validate=True)
        results = converter.convert(batch)
        assert len(results) == 3
        assert results[0].value is None  # NaN -> null -> None
        assert results[1].value == 1.5
        assert results[2].value is None  # Infinity -> null -> None


class TestValidationErrors:
    """Invalid data raises Pydantic ValidationError."""

    def test_validation_error_wrong_type(self) -> None:
        """String values in int column with validate=True raises ValidationError."""
        batch = pa.record_batch({"age": pa.array(["not_a_number", "also_not"])})
        converter = ArrowModelConverter(StrictAgeModel, validate=True)
        with pytest.raises(ValidationError) as exc_info:
            converter.convert(batch)
        # Pydantic's own error, for the first bad row's `age`.
        errors = exc_info.value.errors()
        assert [(e["type"], e["loc"], e["input"]) for e in errors] == [
            ("int_parsing", ("age",), "not_a_number")
        ]

    def test_validation_error_message(self) -> None:
        """ValidationError contains useful info about the failure."""
        batch = pa.record_batch({"age": pa.array(["bad_value"])})
        converter = ArrowModelConverter(StrictAgeModel, validate=True)
        with pytest.raises(ValidationError) as exc_info:
            converter.convert(batch)
        error_str = str(exc_info.value)
        # Names the model, the field, the bad value and what was expected.
        assert "StrictAgeModel" in error_str
        assert "age" in error_str
        assert "bad_value" in error_str
        assert "Input should be a valid integer" in error_str


class TestIteratorAPI:
    """Tests for the iterator/generator API for lazy model yielding."""

    def test_iter_record_batch(self) -> None:
        """iter() yields models from RecordBatch."""
        batch = pa.record_batch(
            {
                "id": [1, 2, 3],
                "name": ["a", "b", "c"],
                "score": [1.0, 2.0, 3.0],
                "active": [True, False, True],
            }
        )
        converter = ArrowModelConverter(MixedModel)
        results = list(converter.iter(batch))
        assert len(results) == 3
        assert results[0].id == 1
        assert results[2].name == "c"
        assert isinstance(results[0], MixedModel)

    def test_iter_table(self) -> None:
        """iter() yields models from Table (multi-batch)."""
        batch1 = pa.record_batch(
            {"id": [1, 2], "name": ["a", "b"], "score": [1.0, 2.0], "active": [True, False]}
        )
        batch2 = pa.record_batch({"id": [3], "name": ["c"], "score": [3.0], "active": [True]})
        table = pa.Table.from_batches([batch1, batch2])
        converter = ArrowModelConverter(MixedModel)
        results = list(converter.iter(table))
        assert len(results) == 3
        assert results[0].id == 1
        assert results[2].id == 3

    def test_iter_is_generator(self) -> None:
        """iter() returns a generator (lazy, not pre-materialized)."""
        import types

        batch = pa.record_batch({"id": [1], "name": ["a"], "score": [1.0], "active": [True]})
        converter = ArrowModelConverter(MixedModel)
        result = converter.iter(batch)
        assert isinstance(result, types.GeneratorType)

    def test_iter_validated(self) -> None:
        """iter() respects validate=True flag."""
        batch = pa.record_batch(
            {"id": [1, 2], "name": ["a", "b"], "score": [1.0, 2.0], "active": [True, False]}
        )
        converter = ArrowModelConverter(MixedModel, validate=True)
        results = list(converter.iter(batch))
        assert len(results) == 2
        assert results[0].id == 1

    def test_model_iter_convenience(self) -> None:
        """model_iter() convenience function works."""
        from arrowmodel import model_iter

        batch = pa.record_batch(
            {"id": [1, 2], "name": ["a", "b"], "score": [1.0, 2.0], "active": [True, False]}
        )
        results = list(model_iter(MixedModel, batch))
        assert len(results) == 2
        assert results[0].id == 1
        assert isinstance(results[0], MixedModel)

    def test_model_iter_validated(self) -> None:
        """model_iter(validate=True) convenience wrapper works."""
        from arrowmodel import model_iter

        batch = pa.record_batch(
            {"id": [1, 2], "name": ["a", "b"], "score": [1.0, 2.0], "active": [True, False]}
        )
        results = list(model_iter(MixedModel, batch, validate=True))
        assert len(results) == 2
        assert results[0].id == 1
        assert results[1].name == "b"
        assert isinstance(results[0], MixedModel)

    def test_iter_empty_table(self) -> None:
        """iter() on empty Table yields nothing."""
        table = pa.table(
            {
                "id": pa.array([], type=pa.int64()),
                "name": pa.array([], type=pa.string()),
                "score": pa.array([], type=pa.float64()),
                "active": pa.array([], type=pa.bool_()),
            }
        )
        converter = ArrowModelConverter(MixedModel)
        results = list(converter.iter(table))
        assert results == []
