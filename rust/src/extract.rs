use arrow_array::{
    cast::{
        as_boolean_array, as_fixed_size_list_array, as_large_list_array, as_largestring_array,
        as_list_array, as_map_array, as_primitive_array, as_string_array, as_struct_array,
        as_union_array,
    },
    types::{
        Date32Type, Date64Type, DurationMicrosecondType, DurationMillisecondType,
        DurationNanosecondType, DurationSecondType, Float16Type, Float32Type, Float64Type,
        Int16Type, Int32Type, Int64Type, Int8Type, IntervalDayTimeType, IntervalMonthDayNanoType,
        IntervalYearMonthType, Time32MillisecondType, Time32SecondType, Time64MicrosecondType,
        Time64NanosecondType, TimestampMicrosecondType, TimestampMillisecondType,
        TimestampNanosecondType, TimestampSecondType, UInt16Type, UInt32Type, UInt64Type,
        UInt8Type,
    },
    Array, ArrayRef, BinaryArray, BinaryViewArray, BooleanArray, FixedSizeBinaryArray,
    FixedSizeListArray, LargeBinaryArray, LargeListArray, LargeStringArray, ListArray, MapArray,
    StringArray, StringViewArray, StructArray, UnionArray,
};
use arrow_schema::{DataType, IntervalUnit, TimeUnit};
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyList, PyString, PyTime, PyTuple};
use serde_json::{Map, Number, Value};
use std::sync::Arc;

use crate::construct::{ModelConstructor, SharedConstructor};

type PyObject = Py<PyAny>;

