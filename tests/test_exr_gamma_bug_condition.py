"""read_image_frame converts linear EXR data with the piecewise sRGB curve, not pow(1/2.2)."""

from __future__ import annotations

import os
import tempfile

import cv2
import numpy as np
from hypothesis import given, settings
from hypothesis import strategies as st
from hypothesis.extra.numpy import arrays

from backend.frame_io import read_image_frame
from corridorkey.color_utils import linear_to_srgb

# ---------------------------------------------------------------------------
# Strategies
# ---------------------------------------------------------------------------

# Float32 pixel values in [0, 1] — the valid linear range for EXR data
linear_pixel_values = st.floats(min_value=0.0, max_value=1.0, allow_nan=False, allow_infinity=False)

# Small float32 RGB arrays representing EXR frame data
# Using small sizes (4x4 to 16x16) to keep tests fast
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

# Strategy that specifically targets the sRGB piecewise threshold region
# Values near 0.0031308 where naive pow(1/2.2) diverges from piecewise sRGB
threshold_pixel_values = st.one_of(
    # Values below the threshold (linear segment of sRGB)
    st.floats(
        min_value=0.0,
        # Use full 32-bit min value to satisfy Hypothesis
        max_value=0.0031308000907301903,
        allow_nan=False,
        allow_infinity=False,
        # Match float width to width in NumPy array
        width=32,
    ),
    # Values right around the threshold
    st.floats(
        # Use full 32-bit min value to satisfy Hypothesis
        min_value=0.0020000000949949026,
        # Use full 32-bit min value to satisfy Hypothesis
        max_value=0.004999999888241291,
        allow_nan=False,
        allow_infinity=False,
        # Match float width to width in NumPy array
        width=32,
    ),
    # Values above the threshold (power segment of sRGB)
    st.floats(
        # Use full 32-bit min value to satisfy Hypothesis
        min_value=0.0031308000907301903,
        max_value=1.0,
        allow_nan=False,
        allow_infinity=False,
        # Match float width to width in NumPy array
        width=32,
    ),
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _write_exr(path: str, rgb_data: np.ndarray) -> None:
    """Write a float32 RGB array as a BGR EXR file via OpenCV."""
    bgr = cv2.cvtColor(rgb_data.astype(np.float32), cv2.COLOR_RGB2BGR)
    cv2.imwrite(path, bgr)


# ---------------------------------------------------------------------------
# Defect 3: naive pow(1/2.2) vs piecewise sRGB in read_image_frame
# ---------------------------------------------------------------------------


class TestDefect3NaivePowVsPiecewiseSRGB:
    """**Validates: Requirements 1.3**

    read_image_frame(exr_path, gamma_correct_exr=True) should produce output
    matching linear_to_srgb() from color_utils.py, NOT np.power(data, 1/2.2).
    """

    @given(data=linear_pixel_arrays)
    @settings(max_examples=50, deadline=None)
    def test_gamma_corrected_exr_matches_piecewise_srgb(self, data: np.ndarray) -> None:
        """When gamma_correct_exr=True, the result must match the piecewise
        sRGB transfer function, not the naive pow(1/2.2) approximation.

        **Validates: Requirements 1.3**
        """
        with tempfile.TemporaryDirectory() as tmpdir:
            exr_path = os.path.join(tmpdir, "test.exr")
            _write_exr(exr_path, data)

            result = read_image_frame(exr_path, gamma_correct_exr=True)
            assert result is not None, "read_image_frame returned None"

            # The expected output: piecewise sRGB transfer function
            raw = cv2.imread(exr_path, cv2.IMREAD_UNCHANGED)
            if raw.ndim == 3 and raw.shape[2] == 4:
                raw = raw[:, :, :3]
            raw_rgb = cv2.cvtColor(raw, cv2.COLOR_BGR2RGB)
            linear_clamped = np.maximum(raw_rgb, 0.0).astype(np.float32)
            expected = linear_to_srgb(linear_clamped)

            np.testing.assert_allclose(
                result,
                expected,
                atol=1e-6,
                err_msg=(
                    "read_image_frame with gamma_correct_exr=True does not match "
                    "linear_to_srgb(). It likely uses naive pow(1/2.2) instead of "
                    "the piecewise sRGB transfer function."
                ),
            )

    @given(
        pixel_val=threshold_pixel_values,
    )
    @settings(max_examples=100, deadline=None)
    def test_threshold_region_divergence(self, pixel_val: float) -> None:
        """Specifically test values near the 0.0031308 threshold where
        naive pow(1/2.2) and piecewise sRGB diverge most.

        **Validates: Requirements 1.3**
        """
        # Create a small 2x2 image with the test pixel value
        data = np.full((2, 2, 3), pixel_val, dtype=np.float32)

        with tempfile.TemporaryDirectory() as tmpdir:
            exr_path = os.path.join(tmpdir, "threshold_test.exr")
            _write_exr(exr_path, data)

            result = read_image_frame(exr_path, gamma_correct_exr=True)
            assert result is not None

            expected = linear_to_srgb(data)

            np.testing.assert_allclose(
                result,
                expected,
                atol=1e-6,
                err_msg=(
                    f"At pixel value {pixel_val} (near sRGB threshold 0.0031308), "
                    f"read_image_frame produces {result.flat[0]:.8f} but piecewise "
                    f"sRGB expects {expected.flat[0]:.8f}. "
                    f"Naive pow(1/2.2) would give {np.power(pixel_val, 1.0 / 2.2):.8f}."
                ),
            )
