"""Source frames keep their full bit depth."""

import cv2
import numpy as np
import pytest

from corridorkey.video_io import read_image_rgb


def _read(tmp_path, pixels, ext=".png"):
    path = tmp_path / f"frame{ext}"
    assert cv2.imwrite(str(path), pixels)
    return read_image_rgb(path)


@pytest.mark.parametrize("channels", [1, 3, 4])
def test_16_bit_png_keeps_every_value(tmp_path, channels):
    values = np.arange(1000, 1064, dtype=np.uint16).reshape(8, 8)
    pixels = values if channels == 1 else np.dstack([values] * channels)
    image = _read(tmp_path, pixels)
    assert image.shape == (8, 8, 3) and image.dtype == np.float32
    assert np.array_equal(np.round(image[..., 0] * 65535), values)


@pytest.mark.parametrize("ext", [".png", ".jpg"])
def test_8_bit_frames_read_as_before(tmp_path, ext):
    pixels = np.random.default_rng(0).integers(0, 256, (8, 8, 3), np.uint8)
    image = _read(tmp_path, pixels, ext)
    expected = cv2.imread(str(tmp_path / f"frame{ext}"), cv2.IMREAD_COLOR)[..., ::-1]
    assert np.array_equal(image, expected.astype(np.float32) / 255.0)
