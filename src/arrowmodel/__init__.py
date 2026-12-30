"""Arrowmodel: dict-free conversion from Arrow buffers to Pydantic model instances."""

from __future__ import annotations

import types
import typing
from collections import Counter
from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import TYPE_CHECKING, Any, ClassVar, Generic, Protocol, Self, TypeAlias, TypeVar, cast

from pydantic import AliasChoices, AliasPath, BaseModel
from typing_extensions import override

from arrowmodel import _core as _core

if TYPE_CHECKING:
    from collections.abc import Generator, Iterator

    from pydantic.fields import FieldInfo


class ArrowArrayExportable(Protocol):
    """Anything exporting one Arrow array via the PyCapsule Interface (e.g. a RecordBatch)."""

    def __arrow_c_array__(self, requested_schema: Any = None) -> tuple[Any, Any]: ...


class ArrowStreamExportable(Protocol):
    """
    Anything exporting an Arrow stream via the PyCapsule Interface.

    For example a pyarrow ``Table`` or ``RecordBatchReader``, a Polars
    ``DataFrame``, or a nanoarrow array stream.
    """

    def __arrow_c_stream__(self, requested_schema: Any = None) -> Any: ...


class _ArrowSchemaExportable(Protocol):
    """Anything exporting an Arrow schema via the PyCapsule Interface (e.g. a pyarrow Schema)."""

    def __arrow_c_schema__(self) -> Any: ...


ArrowData: TypeAlias = ArrowArrayExportable | ArrowStreamExportable
"""The Arrow data that arrowmodel converts (a RecordBatch, Table or stream of record batches)."""

__all__ = [
    "ArrowArrayExportable",
    "ArrowData",
    "ArrowModel",
    "ArrowModelConverter",
    "ArrowStreamExportable",
    "model_convert",
    "model_iter",
    "_column_lookups",
    "_construct_plan",
    "_get_nested_model",
    "_struct_child_models",
    "_core",
]


def _get_nested_model(annotation: Any) -> type[BaseModel] | None:
    """
    Extract the nested BaseModel class from a Pydantic field annotation.

    Returns the first BaseModel found by walking the annotation's type
    arguments, which is what the Rust extractor threads into a Struct child.

    Handles:
    - Direct BaseModel subclass: ``NestedModel`` -> ``NestedModel``
    - Optional[NestedModel] (Union[NestedModel, None]) -> ``NestedModel``
    - Container of model: ``list[NestedModel]``, ``list[list[NestedModel]]``,
      ``dict[str, NestedModel]`` -> ``NestedModel`` (the leaf element model)
    - Non-model types: -> ``None``

    The returned model is only *used* when the corresponding Arrow column (or a
    child of it) is a Struct; for non-Struct columns the Rust side ignores it,
    so returning a leaf model for a container annotation is always safe.
    """
    if annotation is None:
        return None
    # Direct BaseModel subclass
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return annotation
    # Recurse into type arguments: Optional[Model], list[Model],
    # list[list[Model]], dict[str, Model], etc. Returns the first model found.
    for arg in typing.get_args(annotation):
        nested = _get_nested_model(arg)
        if nested is not None:
            return nested
    return None


def _decimal_target(model: type[BaseModel], key: str, map_index: int | None) -> bool:
    """Use exponent notation only when the JSON value feeds Decimal fields."""

    def contains_decimal(annotation: Any) -> bool:
        if annotation is Decimal:
            return True
        args = typing.get_args(annotation)
        if map_index is not None and typing.get_origin(annotation) is tuple and len(args) == 2:
            return contains_decimal(args[map_index])
        return any(contains_decimal(arg) for arg in args)

    # Inspect resolved fields directly. Nested models can have generated
    # aliases even though the top-level converter disallows alias generators.
    config = model.model_config
    by_alias = config.get("validate_by_alias", True)
    by_name = config.get("validate_by_name", config.get("populate_by_name", False))
    found = False
    for name, field in model.__pydantic_fields__.items():
        alias = field.validation_alias if by_alias else None
        if key == alias or (key == name and (alias is None or by_name)):
            # Fields sharing an alias must all accept the same JSON string.
            if not contains_decimal(field.annotation):
                return False
            found = True
    return found


