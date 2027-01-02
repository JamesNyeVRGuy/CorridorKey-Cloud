"""read_image_frame returns linear EXR data unchanged by default, and PNGs as floats in [0, 1]."""

from __future__ import annotations

import os
import tempfile

import cv2
import numpy as np
from hypothesis import given, settings
from hypothesis import strategies as st
from hypothesis.extra.numpy import arrays

from backend.frame_io import read_image_frame

# ---------------------------------------------------------------------------
# Strategies
# ---------------------------------------------------------------------------

# Float32 pixel arrays in [0, 1] for EXR data
linear_pixel_arrays = arrays(
    dtype=np.float32,
    shape=st.tuples(
        st.integers(min_value=4, max_value=16),
        st.integers(min_value=4, max_value=16),
        st.just(3),
    ),
    elements=st.floats(
        min_value=0.0,
        max_value=1.0,
        allow_nan=False,
        allow_infinity=False,
        # Match float width to width in NumPy array
        width=32,
    ),
)

# uint8 pixel arrays for standard image data (PNG/JPG)
uint8_pixel_arrays = arrays(
    dtype=np.uint8,
    shape=st.tuples(
        st.integers(min_value=4, max_value=16),
        st.integers(min_value=4, max_value=16),
        st.just(3),
    ),
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _write_exr(path: str, rgb_data: np.ndarray) -> None:
    """Write a float32 RGB array as a BGR EXR file via OpenCV."""
    bgr = cv2.cvtColor(rgb_data.astype(np.float32), cv2.COLOR_RGB2BGR)
    cv2.imwrite(path, bgr)


def _write_png(path: str, rgb_data: np.ndarray) -> None:
    """Write a uint8 RGB array as a BGR PNG file via OpenCV."""
    bgr = cv2.cvtColor(rgb_data, cv2.COLOR_RGB2BGR)
    cv2.imwrite(path, bgr)


# ---------------------------------------------------------------------------
# 3.4: gamma_correct_exr=False returns raw linear EXR data (no transformation)
# ---------------------------------------------------------------------------


class TestPreservationLinearEXRRead:
    """**Validates: Requirements 3.1, 3.4**

    read_image_frame() with gamma_correct_exr=False (the default) returns
    raw linear EXR data with no gamma transformation applied. The result
    must be identical to what cv2.imread produces (clamped to >= 0, as float32).
    """

    @given(data=linear_pixel_arrays)
    @settings(max_examples=50, deadline=None)
    def test_exr_default_returns_raw_linear_data(self, data: np.ndarray) -> None:
        """For all float32 arrays in [0, 1], read_image_frame with default
        params (gamma_correct_exr=False) returns data identical to raw
        cv2.imread output — no transformation applied.

        **Validates: Requirements 3.4**
        """
        with tempfile.TemporaryDirectory() as tmpdir:
            exr_path = os.path.join(tmpdir, "test.exr")
            _write_exr(exr_path, data)

            result = read_image_frame(exr_path)
            assert result is not None, "read_image_frame returned None"

            # Reconstruct what raw cv2.imread would produce
            raw = cv2.imread(exr_path, cv2.IMREAD_UNCHANGED)
            if raw.ndim == 3 and raw.shape[2] == 4:
                raw = raw[:, :, :3]
            raw_rgb = cv2.cvtColor(raw, cv2.COLOR_BGR2RGB)
            expected = np.maximum(raw_rgb, 0.0).astype(np.float32)

            np.testing.assert_array_equal(
                result,
                expected,
                err_msg=(
                    "read_image_frame with gamma_correct_exr=False (default) "
                    "should return raw linear EXR data identical to cv2.imread "
                    "output. No transformation should be applied."
                ),
            )

    @given(data=linear_pixel_arrays)
    @settings(max_examples=50, deadline=None)
    def test_exr_explicit_false_returns_raw_linear_data(self, data: np.ndarray) -> None:
        """Explicitly passing gamma_correct_exr=False produces the same
        result as the default — raw linear data, no transformation.

        **Validates: Requirements 3.1, 3.4**
        """
        with tempfile.TemporaryDirectory() as tmpdir:
            exr_path = os.path.join(tmpdir, "test.exr")
            _write_exr(exr_path, data)

            result_default = read_image_frame(exr_path)
            result_explicit = read_image_frame(exr_path, gamma_correct_exr=False)

            assert result_default is not None
            assert result_explicit is not None

            np.testing.assert_array_equal(
                result_default,
                result_explicit,
                err_msg=(
                    "read_image_frame(path) and read_image_frame(path, "
                    "gamma_correct_exr=False) should produce identical results."
                ),
            )


# ---------------------------------------------------------------------------
# 3.2: Standard image path reads uint8 normalized to [0,1] float32
# ---------------------------------------------------------------------------


class TestPreservationStandardImageRead:
    """**Validates: Requirements 3.2**

    For PNG/JPG/TIFF with input_is_linear=False, data is read as uint8,
    divided by 255, and the result is float32 in [0, 1].
    """

    @given(data=uint8_pixel_arrays)
    @settings(max_examples=50, deadline=None)
    def test_png_read_returns_uint8_normalized(self, data: np.ndarray) -> None:
        """For all uint8 arrays, standard image read returns
        array.astype(float32) / 255.0.

        **Validates: Requirements 3.2**
        """
        with tempfile.TemporaryDirectory() as tmpdir:
            png_path = os.path.join(tmpdir, "test.png")
            _write_png(png_path, data)

            result = read_image_frame(png_path)
            assert result is not None, "read_image_frame returned None for PNG"

            # Reconstruct expected: read as uint8 BGR, convert to RGB, / 255
            raw = cv2.imread(png_path)
            raw_rgb = cv2.cvtColor(raw, cv2.COLOR_BGR2RGB)
            expected = raw_rgb.astype(np.float32) / 255.0

            np.testing.assert_array_equal(
                result,
                expected,
                err_msg=(
                    "Standard image read should return uint8 data normalized to [0,1] float32 via division by 255."
                ),
            )

    @given(data=uint8_pixel_arrays)
    @settings(max_examples=50, deadline=None)
    def test_png_result_dtype_and_range(self, data: np.ndarray) -> None:
        """Standard image read always returns float32 in [0, 1].

        **Validates: Requirements 3.2**
        """
        with tempfile.TemporaryDirectory() as tmpdir:
            png_path = os.path.join(tmpdir, "test.png")
            _write_png(png_path, data)

            result = read_image_frame(png_path)
            assert result is not None

            assert result.dtype == np.float32, f"Expected float32 dtype, got {result.dtype}"
            assert result.min() >= 0.0, "Result contains negative values"
            assert result.max() <= 1.0, "Result contains values > 1.0"