/// Column extractor enum -- one variant per supported Arrow type.
/// Each variant holds a reference to the pre-downcast typed array,
/// avoiding dynamic dispatch inside the row loop.
pub enum ColumnExtractor<'a> {
    Int8(&'a arrow_array::Int8Array),
    Int16(&'a arrow_array::Int16Array),
    Int32(&'a arrow_array::Int32Array),
    Int64(&'a arrow_array::Int64Array),
    UInt8(&'a arrow_array::UInt8Array),
    UInt16(&'a arrow_array::UInt16Array),
    UInt32(&'a arrow_array::UInt32Array),
    UInt64(&'a arrow_array::UInt64Array),
    Float32(&'a arrow_array::Float32Array),
    Float64(&'a arrow_array::Float64Array),
    Boolean(&'a BooleanArray),
    Utf8(&'a StringArray),
    LargeUtf8(&'a LargeStringArray),
    // Temporal types
    Date32(&'a arrow_array::Date32Array),
    TimestampNaive(&'a dyn Array, TimeUnit),
    /// The zone object, and whether the zone is UTC (the validated path then
    /// formats the instant in Rust; see `aware_datetime_json`).
    TimestampAware(&'a dyn Array, TimeUnit, PyObject, bool),
    Duration(&'a dyn Array, TimeUnit),
    // Complex types
    /// List element extraction: stores child DataType to create temporary
    /// extractors per row's sub-array (ListArray.value(i) returns new ArrayRef).
    /// The `ModelPlan` is the element's pre-resolved nested-model plan (built
    /// once per column), threaded to the per-row child extractor so a
    /// `list[NestedModel]` (Arrow `List(Struct)`) can build model instances
    /// without any per-row Python introspection. `ModelPlan::None` for lists of
    /// scalars; nested for nested lists (`list[list[..]]`).
    List(&'a ListArray, DataType, ModelPlan),
    /// LargeList: identical to List but uses i64 offsets.
    LargeList(&'a LargeListArray, DataType, ModelPlan),
    /// Struct: child extractors (pre-built), interned field names, nested model class.
    Struct(
        &'a StructArray,
        Vec<(Py<PyString>, ColumnExtractor<'a>)>,
        SharedConstructor, // builds the nested Pydantic model instances
    ),
    // Extended scalar types
    Float16(&'a arrow_array::Float16Array),
    // Decimal variants cache the Python `decimal.Decimal` class (looked up once
    // in prepare_extractor) so the row loop avoids a per-row module import.
    // The flag selects exponent notation for Decimal fields during validation.
    Decimal128(&'a arrow_array::Decimal128Array, PyObject, bool),
    Decimal256(&'a arrow_array::Decimal256Array, PyObject, bool),
    Decimal32(&'a arrow_array::Decimal32Array, PyObject, bool),
    Decimal64(&'a arrow_array::Decimal64Array, PyObject, bool),
    // Extended temporal types
    Date64(&'a arrow_array::Date64Array),
    /// Time32 (second, millisecond) or Time64 (microsecond, nanosecond).
    Time(&'a dyn Array, TimeUnit),
    // Binary types
    Binary(&'a BinaryArray),
    LargeBinary(&'a LargeBinaryArray),
    FixedSizeBinary(&'a FixedSizeBinaryArray),
    // View types
    Utf8View(&'a StringViewArray),
    BinaryView(&'a BinaryViewArray),
    // Interval types
    IntervalYearMonth(&'a arrow_array::IntervalYearMonthArray),
    IntervalDayTime(&'a arrow_array::IntervalDayTimeArray),
    IntervalMonthDayNano(&'a arrow_array::IntervalMonthDayNanoArray),
    // Container types
    // The trailing `ModelPlan`(s) are the child elements' pre-resolved
    // nested-model plans (built once per column), threaded to the per-row child
    // extractor (as for List). Map carries a separate key-plan and value-plan.
    FixedSizeList(&'a FixedSizeListArray, DataType, ModelPlan),
    Map(&'a MapArray, DataType, DataType, ModelPlan, ModelPlan),
    // Union type
    Union(&'a UnionArray, Vec<(i8, DataType)>),
    // Null type -- always returns None
    Null,
}

/// Look up the `decimal.Decimal` class once, to be cached in a decimal
/// extractor variant and reused across all rows of the column.
fn import_decimal_cls(py: Python<'_>) -> PyResult<PyObject> {
    Ok(py.import("decimal")?.getattr("Decimal")?.unbind())
}

/// Arrow's formatter expands a negative scale into trailing zeros. Keep the
/// coefficient and exponent separate so Decimal("1E+2") retains its scale.
fn decimal_string<T: arrow_array::types::DecimalType>(
    arr: &arrow_array::PrimitiveArray<T>,
    row: usize,
    preserve_scale: bool,
) -> String {
    let scale = arr.scale();
    if preserve_scale && scale < 0 {
        format!("{}E+{}", arr.value(row), scale.unsigned_abs())
    } else {
        arr.value_as_string(row)
    }
}

/// Pre-resolved nested Pydantic model plan for a column subtree.
///
/// Built once per column by [`build_model_plan`] and threaded (by reference)
/// through the extractor construction. This mirrors the Arrow `DataType` tree so
/// the per-row rebuild of container child extractors (List/Map over a Struct)
/// does **no** Python introspection: the model class for each Struct and the
/// per-field child plans are resolved a single time up front, not once per row.
///
/// Cloning is cheap (no Python calls): each Struct's constructor is shared by
/// `Arc`. Used when an owned child plan must be stored inside a per-row-built
/// container extractor.
#[derive(Clone)]
pub enum ModelPlan {
    /// No nested model anywhere in this subtree (scalar columns, unions, etc.).
    None,
    /// A validated Decimal field needs its exponent preserved in JSON.
    PreserveDecimalScale,
    /// A Struct: its model constructor plus a per-field child plan, in Arrow
    /// field order (aligned positionally with `DataType::Struct(fields)`).
    Struct {
        constructor: SharedConstructor,
        children: Vec<ModelPlan>,
    },
    /// A single-child container (List / LargeList / FixedSizeList): the element
    /// plan.
    List(Box<ModelPlan>),
    /// A Map: the key plan and the value plan.
    Map(Box<ModelPlan>, Box<ModelPlan>),
}

/// Where a column is read during validation. A map's two children feed
/// different positions in the field's list of pairs.
#[derive(Clone, Copy)]
struct ValidationField<'a, 'py> {
    model: &'a Bound<'py, PyAny>,
    key: &'a str,
    map_index: Option<usize>,
}

/// Build the [`ModelPlan`] for a column subtree once, resolving the nested
/// Pydantic model for each Struct and the JSON format for negative-scale
/// decimals. The row loop reuses the plan without inspecting annotations.
///
/// `nested_model` is the model threaded in from the enclosing annotation (the
/// leaf model for `list[Model]`, `Some(Model)`; `None` for scalar columns).
fn build_model_plan(
    py: Python<'_>,
    data_type: &DataType,
    nested_model: Option<&PyObject>,
    validation_field: Option<ValidationField<'_, '_>>,
) -> PyResult<ModelPlan> {
    match data_type {
        DataType::Struct(fields) => {
            let model_cls = nested_model
                .ok_or_else(|| struct_no_model_err(fields))?
                .clone_ref(py);

            // Resolve each field's child model once (one Python call here, not
            // per row), matching the Arrow field names to model fields by alias
            // as model_construct does.
            let keys: Vec<&str> = fields.iter().map(|f| f.name().as_str()).collect();
            let child_models: Vec<Option<PyObject>> = py
                .import("arrowmodel")?
                .getattr("_struct_child_models")?
                .call1((model_cls.bind(py), keys.clone()))?
                .extract()?;

            let children = fields
                .iter()
                .zip(&child_models)
                .map(|(field, child_model)| {
                    build_model_plan(
                        py,
                        field.data_type(),
                        child_model.as_ref(),
                        validation_field.map(|_| ValidationField {
                            model: model_cls.bind(py),
                            key: field.name(),
                            map_index: None,
                        }),
                    )
                })
                .collect::<PyResult<Vec<ModelPlan>>>()?;
            // Resolve how to build instances from this Struct's fields once.
            let constructor = Arc::new(ModelConstructor::new(py, model_cls.bind(py), &keys)?);
            Ok(ModelPlan::Struct {
                constructor,
                children,
            })
        }
        DataType::List(field) | DataType::LargeList(field) | DataType::FixedSizeList(field, _) => {
            // The leaf model threads through container layers unchanged; it is
            // only consumed where a child resolves to a Struct.
            Ok(ModelPlan::List(Box::new(build_model_plan(
                py,
                field.data_type(),
                nested_model,
                validation_field,
            )?)))
        }
        DataType::Map(entries_field, _sorted) => {
            if let DataType::Struct(fields) = entries_field.data_type() {
                let child = |index: usize| {
                    let target = validation_field.map(|field| ValidationField {
                        map_index: Some(index),
                        ..field
                    });
                    build_model_plan(py, fields[index].data_type(), nested_model, target)
                };
                Ok(ModelPlan::Map(Box::new(child(0)?), Box::new(child(1)?)))
            } else {
                // The malformed-Map error is raised by prepare_extractor itself;
                // there is no model to resolve here.
                Ok(ModelPlan::None)
            }
        }
        DataType::Decimal32(_, scale)
        | DataType::Decimal64(_, scale)
        | DataType::Decimal128(_, scale)
        | DataType::Decimal256(_, scale)
            if *scale < 0 =>
        {
            // Pydantic accepts "1E+2" as Decimal but rejects it for int and
            // bool fields. Resolve the target once, outside the row loop.
            if let Some(field) = validation_field {
                if py
                    .import("arrowmodel")?
                    .getattr("_decimal_target")?
                    .call1((field.model, field.key, field.map_index))?
                    .is_truthy()?
                {
                    return Ok(ModelPlan::PreserveDecimalScale);
                }
            }
            Ok(ModelPlan::None)
        }
        // Scalars, temporal, binary, union, null, etc. carry no nested model.
        _ => Ok(ModelPlan::None),
    }
}

/// Owned element plan for a single-child container (List/LargeList/
/// FixedSizeList). `ModelPlan::None` when the plan carries no nested model.
fn list_element_plan(plan: &ModelPlan) -> ModelPlan {
    match plan {
        ModelPlan::List(inner) => inner.as_ref().clone(),
        _ => ModelPlan::None,
    }
}

/// Owned (key, value) plans for a Map. `(None, None)` when the plan carries no
/// nested model.
fn map_kv_plans(plan: &ModelPlan) -> (ModelPlan, ModelPlan) {
    match plan {
        ModelPlan::Map(k, v) => (k.as_ref().clone(), v.as_ref().clone()),
        _ => (ModelPlan::None, ModelPlan::None),
    }
}

/// The error raised when an Arrow Struct column has no matching Pydantic model.
fn struct_no_model_err(fields: &arrow_schema::Fields) -> PyErr {
    let field_names: Vec<&str> = fields.iter().map(|f| f.name().as_str()).collect();
    PyErr::new::<pyo3::exceptions::PyTypeError, _>(format!(
        "Arrow Struct column (fields: {field_names:?}) has no matching \
         Pydantic model. Annotate the field with a BaseModel subclass, \
         or a container of one (e.g. `MyModel`, `MyModel | None`, \
         `list[MyModel]`), so its fields can be constructed."
    ))
}

/// Downcast an Arrow column to a concrete typed array once, before the row loop.
/// Returns a ColumnExtractor variant for efficient per-row value extraction.
///
/// Dictionary columns should be pre-unpacked before calling this function.
/// See `unpack_columns` in lib.rs.
///
/// `nested_model` is `Some(model_cls)` when the column is a Struct that should
/// produce a nested Pydantic model instance. `None` for all other column types.
///
/// This is the public entry point used per column. It resolves the nested-model
/// plan once (the only Python introspection) and delegates to
/// [`prepare_extractor_with_plan`]; per-row container child extractors reuse the
/// pre-built plan and never re-enter Python.
pub fn prepare_extractor<'a>(
    py: Python<'_>,
    col: &'a dyn Array,
    data_type: &DataType,
    nested_model: Option<&PyObject>,
    validation_field: Option<(&Bound<'_, PyAny>, &str)>,
) -> PyResult<ColumnExtractor<'a>> {
    let target = validation_field.map(|(model, key)| ValidationField {
        model,
        key,
        map_index: None,
    });
    let plan = build_model_plan(py, data_type, nested_model, target)?;
    prepare_extractor_with_plan(py, col, data_type, &plan)
}

/// Build a [`ColumnExtractor`] using a pre-resolved [`ModelPlan`]. Called
/// recursively (Struct children) and per row (container children) without any
/// Python introspection — all model lookups are read from `plan`.
fn prepare_extractor_with_plan<'a>(
    py: Python<'_>,
    col: &'a dyn Array,
    data_type: &DataType,
    plan: &ModelPlan,
) -> PyResult<ColumnExtractor<'a>> {
    match data_type {
        DataType::Int8 => Ok(ColumnExtractor::Int8(as_primitive_array::<Int8Type>(col))),
        DataType::Int16 => Ok(ColumnExtractor::Int16(as_primitive_array::<Int16Type>(col))),
        DataType::Int32 => Ok(ColumnExtractor::Int32(as_primitive_array::<Int32Type>(col))),
        DataType::Int64 => Ok(ColumnExtractor::Int64(as_primitive_array::<Int64Type>(col))),
        DataType::UInt8 => Ok(ColumnExtractor::UInt8(as_primitive_array::<UInt8Type>(col))),
        DataType::UInt16 => Ok(ColumnExtractor::UInt16(as_primitive_array::<UInt16Type>(
            col,
        ))),
        DataType::UInt32 => Ok(ColumnExtractor::UInt32(as_primitive_array::<UInt32Type>(
            col,
        ))),
        DataType::UInt64 => Ok(ColumnExtractor::UInt64(as_primitive_array::<UInt64Type>(
            col,
        ))),
        DataType::Float32 => Ok(ColumnExtractor::Float32(as_primitive_array::<Float32Type>(
            col,
        ))),
        DataType::Float64 => Ok(ColumnExtractor::Float64(as_primitive_array::<Float64Type>(
            col,
        ))),
        DataType::Boolean => Ok(ColumnExtractor::Boolean(as_boolean_array(col))),
        DataType::Utf8 => Ok(ColumnExtractor::Utf8(as_string_array(col))),
        DataType::LargeUtf8 => Ok(ColumnExtractor::LargeUtf8(as_largestring_array(col))),
        DataType::Date32 => Ok(ColumnExtractor::Date32(as_primitive_array::<Date32Type>(
            col,
        ))),
        DataType::Timestamp(unit, None) => Ok(ColumnExtractor::TimestampNaive(col, *unit)),
        DataType::Timestamp(unit, Some(tz_str)) => {
            let zoneinfo = py.import("zoneinfo")?;
            let zi_cls = zoneinfo.getattr("ZoneInfo")?;
            let tz_obj: PyObject = zi_cls.call1((tz_str.as_ref(),))?.unbind();
            let utc = matches!(
                tz_str.as_ref(),
                "UTC" | "Etc/UTC" | "Etc/UCT" | "UCT" | "Zulu"
            );
            Ok(ColumnExtractor::TimestampAware(col, *unit, tz_obj, utc))
        }
        DataType::Duration(unit) => Ok(ColumnExtractor::Duration(col, *unit)),
        DataType::List(field) => {
            let arr = as_list_array(col);
            Ok(ColumnExtractor::List(
                arr,
                field.data_type().clone(),
                list_element_plan(plan),
            ))
        }
        DataType::LargeList(field) => {
            let arr = as_large_list_array(col);
            Ok(ColumnExtractor::LargeList(
                arr,
                field.data_type().clone(),
                list_element_plan(plan),
            ))
        }
        DataType::Struct(fields) => {
            // The model and each field's child plan were resolved once by
            // build_model_plan; read them here without touching Python.
            let (constructor, child_plans) = match plan {
                ModelPlan::Struct {
                    constructor,
                    children,
                } => (Arc::clone(constructor), children),
                _ => return Err(struct_no_model_err(fields)),
            };
            let struct_arr = as_struct_array(col);
            let mut children: Vec<(Py<PyString>, ColumnExtractor<'a>)> =
                Vec::with_capacity(fields.len());

            for (i, field) in fields.iter().enumerate() {
                let child_col = struct_arr.column(i);
                // child_plans is positionally aligned with fields (both walk the
                // Struct fields in order). Fall back to None defensively.
                let child_plan = child_plans.get(i).unwrap_or(&ModelPlan::None);
                let child_ext = prepare_extractor_with_plan(
                    py,
                    child_col.as_ref(),
                    field.data_type(),
                    child_plan,
                )?;
                let field_name = PyString::intern(py, field.name()).unbind();
                children.push((field_name, child_ext));
            }
            Ok(ColumnExtractor::Struct(struct_arr, children, constructor))
        }
        // Extended scalar types
        DataType::Float16 => Ok(ColumnExtractor::Float16(as_primitive_array::<Float16Type>(
            col,
        ))),
        DataType::Decimal128(_, _) => Ok(ColumnExtractor::Decimal128(
            col.as_any()
                .downcast_ref::<arrow_array::Decimal128Array>()
                .expect("Decimal128Array"),
            import_decimal_cls(py)?,
            matches!(plan, ModelPlan::PreserveDecimalScale),
        )),
        DataType::Decimal256(_, _) => Ok(ColumnExtractor::Decimal256(
            col.as_any()
                .downcast_ref::<arrow_array::Decimal256Array>()
                .expect("Decimal256Array"),
            import_decimal_cls(py)?,
            matches!(plan, ModelPlan::PreserveDecimalScale),
        )),
        DataType::Decimal32(_, _) => Ok(ColumnExtractor::Decimal32(
            col.as_any()
                .downcast_ref::<arrow_array::Decimal32Array>()
                .expect("Decimal32Array"),
            import_decimal_cls(py)?,
            matches!(plan, ModelPlan::PreserveDecimalScale),
        )),
        DataType::Decimal64(_, _) => Ok(ColumnExtractor::Decimal64(
            col.as_any()
                .downcast_ref::<arrow_array::Decimal64Array>()
                .expect("Decimal64Array"),
            import_decimal_cls(py)?,
            matches!(plan, ModelPlan::PreserveDecimalScale),
        )),
        // Extended temporal types
        DataType::Date64 => Ok(ColumnExtractor::Date64(as_primitive_array::<Date64Type>(
            col,
        ))),
        DataType::Time32(unit @ (TimeUnit::Second | TimeUnit::Millisecond))
        | DataType::Time64(unit @ (TimeUnit::Microsecond | TimeUnit::Nanosecond)) => {
            Ok(ColumnExtractor::Time(col, *unit))
        }
        // Binary types
        DataType::Binary => Ok(ColumnExtractor::Binary(
            col.as_any()
                .downcast_ref::<BinaryArray>()
                .expect("BinaryArray"),
        )),
        DataType::LargeBinary => Ok(ColumnExtractor::LargeBinary(
            col.as_any()
                .downcast_ref::<LargeBinaryArray>()
                .expect("LargeBinaryArray"),
        )),
        DataType::FixedSizeBinary(_) => Ok(ColumnExtractor::FixedSizeBinary(
            col.as_any()
                .downcast_ref::<FixedSizeBinaryArray>()
                .expect("FixedSizeBinaryArray"),
        )),
        // View types
        DataType::Utf8View => Ok(ColumnExtractor::Utf8View(
            col.as_any()
                .downcast_ref::<StringViewArray>()
                .expect("StringViewArray"),
        )),
        DataType::BinaryView => Ok(ColumnExtractor::BinaryView(
            col.as_any()
                .downcast_ref::<BinaryViewArray>()
                .expect("BinaryViewArray"),
        )),
        DataType::Null => Ok(ColumnExtractor::Null),
        // Interval types
        DataType::Interval(IntervalUnit::YearMonth) => {
            Ok(ColumnExtractor::IntervalYearMonth(as_primitive_array::<
                IntervalYearMonthType,
            >(col)))
        }
        DataType::Interval(IntervalUnit::DayTime) => {
            Ok(ColumnExtractor::IntervalDayTime(as_primitive_array::<
                IntervalDayTimeType,
            >(col)))
        }
        DataType::Interval(IntervalUnit::MonthDayNano) => {
            Ok(ColumnExtractor::IntervalMonthDayNano(as_primitive_array::<
                IntervalMonthDayNanoType,
            >(col)))
        }
        // Container types
        DataType::FixedSizeList(field, _size) => {
            let arr = as_fixed_size_list_array(col);
            Ok(ColumnExtractor::FixedSizeList(
                arr,
                field.data_type().clone(),
                list_element_plan(plan),
            ))
        }
        DataType::Map(entries_field, _sorted) => {
            let arr = as_map_array(col);
            if let DataType::Struct(fields) = entries_field.data_type() {
                let key_dt = fields[0].data_type().clone();
                let val_dt = fields[1].data_type().clone();
                let (key_plan, val_plan) = map_kv_plans(plan);
                Ok(ColumnExtractor::Map(
                    arr, key_dt, val_dt, key_plan, val_plan,
                ))
            } else {
                Err(PyErr::new::<pyo3::exceptions::PyTypeError, _>(
                    "Map entries field is not a Struct",
                ))
            }
        }
        // Union type
        DataType::Union(union_fields, _mode) => {
            let arr = as_union_array(col);
            let type_map: Vec<(i8, DataType)> = union_fields
                .iter()
                .map(|(tid, field)| (tid, field.data_type().clone()))
                .collect();
            Ok(ColumnExtractor::Union(arr, type_map))
        }
        _ => Err(PyErr::new::<pyo3::exceptions::PyTypeError, _>(format!(
            "Unsupported Arrow type: {data_type:?}"
        ))),
    }
}

impl<'a> ColumnExtractor<'a> {
    /// Whether `row` is null. A `NullArray` has no null buffer (its
    /// `is_null()` is false), so the `Null` extractor answers true itself.
    fn is_null(&self, row: usize) -> bool {
        match self {
            ColumnExtractor::Null => true,
            ColumnExtractor::Int8(arr) => arr.is_null(row),
            ColumnExtractor::Int16(arr) => arr.is_null(row),
            ColumnExtractor::Int32(arr) => arr.is_null(row),
            ColumnExtractor::Int64(arr) => arr.is_null(row),
            ColumnExtractor::UInt8(arr) => arr.is_null(row),
            ColumnExtractor::UInt16(arr) => arr.is_null(row),
            ColumnExtractor::UInt32(arr) => arr.is_null(row),
            ColumnExtractor::UInt64(arr) => arr.is_null(row),
            ColumnExtractor::Float16(arr) => arr.is_null(row),
            ColumnExtractor::Float32(arr) => arr.is_null(row),
            ColumnExtractor::Float64(arr) => arr.is_null(row),
            ColumnExtractor::Boolean(arr) => arr.is_null(row),
            ColumnExtractor::Utf8(arr) => arr.is_null(row),
            ColumnExtractor::LargeUtf8(arr) => arr.is_null(row),
            ColumnExtractor::Utf8View(arr) => arr.is_null(row),
            ColumnExtractor::Date32(arr) => arr.is_null(row),
            ColumnExtractor::Date64(arr) => arr.is_null(row),
            ColumnExtractor::TimestampNaive(arr, _)
            | ColumnExtractor::TimestampAware(arr, _, _, _)
            | ColumnExtractor::Duration(arr, _)
            | ColumnExtractor::Time(arr, _) => arr.is_null(row),
            ColumnExtractor::List(arr, _, _) => arr.is_null(row),
            ColumnExtractor::LargeList(arr, _, _) => arr.is_null(row),
            ColumnExtractor::FixedSizeList(arr, _, _) => arr.is_null(row),
            ColumnExtractor::Struct(arr, _, _) => arr.is_null(row),
            ColumnExtractor::Decimal128(arr, ..) => arr.is_null(row),
            ColumnExtractor::Decimal256(arr, ..) => arr.is_null(row),
            ColumnExtractor::Decimal32(arr, ..) => arr.is_null(row),
            ColumnExtractor::Decimal64(arr, ..) => arr.is_null(row),
            ColumnExtractor::Binary(arr) => arr.is_null(row),
            ColumnExtractor::LargeBinary(arr) => arr.is_null(row),
            ColumnExtractor::FixedSizeBinary(arr) => arr.is_null(row),
            ColumnExtractor::BinaryView(arr) => arr.is_null(row),
            ColumnExtractor::IntervalYearMonth(arr) => arr.is_null(row),
            ColumnExtractor::IntervalDayTime(arr) => arr.is_null(row),
            ColumnExtractor::IntervalMonthDayNano(arr) => arr.is_null(row),
            ColumnExtractor::Map(arr, _, _, _, _) => arr.is_null(row),
            ColumnExtractor::Union(arr, _) => arr.is_null(row),
        }
    }

    /// For a List, LargeList or FixedSizeList: the row's child array, with the
    /// element type and plan to build its extractor from.
    fn list_row(&self, row: usize) -> Option<(ArrayRef, &DataType, &ModelPlan)> {
        match self {
            ColumnExtractor::List(arr, dt, plan) => Some((arr.value(row), dt, plan)),
            ColumnExtractor::LargeList(arr, dt, plan) => Some((arr.value(row), dt, plan)),
            ColumnExtractor::FixedSizeList(arr, dt, plan) => Some((arr.value(row), dt, plan)),
            _ => None,
        }
    }

    /// Extract the value at `row` as a Python object; `None` for a null.
    pub fn extract_value(&self, py: Python<'_>, row: usize) -> PyResult<PyObject> {
        if self.is_null(row) {
            return Ok(py.None());
        }
        if let Some((child, dt, plan)) = self.list_row(row) {
            let items = map_children(py, &child, dt, plan, |ext, j| ext.extract_value(py, j))?;
            return Ok(PyList::new(py, &items)?.into_any().unbind());
        }
        let obj = match self {
            ColumnExtractor::Int8(arr) => arr.value(row).into_pyobject(py)?.into_any(),
            ColumnExtractor::Int16(arr) => arr.value(row).into_pyobject(py)?.into_any(),
            ColumnExtractor::Int32(arr) => arr.value(row).into_pyobject(py)?.into_any(),
            ColumnExtractor::Int64(arr) => arr.value(row).into_pyobject(py)?.into_any(),
            ColumnExtractor::UInt8(arr) => arr.value(row).into_pyobject(py)?.into_any(),
            ColumnExtractor::UInt16(arr) => arr.value(row).into_pyobject(py)?.into_any(),
            ColumnExtractor::UInt32(arr) => arr.value(row).into_pyobject(py)?.into_any(),
            ColumnExtractor::UInt64(arr) => arr.value(row).into_pyobject(py)?.into_any(),
            ColumnExtractor::Float16(arr) => arr.value(row).to_f32().into_pyobject(py)?.into_any(),
            ColumnExtractor::Float32(arr) => arr.value(row).into_pyobject(py)?.into_any(),
            ColumnExtractor::Float64(arr) => arr.value(row).into_pyobject(py)?.into_any(),
            ColumnExtractor::Boolean(arr) => {
                arr.value(row).into_pyobject(py)?.to_owned().into_any()
            }
            ColumnExtractor::Utf8(arr) => PyString::new(py, arr.value(row)).into_any(),
            ColumnExtractor::LargeUtf8(arr) => PyString::new(py, arr.value(row)).into_any(),
            ColumnExtractor::Utf8View(arr) => PyString::new(py, arr.value(row)).into_any(),
            ColumnExtractor::Date32(arr) => arr
                .value_as_date(row)
                .ok_or_else(|| out_of_range(arr.data_type(), row))?
                .into_pyobject(py)?
                .into_any(),
            ColumnExtractor::Date64(arr) => date64_naive(arr, row)?.into_pyobject(py)?.into_any(),
            ColumnExtractor::TimestampNaive(arr, unit) => {
                return extract_naive_datetime(py, *arr, row, *unit)
            }
            ColumnExtractor::TimestampAware(arr, unit, tz_obj, _) => {
                return extract_aware_datetime(py, *arr, row, *unit, tz_obj)
            }
            ColumnExtractor::Duration(arr, unit) => return extract_duration(py, *arr, row, *unit),
            ColumnExtractor::Time(arr, unit) => {
                let (h, m, s, us) = time_parts(*arr, *unit, row)?;
                PyTime::new(py, h, m, s, us, None)?.into_any()
            }
            ColumnExtractor::Struct(_, children, constructor) => {
                let values = children
                    .iter()
                    .map(|(_, extractor)| extractor.extract_value(py, row))
                    .collect::<PyResult<Vec<_>>>()?;
                return constructor.build(py, values);
            }
            ColumnExtractor::Decimal128(arr, decimal_cls, _) => decimal_cls
                .bind(py)
                .call1((decimal_string(arr, row, true),))?,
            ColumnExtractor::Decimal256(arr, decimal_cls, _) => decimal_cls
                .bind(py)
                .call1((decimal_string(arr, row, true),))?,
            ColumnExtractor::Decimal32(arr, decimal_cls, _) => decimal_cls
                .bind(py)
                .call1((decimal_string(arr, row, true),))?,
            ColumnExtractor::Decimal64(arr, decimal_cls, _) => decimal_cls
                .bind(py)
                .call1((decimal_string(arr, row, true),))?,
            ColumnExtractor::Binary(arr) => PyBytes::new(py, arr.value(row)).into_any(),
            ColumnExtractor::LargeBinary(arr) => PyBytes::new(py, arr.value(row)).into_any(),
            ColumnExtractor::FixedSizeBinary(arr) => PyBytes::new(py, arr.value(row)).into_any(),
            ColumnExtractor::BinaryView(arr) => PyBytes::new(py, arr.value(row)).into_any(),
            ColumnExtractor::IntervalYearMonth(_)
            | ColumnExtractor::IntervalDayTime(_)
            | ColumnExtractor::IntervalMonthDayNano(_) => {
                let (months, days, nanos) = self.interval_parts(row);
                (months, days, nanos).into_pyobject(py)?.into_any()
            }
            ColumnExtractor::Map(arr, key_dt, val_dt, key_plan, val_plan) => {
                // Each side uses its own pre-resolved plan, so no per-row
                // Python introspection.
                let entries = arr.value(row);
                let key_ext =
                    prepare_extractor_with_plan(py, entries.column(0).as_ref(), key_dt, key_plan)?;
                let val_ext =
                    prepare_extractor_with_plan(py, entries.column(1).as_ref(), val_dt, val_plan)?;
                let items = (0..entries.len())
                    .map(|j| {
                        let pair = [key_ext.extract_value(py, j)?, val_ext.extract_value(py, j)?];
                        Ok(PyTuple::new(py, pair)?.into_any().unbind())
                    })
                    .collect::<PyResult<Vec<PyObject>>>()?;
                PyList::new(py, &items)?.into_any()
            }
            ColumnExtractor::Union(arr, type_map) => {
                let (child_ext, child_idx) = union_child(py, arr, type_map, row)?;
                return child_ext.extract_value(py, child_idx);
            }
            ColumnExtractor::Null
            | ColumnExtractor::List(..)
            | ColumnExtractor::LargeList(..)
            | ColumnExtractor::FixedSizeList(..) => unreachable!("handled above"),
        };
        Ok(obj.unbind())
    }

    /// Extract the value at `row` as a `serde_json::Value`, for the validated
    /// path's JSON row. A null is `Value::Null`: the key is kept, not omitted.
    pub fn extract_json_value(&self, py: Python<'_>, row: usize) -> Result<Value, PyErr> {
        if self.is_null(row) {
            return Ok(Value::Null);
        }
        if let Some((child, dt, plan)) = self.list_row(row) {
            let items = map_children(py, &child, dt, plan, |ext, j| ext.extract_json_value(py, j))?;
            return Ok(Value::Array(items));
        }
        let value = match self {
            ColumnExtractor::Int8(arr) => Value::from(arr.value(row)),
            ColumnExtractor::Int16(arr) => Value::from(arr.value(row)),
            ColumnExtractor::Int32(arr) => Value::from(arr.value(row)),
            ColumnExtractor::Int64(arr) => Value::from(arr.value(row)),
            ColumnExtractor::UInt8(arr) => Value::from(arr.value(row)),
            ColumnExtractor::UInt16(arr) => Value::from(arr.value(row)),
            ColumnExtractor::UInt32(arr) => Value::from(arr.value(row)),
            ColumnExtractor::UInt64(arr) => Value::from(arr.value(row)),
            // JSON has no NaN or Infinity: they become null.
            ColumnExtractor::Float16(arr) => float_json(arr.value(row).to_f64()),
            ColumnExtractor::Float32(arr) => float_json(arr.value(row) as f64),
            ColumnExtractor::Float64(arr) => float_json(arr.value(row)),
            ColumnExtractor::Boolean(arr) => Value::Bool(arr.value(row)),
            ColumnExtractor::Utf8(arr) => Value::from(arr.value(row)),
            ColumnExtractor::LargeUtf8(arr) => Value::from(arr.value(row)),
            ColumnExtractor::Utf8View(arr) => Value::from(arr.value(row)),
            // Temporal types go as ISO 8601 strings, which Pydantic parses.
            ColumnExtractor::Date32(arr) => {
                let date = arr
                    .value_as_date(row)
                    .ok_or_else(|| out_of_range(arr.data_type(), row))?;
                Value::String(date.format("%Y-%m-%d").to_string())
            }
            ColumnExtractor::Date64(arr) => Value::String(
                date64_naive(arr, row)?
                    .format(NAIVE_DATETIME_FORMAT)
                    .to_string(),
            ),
            ColumnExtractor::TimestampNaive(arr, unit) => {
                let dt = extract_naive_dt_value(*arr, row, *unit)?;
                Value::String(dt.format(NAIVE_DATETIME_FORMAT).to_string())
            }
            ColumnExtractor::TimestampAware(arr, unit, tz_obj, utc) => {
                return aware_datetime_json(py, *arr, row, *unit, tz_obj, *utc)
            }
            ColumnExtractor::Duration(arr, unit) => Value::String(timedelta_to_iso8601(
                &extract_duration_value(*arr, row, *unit)?,
            )),
            ColumnExtractor::Time(arr, unit) => {
                let (h, m, s, us) = time_parts(*arr, *unit, row)?;
                if us > 0 {
                    Value::String(format!("{h:02}:{m:02}:{s:02}.{us:06}"))
                } else {
                    Value::String(format!("{h:02}:{m:02}:{s:02}"))
                }
            }
            ColumnExtractor::Struct(_, children, _) => {
                let mut map = Map::new();
                for (field_name, extractor) in children.iter() {
                    let key = field_name.bind(py).to_str()?.to_owned();
                    map.insert(key, extractor.extract_json_value(py, row)?);
                }
                Value::Object(map)
            }
            ColumnExtractor::Decimal128(arr, _, preserve) => {
                Value::String(decimal_string(arr, row, *preserve))
            }
            ColumnExtractor::Decimal256(arr, _, preserve) => {
                Value::String(decimal_string(arr, row, *preserve))
            }
            ColumnExtractor::Decimal32(arr, _, preserve) => {
                Value::String(decimal_string(arr, row, *preserve))
            }
            ColumnExtractor::Decimal64(arr, _, preserve) => {
                Value::String(decimal_string(arr, row, *preserve))
            }
            // Binary is emitted as a base64 string: raw bytes are not valid
            // UTF-8 and cannot round-trip through a JSON string. NOTE: Pydantic's
            // default decodes a JSON string into `bytes` as UTF-8, so a plain
            // `bytes` field receives the base64 *text*, not the original bytes.
            // To recover the original bytes on the validated path, the field must
            // opt into base64 decoding (e.g. `pydantic.Base64Bytes`, or model
            // config `val_json_bytes="base64"`). The fast path returns raw bytes
            // directly and needs no such annotation.
            ColumnExtractor::Binary(arr) => base64_json(arr.value(row)),
            ColumnExtractor::LargeBinary(arr) => base64_json(arr.value(row)),
            ColumnExtractor::FixedSizeBinary(arr) => base64_json(arr.value(row)),
            ColumnExtractor::BinaryView(arr) => base64_json(arr.value(row)),
            ColumnExtractor::IntervalYearMonth(_)
            | ColumnExtractor::IntervalDayTime(_)
            | ColumnExtractor::IntervalMonthDayNano(_) => {
                let (months, days, nanos) = self.interval_parts(row);
                Value::Array(vec![months.into(), days.into(), nanos.into()])
            }
            ColumnExtractor::Map(arr, key_dt, val_dt, key_plan, val_plan) => {
                let entries = arr.value(row);
                let key_ext =
                    prepare_extractor_with_plan(py, entries.column(0).as_ref(), key_dt, key_plan)?;
                let val_ext =
                    prepare_extractor_with_plan(py, entries.column(1).as_ref(), val_dt, val_plan)?;
                let items = (0..entries.len())
                    .map(|j| {
                        let k = key_ext.extract_json_value(py, j)?;
                        let v = val_ext.extract_json_value(py, j)?;
                        Ok(Value::Array(vec![k, v]))
                    })
                    .collect::<PyResult<Vec<Value>>>()?;
                Value::Array(items)
            }
            ColumnExtractor::Union(arr, type_map) => {
                let (child_ext, child_idx) = union_child(py, arr, type_map, row)?;
                return child_ext.extract_json_value(py, child_idx);
            }
            ColumnExtractor::Null
            | ColumnExtractor::List(..)
            | ColumnExtractor::LargeList(..)
            | ColumnExtractor::FixedSizeList(..) => unreachable!("handled above"),
        };
        Ok(value)
    }

    /// An interval as `(months, days, nanoseconds)`.
    fn interval_parts(&self, row: usize) -> (i64, i64, i64) {
        match self {
            ColumnExtractor::IntervalYearMonth(arr) => (arr.value(row) as i64, 0, 0),
            ColumnExtractor::IntervalDayTime(arr) => {
                let (days, ms) = IntervalDayTimeType::to_parts(arr.value(row));
                (0, days as i64, (ms as i64) * 1_000_000)
            }
            ColumnExtractor::IntervalMonthDayNano(arr) => {
                let val = arr.value(row);
                (val.months as i64, val.days as i64, val.nanoseconds)
            }
            _ => unreachable!("interval_parts called on a non-interval extractor"),
        }
    }
}

/// The format of a naive datetime sent to Pydantic as JSON.
const NAIVE_DATETIME_FORMAT: &str = "%Y-%m-%dT%H:%M:%S%.f";

/// Build an extractor for a container row's child array and map `f` over its rows.
fn map_children<T>(
    py: Python<'_>,
    child: &ArrayRef,
    child_dt: &DataType,
    child_plan: &ModelPlan,
    f: impl Fn(&ColumnExtractor<'_>, usize) -> PyResult<T>,
) -> PyResult<Vec<T>> {
    let ext = prepare_extractor_with_plan(py, child.as_ref(), child_dt, child_plan)?;
    (0..child.len()).map(|j| f(&ext, j)).collect()
}

/// The extractor for a union row's child, and the row to read in that child.
fn union_child<'b>(
    py: Python<'_>,
    arr: &'b UnionArray,
    type_map: &[(i8, DataType)],
    row: usize,
) -> PyResult<(ColumnExtractor<'b>, usize)> {
    let tid = arr.type_id(row);
    let child_idx = match arr.offsets() {
        Some(_) => arr.value_offset(row), // Dense
        None => row,                      // Sparse
    };
    let child_dt = type_map
        .iter()
        .find(|(id, _)| *id == tid)
        .map(|(_, dt)| dt)
        .ok_or_else(|| {
            PyErr::new::<pyo3::exceptions::PyTypeError, _>(format!("Unknown union type_id: {tid}"))
        })?;
    let child_ext =
        prepare_extractor_with_plan(py, arr.child(tid).as_ref(), child_dt, &ModelPlan::None)?;
    Ok((child_ext, child_idx))
}

/// A float as a JSON number; NaN and infinity, which JSON cannot hold, as null.
fn float_json(v: f64) -> Value {
    Number::from_f64(v).map_or(Value::Null, Value::Number)
}

/// Bytes as a base64 JSON string.
fn base64_json(bytes: &[u8]) -> Value {
    use base64::Engine;
    Value::String(base64::engine::general_purpose::STANDARD.encode(bytes))
}

/// The error for a non-null temporal value that has no Python (or chrono)
/// representation. Raised rather than turned into `None`, which would read as a
/// null that isn't there.
fn out_of_range(data_type: &DataType, row: usize) -> PyErr {
    PyErr::new::<pyo3::exceptions::PyValueError, _>(format!(
        "{data_type} value at row {row} is out of range"
    ))
}

/// `err` from building a Python temporal value, with an `OverflowError` (a value
/// chrono holds but Python's `timedelta` or `datetime` cannot) reported as
/// [`out_of_range`], so every unrepresentable value raises the same `ValueError`.
fn python_range(py: Python<'_>, err: PyErr, data_type: &DataType, row: usize) -> PyErr {
    if err.is_instance_of::<pyo3::exceptions::PyOverflowError>(py) {
        out_of_range(data_type, row)
    } else {
        err
    }
}

/// A Date64 value (milliseconds since the epoch) as a naive datetime.
fn date64_naive(arr: &arrow_array::Date64Array, row: usize) -> PyResult<chrono::NaiveDateTime> {
    let ms = arr.value(row);
    let secs = ms.div_euclid(1000);
    let nsec = (ms.rem_euclid(1000) as u32) * 1_000_000;
    chrono::DateTime::from_timestamp(secs, nsec)
        .map(|utc| utc.naive_utc())
        .ok_or_else(|| out_of_range(arr.data_type(), row))
}

/// A Time32 or Time64 value as `(hour, minute, second, microsecond)`.
/// Nanoseconds are truncated to microseconds. A value outside one day
/// (negative, or 24:00:00 or later) is an error.
fn time_parts(arr: &dyn Array, unit: TimeUnit, row: usize) -> PyResult<(u8, u8, u8, u32)> {
    let (value, per_second): (i64, i64) = match unit {
        TimeUnit::Second => (
            as_primitive_array::<Time32SecondType>(arr)
                .value(row)
                .into(),
            1,
        ),
        TimeUnit::Millisecond => (
            as_primitive_array::<Time32MillisecondType>(arr)
                .value(row)
                .into(),
            1000,
        ),
        TimeUnit::Microsecond => (
            as_primitive_array::<Time64MicrosecondType>(arr).value(row),
            1_000_000,
        ),
        TimeUnit::Nanosecond => (
            as_primitive_array::<Time64NanosecondType>(arr).value(row),
            1_000_000_000,
        ),
    };
    if !(0..86_400 * per_second).contains(&value) {
        return Err(out_of_range(arr.data_type(), row));
    }
    let secs = value / per_second;
    let us = (value % per_second) * 1_000_000 / per_second;
    Ok((
        (secs / 3600) as u8,
        ((secs % 3600) / 60) as u8,
        (secs % 60) as u8,
        us as u32,
    ))
}

/// A naive datetime from a timestamp column. Nanoseconds are truncated to
/// microseconds by the conversion to Python.
fn extract_naive_datetime(
    py: Python<'_>,
    arr: &dyn Array,
    row: usize,
    unit: TimeUnit,
) -> PyResult<PyObject> {
    Ok(extract_naive_dt_value(arr, row, unit)?
        .into_pyobject(py)?
        .into_any()
        .unbind())
}

/// A timezone-aware datetime from a timestamp column.
///
/// Arrow stores tz-aware timestamps as a UTC instant; the timezone is display
/// metadata. `value_as_datetime` returns that instant as a UTC wall-clock, so we
/// build a UTC-aware Python datetime first and then `astimezone(tz)` to shift it
/// into the target zone. Attaching the ZoneInfo directly to the UTC wall-clock
/// would re-interpret the numbers as local time and move the absolute instant.
///
/// A local time outside Python's datetime range raises [`out_of_range`]'s
/// `ValueError`, like every other unrepresentable temporal value.
fn extract_aware_datetime(
    py: Python<'_>,
    arr: &dyn Array,
    row: usize,
    unit: TimeUnit,
    tz_obj: &PyObject,
) -> PyResult<PyObject> {
    localize(py, arr, row, unit, tz_obj).map_err(|e| python_range(py, e, arr.data_type(), row))
}

/// [`extract_aware_datetime`]'s work, leaving Python's `OverflowError` for a
/// local time outside its datetime range as it is, so the validated path can
/// send that instant as UTC instead (see [`aware_datetime_json`]).
fn localize(
    py: Python<'_>,
    arr: &dyn Array,
    row: usize,
    unit: TimeUnit,
    tz_obj: &PyObject,
) -> PyResult<PyObject> {
    let py_utc = extract_naive_dt_value(arr, row, unit)?
        .and_utc()
        .into_pyobject(py)?;
    let localized = py_utc.call_method1("astimezone", (tz_obj.bind(py),))?;
    Ok(localized.into_any().unbind())
}

/// A timezone-aware timestamp as an ISO 8601 JSON string.
///
/// The instant is sent in the column's zone, with that zone's offset, so the
/// model gets the same wall clock and offset as the fast path and as
/// `to_pylist()`. JSON carries an offset, not a zone name, so Pydantic builds a
/// fixed-offset tzinfo. Sending the UTC wall clock with +00:00 kept the instant
/// but changed the hour the model saw.
///
/// A UTC column's local time is the UTC time, so it is formatted here with no
/// Python call. The instant also goes as UTC when the local time falls outside
/// Python's datetime range (OverflowError), and when the zone's offset has
/// seconds (historic local mean time, e.g. +05:21:10), which Pydantic cannot
/// parse: same instant, UTC clock.
fn aware_datetime_json(
    py: Python<'_>,
    arr: &dyn Array,
    row: usize,
    unit: TimeUnit,
    tz_obj: &PyObject,
    utc: bool,
) -> PyResult<Value> {
    let dt = extract_naive_dt_value(arr, row, unit)?;
    let as_utc = || Value::String(format!("{}+00:00", dt.format(NAIVE_DATETIME_FORMAT)));
    if utc {
        return Ok(as_utc());
    }
    let local = match localize(py, arr, row, unit, tz_obj) {
        Ok(local) => local,
        Err(e) if e.is_instance_of::<pyo3::exceptions::PyOverflowError>(py) => {
            return Ok(as_utc());
        }
        Err(e) => return Err(e),
    };
    let local = local.bind(py);
    let offset: f64 = local
        .call_method0(pyo3::intern!(py, "utcoffset"))?
        .call_method0(pyo3::intern!(py, "total_seconds"))?
        .extract()?;
    if offset % 60.0 == 0.0 {
        let iso: String = local
            .call_method0(pyo3::intern!(py, "isoformat"))?
            .extract()?;
        return Ok(Value::String(iso));
    }
    Ok(as_utc())
}

/// A duration from a duration column, as a Python timedelta.
fn extract_duration(
    py: Python<'_>,
    arr: &dyn Array,
    row: usize,
    unit: TimeUnit,
) -> PyResult<PyObject> {
    Ok(extract_duration_value(arr, row, unit)?
        .into_pyobject(py)
        .map_err(|e| python_range(py, e, arr.data_type(), row))?
        .into_any()
        .unbind())
}

/// Convert a chrono::TimeDelta to ISO 8601 duration string (PxDTxHxMxS).
/// Pydantic's model_validate_json expects this format for timedelta fields.
fn timedelta_to_iso8601(td: &chrono::TimeDelta) -> String {
    // Derive the sign from the whole delta, not from num_seconds() -- for a
    // sub-second negative duration (e.g. -500ms) num_seconds() truncates to 0
    // and would drop the sign. Work with the absolute magnitude thereafter.
    let is_negative = *td < chrono::TimeDelta::zero();
    let td = td.abs();
    let total_secs = td.num_seconds().unsigned_abs();

    let days = total_secs / 86400;
    let remaining = total_secs % 86400;
    let hours = remaining / 3600;
    let remaining = remaining % 3600;
    let minutes = remaining / 60;
    let seconds = remaining % 60;

    // Include subsecond microseconds from the TimeDelta
    let subsec_nanos = td.subsec_nanos().unsigned_abs();
    let micros = subsec_nanos / 1000;

    let mut result = String::new();
    if is_negative {
        result.push('-');
    }
    result.push('P');
    if days > 0 {
        result.push_str(&format!("{days}D"));
    }
    // Always include T section if there are time components
    if hours > 0 || minutes > 0 || seconds > 0 || micros > 0 || days == 0 {
        result.push('T');
        if hours > 0 {
            result.push_str(&format!("{hours}H"));
        }
        if minutes > 0 {
            result.push_str(&format!("{minutes}M"));
        }
        if micros > 0 {
            result.push_str(&format!("{seconds}.{micros:06}S"));
        } else if seconds > 0 || (hours == 0 && minutes == 0 && days == 0) {
            result.push_str(&format!("{seconds}S"));
        }
    }
    result
}

/// The naive (UTC wall-clock) datetime of a timestamp row; an error when chrono
/// cannot represent it.
fn extract_naive_dt_value(
    arr: &dyn Array,
    row: usize,
    unit: TimeUnit,
) -> PyResult<chrono::NaiveDateTime> {
    match unit {
        TimeUnit::Second => as_primitive_array::<TimestampSecondType>(arr).value_as_datetime(row),
        TimeUnit::Millisecond => {
            as_primitive_array::<TimestampMillisecondType>(arr).value_as_datetime(row)
        }
        TimeUnit::Microsecond => {
            as_primitive_array::<TimestampMicrosecondType>(arr).value_as_datetime(row)
        }
        TimeUnit::Nanosecond => {
            as_primitive_array::<TimestampNanosecondType>(arr).value_as_datetime(row)
        }
    }
    .ok_or_else(|| out_of_range(arr.data_type(), row))
}

/// The duration of a duration row; an error when chrono cannot represent it.
fn extract_duration_value(
    arr: &dyn Array,
    row: usize,
    unit: TimeUnit,
) -> PyResult<chrono::TimeDelta> {
    match unit {
        TimeUnit::Second => as_primitive_array::<DurationSecondType>(arr).value_as_duration(row),
        TimeUnit::Millisecond => {
            as_primitive_array::<DurationMillisecondType>(arr).value_as_duration(row)
        }
        TimeUnit::Microsecond => {
            as_primitive_array::<DurationMicrosecondType>(arr).value_as_duration(row)
        }
        TimeUnit::Nanosecond => {
            as_primitive_array::<DurationNanosecondType>(arr).value_as_duration(row)
        }
    }
    .ok_or_else(|| out_of_range(arr.data_type(), row))
}
