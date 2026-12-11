"""Smoke tests for the compiled extension module."""

from __future__ import annotations

import pyarrow as pa


class TestModuleImport:
    """Verify the Rust extension module is importable."""

    def test_import_core_module(self) -> None:
        """Import arrowmodel._core succeeds."""
        from arrowmodel import _core

        assert hasattr(_core, "record_batch_info")

    def test_import_record_batch_info(self) -> None:
        """record_batch_info function is callable."""
        from arrowmodel._core import record_batch_info

        assert callable(record_batch_info)


class TestPyCapsuleRoundTrip:
    """Verify Arrow C Data Interface works via pyo3-arrow."""

    def test_record_batch_info_returns_shape(self, sample_record_batch: pa.RecordBatch) -> None:
        """record_batch_info accepts pyarrow RecordBatch via PyCapsule."""
        from arrowmodel._core import record_batch_info

        rows, cols = record_batch_info(sample_record_batch)
        assert rows == 3
        assert cols == 2

    def test_empty_record_batch(self) -> None:
        """Handles empty RecordBatch."""
        from arrowmodel._core import record_batch_info

        batch = pa.record_batch({"x": pa.array([], type=pa.int64())})
        rows, cols = record_batch_info(batch)
        assert rows == 0
        assert cols == 1

    def test_many_columns(self) -> None:
        """Handles RecordBatch with many columns."""
        from arrowmodel._core import record_batch_info

        data = {f"col_{i}": [1, 2, 3] for i in range(20)}
        batch = pa.record_batch(data)
        rows, cols = record_batch_info(batch)
        assert rows == 3
        assert cols == 20
