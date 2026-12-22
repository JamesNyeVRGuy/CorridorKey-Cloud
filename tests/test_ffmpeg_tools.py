import shutil
import subprocess

import pytest

from backend import ffmpeg_tools
from backend.ffmpeg_tools import extract_frames


@pytest.mark.parametrize(
    "help_output, expected",
    [("-fps_mode <mode>", ["-fps_mode", "passthrough"]), ("-vsync <mode>", ["-vsync", "passthrough"])],
)
def test_passthrough_option_follows_ffmpeg_capability(monkeypatch, help_output, expected):
    ffmpeg_tools._supports_fps_mode.cache_clear()
    monkeypatch.setattr(
        ffmpeg_tools.subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(args[0], 0, help_output, ""),
    )

    assert ffmpeg_tools._passthrough_args("ffmpeg-test") == expected
    # Capability checks are cached by executable path.
    monkeypatch.setattr(ffmpeg_tools.subprocess, "run", lambda *args, **kwargs: pytest.fail("not cached"))
    assert ffmpeg_tools._passthrough_args("ffmpeg-test") == expected
    ffmpeg_tools._supports_fps_mode.cache_clear()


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
