.. meta::
   :description: Map Arrow column names to Pydantic field names using aliases, validation_alias, and populate_by_name.

.. _how-to-work-with-aliases:

How to Work with Aliases
========================

When your Arrow column names differ from your Pydantic field names (camelCase
columns and snake_case fields, say), arrowmodel maps one to the other with the
aliases you already declare on the model. Below: which column each conversion
path reads, the alias types you can use, the ones you can't, and how
``populate_by_name`` lets one model read either spelling.

Alias resolution priority
-------------------------

Each path reads the columns its Pydantic call would read from the
``to_pylist()`` row. The validated path (``validate=True``) follows
``model_validate``, and looks for one column per field:

1. ``validation_alias`` (if set)
2. ``alias`` (if set and no ``validation_alias``)
3. Field name (if neither alias is set)

The fast path (the default) follows ``model_construct``, which is more
forgiving. It tries every name a field has, in this order, and takes the first
column that exists:

1. ``alias`` (if set)
2. ``validation_alias`` (if set)
3. Field name, whatever the model config

So a field declared as ``Field(alias="userId")`` gets the fast path's value from
a ``user_id`` column when there is no ``userId`` column, while the validated
path reports ``userId`` missing. And a field with both an ``alias`` and a
``validation_alias`` reads the ``alias`` column on the fast path and the
``validation_alias`` column on the validated path. Give such a field only one of
the two columns if you switch between paths and want the same values.

.. versionchanged:: 1.3.0
   The fast path now reads columns the way ``model_construct`` does. Before
   1.3.0 it used the validated path's rules, so it ignored an aliased field's
   field-name column (without ``populate_by_name``) and read only the
   ``validation_alias`` of a field that also has an ``alias``.

Use validation_alias
--------------------

Set ``validation_alias`` and arrowmodel looks for an Arrow column with that
name. On the validated path it is the only alias that counts; the fast path
tries ``alias`` before it when a field has both (see above):

.. code-block:: python

   import pyarrow as pa
   from pydantic import BaseModel, Field
   from arrowmodel import model_convert


   class Record(BaseModel):
       user_id: int = Field(validation_alias="userId")
       display_name: str = Field(validation_alias="displayName")


   batch = pa.record_batch(
       {
           "userId": [1, 2],
           "displayName": ["Alice", "Bob"],
       }
   )

   records = model_convert(Record, batch)
   print(records[0].user_id)  # 1
   print(records[0].display_name)  # Alice

Use alias
---------

Without a ``validation_alias``, arrowmodel looks for the ``alias`` column on
both paths:

.. code-block:: python

   class Record(BaseModel):
       user_id: int = Field(alias="userId")
       display_name: str = Field(alias="displayName")


   # Same batch as above -- "userId" and "displayName" columns
   records = model_convert(Record, batch)
   print(records[0].user_id)  # 1

Mix alias types in one model
-----------------------------

You can use ``validation_alias``, ``alias``, and bare field names together.
Each field resolves independently:

.. code-block:: python

   class MixedRecord(BaseModel):
       user_id: int = Field(validation_alias="userId")
       display_name: str = Field(alias="displayName")
       email: str  # no alias -- looks for "email" column


   batch = pa.record_batch(
       {
           "userId": [1],
           "displayName": ["Alice"],
           "email": ["alice@example.com"],
       }
   )

   records = model_convert(MixedRecord, batch)
   print(records[0].email)  # alice@example.com

Accept both alias and field name with populate_by_name
------------------------------------------------------

By default, the validated path only looks for the alias (or
``validation_alias``) when one is set. If your Arrow data sometimes uses the
alias and sometimes uses the Python field name, enable ``populate_by_name`` (or
``validate_by_name``) in the model config. Only ``validate=True`` needs it: the
fast path falls back to the field name anyway:

.. code-block:: python

   from pydantic import ConfigDict


   class FlexibleRecord(BaseModel):
       model_config = ConfigDict(populate_by_name=True)
       user_id: int = Field(alias="userId")


   # Works with the alias column name
   batch_alias = pa.record_batch({"userId": [1, 2]})
   records = model_convert(FlexibleRecord, batch_alias)
   print(records[0].user_id)  # 1

   # Also works with the Python field name
   batch_field = pa.record_batch({"user_id": [3, 4]})
   records = model_convert(FlexibleRecord, batch_field)
   print(records[0].user_id)  # 3

``validate_by_name=True`` has the same effect. When either is enabled, the
validated path accepts both the alias and the field name as column names. If
both columns are present, the alias takes priority on both paths.

With ``validate_by_alias=False`` (and ``validate_by_name=True``), Pydantic's
validation ignores aliases, so ``validate=True`` reads only the field-name
column. A batch with only the alias column then raises ``ValueError`` for the
missing column. The fast path still reads the alias column first, as
``model_construct`` does.

Unsupported alias types
-----------------------

arrowmodel does not support the following Pydantic alias features. Using them
will raise ``NotImplementedError`` when the converter is created:

- **AliasPath** -- e.g., ``Field(validation_alias=AliasPath("data", "value"))``
- **AliasChoices** -- e.g., ``Field(validation_alias=AliasChoices("val", "value"))``
- **AliasGenerator** -- e.g., ``model_config = ConfigDict(alias_generator=...)``

These alias types resolve to nested or multi-option lookups that do not map
cleanly to flat Arrow column names.

.. code-block:: python

   from pydantic import AliasPath


   class Unsupported(BaseModel):
       nested_val: str = Field(validation_alias=AliasPath("data", "value"))


   # Raises NotImplementedError at converter creation time:
   # "Field 'nested_val' uses AliasPath as validation_alias, which is not supported."
   model_convert(Unsupported, batch)

If you need these alias types, extract the relevant columns manually before
passing data to arrowmodel.
