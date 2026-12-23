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


def test_untrusted_video_commands_restrict_protocol_and_frame_count(monkeypatch, tmp_path):
    calls = []
    ffprobe_json = (
        '{"streams":[{"codec_type":"video","r_frame_rate":"24/1","nb_frames":"2",'
        '"width":32,"height":32,"codec_name":"h264"}],"format":{"duration":"0.1"}}'
    )
    monkeypatch.setattr(ffmpeg_tools, "find_ffprobe", lambda: "ffprobe-test")
    monkeypatch.setattr(
        ffmpeg_tools.subprocess,
        "run",
        lambda cmd, **_kwargs: calls.append(cmd) or subprocess.CompletedProcess(cmd, 0, ffprobe_json, ""),
    )
    info = ffmpeg_tools.probe_video("/tmp/-hostile.mp4", input_format="mov", protocol_whitelist="file")
    assert info["frame_count"] == 2
    probe_cmd = calls[0]
    assert probe_cmd[probe_cmd.index("-protocol_whitelist") + 1] == "file"
    assert probe_cmd[probe_cmd.index("-f") + 1] == "mov"
    assert probe_cmd[-1] == "file:///tmp/-hostile.mp4"

    class Process:
        stderr = iter(())
        returncode = 0

        @staticmethod
        def poll():
            return 0

        @staticmethod
        def wait(timeout=None):
            return 0

    monkeypatch.setattr(ffmpeg_tools, "find_ffmpeg", lambda: "ffmpeg-test")
    monkeypatch.setattr(ffmpeg_tools, "_supports_fps_mode", lambda _ffmpeg: True)
    monkeypatch.setattr(
        ffmpeg_tools.subprocess,
        "Popen",
        lambda cmd, **_kwargs: calls.append(cmd) or Process(),
    )
    count = ffmpeg_tools.extract_frames(
        "/tmp/-hostile.mp4",
        str(tmp_path / "frames"),
        total_frames=2,
        max_frames=2,
        input_format="mov",
        timeout=1,
    )
    assert count == 0
    extract_cmd = calls[-1]
    assert extract_cmd[extract_cmd.index("-protocol_whitelist") + 1] == "file"
    assert extract_cmd[extract_cmd.index("-f") + 1] == "mov"
    assert extract_cmd[extract_cmd.index("-frames:v") + 1] == "2"
    assert "file:///tmp/-hostile.mp4" in extract_cmd


def test_alpha_hint_sequence_video_is_lossless_grayscale(tmp_path):
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        pytest.skip("ffmpeg is not installed")
    frames = tmp_path / "frames"
    frames.mkdir()
    values = [0, 37, 129, 255]
    for index, value in enumerate(values):
        import cv2
        import numpy as np

        assert cv2.imwrite(str(frames / f"frame_{index:06d}.png"), np.full((8, 8), value, dtype=np.uint8))
    output = tmp_path / "hint.mkv"
    ffmpeg_tools.stitch_video(
        str(frames),
        str(output),
        codec="ffv1",
        crf=None,
        pixel_format="gray",
    )
    import cv2

    cap = cv2.VideoCapture(str(output))
    decoded = []
    while True:
        ok, frame = cap.read()
        if not ok:
            break
        decoded.append(int(frame[0, 0, 0]))
    cap.release()
    assert decoded == values
