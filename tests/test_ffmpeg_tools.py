import shutil
import subprocess

import pytest

from backend.ffmpeg_tools import extract_frames


def test_extract_frames_uses_supported_passthrough_mode(tmp_path):
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        pytest.skip("ffmpeg is not installed")

    source = tmp_path / "input.mp4"
    subprocess.run(
        [
            ffmpeg,
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=c=red:s=32x32:r=4",
            "-t",
            "0.5",
            "-c:v",
            "mpeg4",
            str(source),
        ],
        check=True,
        capture_output=True,
    )

    assert extract_frames(str(source), str(tmp_path / "frames")) == 2