def _is_mapping_annotation(annotation: Any) -> bool:
    """
    True if the annotation is (or wraps via Optional/Union) a ``dict``/``Mapping``.

    Used to give an actionable error when a mapping-typed field targets an Arrow
    ``Map`` column, which arrowmodel materialises as ``list[tuple[K, V]]`` rather
    than a ``dict`` (see :func:`_get_nested_model` for the model-threading path).
    """
    if annotation is None:
        return False
    if isinstance(annotation, type):
        return issubclass(annotation, Mapping)
    origin = typing.get_origin(annotation)
    if origin is typing.Union or origin is types.UnionType:
        return any(_is_mapping_annotation(arg) for arg in typing.get_args(annotation))
    if isinstance(origin, type):
        return issubclass(origin, Mapping)
    return False


_BASE_MODEL_CONSTRUCT: Any = BaseModel.__dict__["model_construct"].__func__


def _key_candidates(name: str, field: FieldInfo) -> Iterator[str | AliasPath]:
    """
    The keyword names ``model_construct`` tries for one field, in its order.

    The alias, then each validation alias (an ``AliasPath`` matches on the
    values rather than the name), then the field name.
    """
    if field.alias is not None:
        yield field.alias
    va = field.validation_alias
    if va is not None:
        yield from va.choices if isinstance(va, AliasChoices) else [va]
    yield name


def _struct_child_models(
    model_class: type[BaseModel], keys: list[str]
) -> list[type[BaseModel] | None]:
    """
    The nested model for each Arrow Struct field, matched to a model field by name.

    Each key goes to the field ``model_construct`` would give it (see
    :func:`_key_candidates`), so a Struct field named after an alias finds its
    model. ``None`` where no field matches or the field holds no model.
    """
    remaining = {key: index for index, key in enumerate(keys)}
    models: list[type[BaseModel] | None] = [None] * len(keys)
    for name, field in model_class.__pydantic_fields__.items():
        for candidate in _key_candidates(name, field):
            if isinstance(candidate, str) and candidate in remaining:
                models[remaining.pop(candidate)] = _get_nested_model(field.annotation)
                break
    return models


_ConstructPlan = tuple[list[tuple[str, int, Any]], bool, bool]
"""``(slots, extra_allow, post_init)`` -- see :func:`_construct_plan`."""


def _construct_plan(model_class: type[BaseModel], keys: list[str]) -> _ConstructPlan | None:
    """
    Precompute what ``model_class.model_construct(**kwargs)`` does with these keys.

    ``BaseModel.model_construct`` is pure Python: for every row it walks every
    model field, checks its alias and validation aliases against the kwargs, and
    pops values into a new ``__dict__``. Which kwarg ends up in which field
    depends only on the kwarg *names*, and every row of a column set has the same
    names, so the matching can be resolved once here. The Rust row loop then
    builds each instance directly, without calling ``model_construct``.

    Returns ``(slots, extra_allow, post_init)``, where ``slots`` lists the model
    fields in declaration order (the order ``model_construct`` fills
    ``__dict__``) as ``(field_name, key_index, field_info)``:

    - ``key_index >= 0``: the value comes from ``keys[key_index]``; the field is
      in ``model_fields_set``.
    - ``key_index == -1``: no key matches and the field has a default;
      ``field_info.get_default(call_default_factory=True, validated_data=...)``
      supplies it per row, as ``model_construct`` does.

    Required fields with no matching key are left out, as ``model_construct``
    leaves them out of ``__dict__``.

    Returns ``None`` when the model needs the real ``model_construct``: it
    overrides ``model_construct`` (``RootModel`` does), a field's validation
    alias is an ``AliasPath`` that ``model_construct`` would evaluate (the match
    depends on the values, not just the names), or unmatched keys would land in
    ``__pydantic_extra__`` or private attributes (``extra='allow'``, or a
    ``model_post_init`` hook).
    """
    construct = getattr(model_class.model_construct, "__func__", None)
    if construct is not _BASE_MODEL_CONSTRUCT:
        return None

    remaining = {key: index for index, key in enumerate(keys)}
    slots: list[tuple[str, int, Any]] = []
    for name, field in model_class.__pydantic_fields__.items():
        index: int | None = None
        for candidate in _key_candidates(name, field):
            if not isinstance(candidate, str):
                return None  # AliasPath: the match depends on the values
            if candidate in remaining:
                index = remaining.pop(candidate)
                break
        if index is not None:
            slots.append((name, index, None))
        elif not field.is_required():
            slots.append((name, -1, field))

    extra_allow = model_class.model_config.get("extra") == "allow"
    post_init = bool(model_class.__pydantic_post_init__)
    if remaining and (extra_allow or post_init):
        return None
    return slots, extra_allow, post_init


