"""
Static typing of the conversion API.

ty checks ``tests/``, so each ``assert_type`` below fails the type check if a
result stops being typed as the model passed in. The calls also run, which
keeps the asserted values honest at run time.
"""

from __future__ import annotations

from collections.abc import Generator
from typing import assert_type

import pyarrow as pa
from pydantic import BaseModel

from arrowmodel import ArrowModel, ArrowModelConverter, model_convert, model_iter


class Point(BaseModel):
    x: int


class ArrowPoint(ArrowModel):
    x: int


BATCH = pa.record_batch({"x": [1, 2]})


def test_converter_results_are_typed_as_the_model() -> None:
    converter = ArrowModelConverter(Point)
    assert_type(converter, ArrowModelConverter[Point])
    assert assert_type(converter.convert(BATCH), list[Point]) == [Point(x=1), Point(x=2)]
    points = assert_type(converter.iter(BATCH), Generator[Point, None, None])
    assert list(points) == [Point(x=1), Point(x=2)]


def test_function_results_are_typed_as_the_model() -> None:
    assert assert_type(model_convert(Point, BATCH), list[Point]) == [Point(x=1), Point(x=2)]
    points = assert_type(model_iter(Point, BATCH), Generator[Point, None, None])
    assert list(points) == [Point(x=1), Point(x=2)]


def test_arrow_model_results_are_typed_as_the_subclass() -> None:
    expected = [ArrowPoint(x=1), ArrowPoint(x=2)]
    assert assert_type(ArrowPoint.convert(BATCH), list[ArrowPoint]) == expected
    points = assert_type(ArrowPoint.iter(BATCH), Generator[ArrowPoint, None, None])
    assert list(points) == expected