def _column_lookups(model_class: type[BaseModel], *, validate: bool) -> dict[str, list[str]]:
    """
    Map each model field to the Arrow column names it reads, first choice first.

    The fast path (``validate=False``) reads what ``model_construct`` reads from a
    ``to_pylist()`` row: the alias, then the validation alias, then the field name,
    whatever the model config (see :func:`_key_candidates`).

    The validated path reads what ``model_validate`` reads: the validation alias, or
    the alias when there is no validation alias, or the field name when the field
    has neither. ``validate_by_name`` (or ``populate_by_name``) adds the field name
    after the alias; ``validate_by_alias=False`` leaves the field name alone.

    Raises NotImplementedError for an ``AliasPath`` or ``AliasChoices`` validation
    alias, and for an ``AliasGenerator`` on the model config.
    """
    config = model_class.model_config
    if config.get("alias_generator") is not None:
        raise NotImplementedError(
            f"AliasGenerator on {model_class.__name__} is not supported. "
            "Use explicit per-field aliases instead."
        )
    by_alias = config.get("validate_by_alias", True)
    by_name = config.get("validate_by_name", False) or config.get("populate_by_name", False)

    lookups: dict[str, list[str]] = {}
    for name, field in model_class.__pydantic_fields__.items():
        va = field.validation_alias
        if isinstance(va, (AliasPath, AliasChoices)):
            raise NotImplementedError(
                f"Field {name!r} uses {type(va).__name__} as "
                "validation_alias, which is not supported."
            )
        if not validate:
            names = [key for key in _key_candidates(name, field) if isinstance(key, str)]
        else:
            alias = (va if va is not None else field.alias) if by_alias else None
            names = [name] if alias is None else [alias, name] if by_name else [alias]
        lookups[name] = list(dict.fromkeys(names))  # an alias may equal the field name
    return lookups


M = TypeVar("M", bound=BaseModel)


class ArrowModelConverter(Generic[M]):
    """
    Convert Arrow record-batch data to Pydantic model instances.

    Cross-references Arrow schema against Pydantic model fields at
    construction time (alias-aware column lookups built once) and at convert()
    time (column indices resolved per-batch schema).  The default fast path
    builds instances with ``model_construct`` semantics (no validation);
    ``validate=True`` validates each row with ``model_validate_json``.

    Extra Arrow columns are ignored. A required field with none of its
    columns raises ``ValueError`` at convert() time (on the fast path, one whose
    column an earlier field took is left out, as ``model_construct`` leaves it).
    ``AliasPath``, ``AliasChoices`` and an ``AliasGenerator`` raise
    ``NotImplementedError`` here, at construction.
    """

    def __init__(
        self,
        model_class: type[M],
        *,
        validate: bool = False,
    ) -> None:
        self._model_class = model_class
        self._validate = validate
        self._lookups: dict[str, list[str]] = _column_lookups(model_class, validate=validate)

    def _resolve_columns(
        self, schema: _ArrowSchemaExportable | Sequence[tuple[str, bool]]
    ) -> list[tuple[int, str, type[BaseModel] | None]]:
        """
        Pick the Arrow columns the conversion reads, as the Pydantic call it stands for would.

        ``schema`` is any object exporting ``__arrow_c_schema__`` (e.g. a
        pyarrow ``Schema``), or the ``(name, is_map)`` pairs of its columns.
        Column names that occur more than once are treated as absent, as
        pyarrow's ``Schema.get_field_index`` does.

        Each field reads the first of its lookup names (see :func:`_column_lookups`)
        that names a column. On the fast path a column feeds only the first field
        that reads it, as ``model_construct`` pops each keyword it uses; on the
        validated path several fields may read one column, as in validation.

        Returns ``field_specs``: list of ``(col_index, column_name, nested_model_cls)``
        for Rust, one per column read. Each row is keyed by those column names, as
        ``to_pylist()`` would key it, and each path's Pydantic call resolves those
        names to fields as it would for the ``to_pylist()`` row.
        ``nested_model_cls`` is the first model held by the annotation of a field
        reading the column (for Struct column conversion), or None.

        A field whose first present lookup name is duplicated in the schema gets
        nothing: Pydantic would read that name, so falling back to a later one
        would read the wrong column.

        Raises ValueError when a required field has none of its columns. On the
        fast path a required field whose column an earlier field took is left
        out of the instance, as ``model_construct`` leaves it out.
        Extra Arrow columns are silently ignored.
        """
        fields = (
            list(schema)
            if isinstance(schema, Sequence)
            else _core.arrow_schema_fields(cast("Any", schema))
        )
        names = [name for name, _ in fields]
        name_counts = Counter(names)
        index_of = {name: i for i, name in enumerate(names) if name_counts[name] == 1}
        # model_construct pops each keyword it uses; validation reads a key for every
        # field that names it.
        available = dict(index_of)

        field_specs: list[tuple[int, str, type[BaseModel] | None]] = []
        spec_of: dict[str, int] = {}  # column name -> its position in field_specs
        missing: list[str] = []
        for field_name, lookups in self._lookups.items():
            field_info = self._model_class.__pydantic_fields__[field_name]
            column: str | None = None
            report = lookups[0]  # the name to report if the field counts as missing
            taken = False  # an earlier field took one of this field's columns
            for key in lookups:
                if key in available:
                    column = key
                    break
                if name_counts[key] > 1:
                    # Pydantic would read this key (to_pylist keeps the last of the
                    # duplicates); falling back to a later name would read the wrong
                    # column, so the field gets nothing and counts as missing.
                    report, taken = key, False
                    break
                taken = taken or key in index_of
            if column is None:
                # A field whose column an earlier field took is left out, as
                # model_construct leaves it out; it is not reported missing.
                if field_info.is_required() and not taken:
                    missing.append(report)
                continue
            col_idx = available[column]
            if not self._validate:
                del available[column]
            # Guard: a dict/Mapping field cannot be fed from a Map column, which
            # is materialised as list[tuple[K, V]] (dict output is unsupported --
            # Map keys may be non-string or duplicated). Raise here rather than
            # silently produce a mistyped list (fast path) or a generic Pydantic
            # error (validated path).
            if _is_mapping_annotation(field_info.annotation) and fields[col_idx][1]:
                raise TypeError(
                    f"Field {field_name!r} is annotated as a mapping (dict/Mapping), "
                    f"but the Arrow column {column!r} is a Map, which arrowmodel "
                    f"materialises as a list of (key, value) pairs. Annotate the field "
                    f"as list[tuple[K, V]] instead; dict output from Map columns is not "
                    f"supported."
                )
            # Detect nested BaseModel for Struct columns. On the validated path
            # several fields may read one column: the first one with a model gives it.
            nested_model = _get_nested_model(field_info.annotation)
            if column not in spec_of:
                spec_of[column] = len(field_specs)
                field_specs.append((col_idx, column, nested_model))
            elif field_specs[spec_of[column]][2] is None and nested_model is not None:
                field_specs[spec_of[column]] = (col_idx, column, nested_model)

        if missing:
            missing = list(dict.fromkeys(missing))  # two fields may look for one column
            raise ValueError(
                f"Arrow schema is missing required columns: {missing}. Available columns: {names}"
            )

        return field_specs

    def convert(self, data: ArrowData) -> list[M]:
        """
        Convert Arrow data to a list of Pydantic model instances.

        Accepts a RecordBatch (anything exporting ``__arrow_c_array__``), or a
        Table, RecordBatchReader, Polars DataFrame or other Arrow stream
        (anything exporting ``__arrow_c_stream__``); a one-shot stream such as
        a RecordBatchReader is consumed. Extra Arrow columns are ignored.
        Raises ValueError when required fields cannot be matched, and
        TypeError for anything that is not Arrow record-batch data.
        """
        source = _core.ArrowInput(data)
        field_specs = self._resolve_columns(source.fields())
        return source.convert_all(self._model_class, field_specs, self._validate)

    def iter(self, data: ArrowData) -> Generator[M, None, None]:
        """
        Lazily yield individual model instances from Arrow data.

        Converts one record batch at a time, so only one batch's worth of
        instances is materialised at once; a RecordBatchReader or other stream
        is read batch by batch as you iterate. For a single RecordBatch,
        behaviour is equivalent to iterating over convert() results.
        """
        source = _core.ArrowInput(data)
        field_specs = self._resolve_columns(source.fields())
        while (
            batch := source.convert_next(self._model_class, field_specs, self._validate)
        ) is not None:
            yield from batch


class ArrowModel(BaseModel):
    """
    Pydantic BaseModel subclass with Arrow conversion classmethods.

    Subclasses auto-generate an ``ArrowModelConverter`` at class definition
    time (via ``__pydantic_init_subclass__``), so users can call
    ``MyModel.convert(batch)`` without manually creating a converter.

    Example::

        class User(ArrowModel):
            id: int
            name: str

        users: list[User] = User.convert(batch)

    The fast path (``model_construct``, no validation) is used by default.
    Pass ``validate=True`` to use the validated path
    (``model_validate_json``).
    """

    _arrow_converter: ClassVar[ArrowModelConverter[Any]]
    _arrow_converter_validated: ClassVar[ArrowModelConverter[Any]]

    @classmethod
    @override
    def __pydantic_init_subclass__(cls, **kwargs: Any) -> None:
        super().__pydantic_init_subclass__(**kwargs)
        # Always create the converter, even for field-less subclasses, so that
        # `.convert()` / `.iter()` return an empty/degenerate result instead of
        # raising AttributeError on a missing `_arrow_converter`.
        # __pydantic_init_subclass__ runs after Pydantic's metaclass has
        # populated model_fields, unlike __init_subclass__ which fires
        # before field resolution.
        cls._arrow_converter = ArrowModelConverter(cls, validate=False)
        # Built here too rather than on first use: a lazily cached attribute would
        # be found on the parent class through the MRO, and a subclass would then
        # convert with its parent's converter.
        cls._arrow_converter_validated = ArrowModelConverter(cls, validate=True)

    @classmethod
    def _converter(cls, validate: bool) -> ArrowModelConverter[Self]:
        """Return the converter built for this class, so typed as making its instances."""
        converter = cls._arrow_converter_validated if validate else cls._arrow_converter
        return cast("ArrowModelConverter[Self]", converter)

    @classmethod
    def convert(cls, data: ArrowData, *, validate: bool = False) -> list[Self]:
        """
        Convert Arrow data to a list of model instances.

        Args:
            data: A RecordBatch, or any Arrow stream of record batches (a
                Table, RecordBatchReader or Polars DataFrame). A one-shot
                stream such as a RecordBatchReader is consumed.
            validate: If True, use the validated path (model_validate_json).
                Defaults to False (fast path via model_construct).

        Returns:
            List of model instances.

        Raises:
            TypeError: If data is not a RecordBatch or an Arrow stream of
                record batches, or a dict field maps to an Arrow Map column.
            ValueError: If the Arrow schema is missing a required field, a
                struct array has null rows, or reading the source fails.
        """
        return cls._converter(validate).convert(data)

    @classmethod
    def iter(cls, data: ArrowData, *, validate: bool = False) -> Generator[Self, None, None]:
        """
        Lazily yield individual model instances from Arrow data.

        As with any generator, errors are raised on the first ``next()``, not
        when ``iter()`` is called.

        Args:
            data: A RecordBatch, or any Arrow stream of record batches (a
                Table, RecordBatchReader or Polars DataFrame). A stream is
                read one batch at a time as you iterate.
            validate: If True, use the validated path (model_validate_json).
                Defaults to False (fast path via model_construct).

        Yields:
            Model instances one at a time.

        Raises:
            TypeError: If data is not a RecordBatch or an Arrow stream of
                record batches, or a dict field maps to an Arrow Map column.
            ValueError: If the Arrow schema is missing a required field, a
                struct array has null rows, or reading the source fails.
        """
        yield from cls._converter(validate).iter(data)


def model_convert(
    model_class: type[M],
    data: ArrowData,
    *,
    validate: bool = False,
) -> list[M]:
    """
    One-shot conversion from Arrow data to Pydantic model instances.

    Convenience function that creates a temporary ArrowModelConverter
    and calls convert(). For repeated conversions of the same model,
    prefer creating an ArrowModelConverter instance and reusing it.
    """
    converter = ArrowModelConverter(model_class, validate=validate)
    return converter.convert(data)


def model_iter(
    model_class: type[M],
    data: ArrowData,
    *,
    validate: bool = False,
) -> Generator[M, None, None]:
    """
    Lazily yield individual model instances from Arrow data.

    Convenience function that creates a temporary ArrowModelConverter
    and calls iter(). For repeated conversions of the same model,
    prefer creating an ArrowModelConverter instance and reusing it.
    """
    converter = ArrowModelConverter(model_class, validate=validate)
    yield from converter.iter(data)
