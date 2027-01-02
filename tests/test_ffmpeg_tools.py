import json
import shutil
import subprocess
import threading

import cv2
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


def _video(path, *filters, rate="30", codec=("-c:v", "libx264")):
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        pytest.skip("ffmpeg is not installed")
    source = ["-f", "lavfi", "-i", f"testsrc2=s=160x90:r={rate}:d=4"]
    subprocess.run([ffmpeg, "-loglevel", "error", *source, *filters, *codec, str(path)], check=True)
    return str(path)


def _frames(folder):
    return [f.read_bytes() for f in sorted(folder.iterdir())]


@pytest.mark.parametrize("variable_rate", [False, True])
def test_restarted_extraction_matches_an_uninterrupted_one(tmp_path, variable_rate):
    drop = ("-vf", "select='not(between(n,30,50))'", "-fps_mode", "vfr") if variable_rate else ()
    video = _video(tmp_path / "v.mp4", *drop)
    whole, restarted = tmp_path / "whole", tmp_path / "restarted"
    count = extract_frames(video, str(whole))
    # What an interrupted run of an older version left behind: 20 frames in place.
    shutil.copytree(whole, restarted)
    for frame in sorted(restarted.iterdir())[20:]:
        frame.unlink()
    assert extract_frames(video, str(restarted)) == count
    assert _frames(restarted) == _frames(whole)


def test_cancelled_or_failed_extraction_leaves_no_frames(tmp_path):
    video = _video(tmp_path / "v.mp4")
    out = tmp_path / "Frames"
    cancelled = threading.Event()
    cancelled.set()
    assert extract_frames(video, str(out), cancel_event=cancelled) == 0
    with pytest.raises(RuntimeError, match="timed out"):
        extract_frames(video, str(out), timeout=0)
    with pytest.raises(RuntimeError, match="failed with code"):
        extract_frames(str(tmp_path / "missing.mp4"), str(out), total_frames=5)
    assert not out.exists()
    assert not (tmp_path / "Frames.partial").exists()


def test_frames_appear_only_when_extraction_is_done(tmp_path):
    video = _video(tmp_path / "v.mp4")
    out = tmp_path / "Frames"
    seen = []
    extract_frames(video, str(out), on_progress=lambda *_: seen.append(out.exists()))
    assert seen and not any(seen)
    assert len(list(out.iterdir())) == 120
    assert not (tmp_path / "Frames.partial").exists()


@pytest.mark.parametrize(
    "stream_extra, expected",
    [
        ({}, (320, 180)),
        ({"side_data_list": [{"side_data_type": "Display Matrix", "rotation": 0}]}, (320, 180)),
        ({"side_data_list": [{"side_data_type": "Display Matrix", "rotation": 90}]}, (180, 320)),
        ({"side_data_list": [{"side_data_type": "Display Matrix", "rotation": -90}]}, (180, 320)),
        ({"side_data_list": [{"side_data_type": "Display Matrix", "rotation": 180}]}, (320, 180)),
        ({"side_data_list": [{"side_data_type": "Display Matrix", "rotation": -180}]}, (320, 180)),
        ({"side_data_list": [{"side_data_type": "Display Matrix", "rotation": 270}]}, (180, 320)),
        ({"side_data_list": [{"side_data_type": "Display Matrix", "rotation": -270}]}, (180, 320)),
        ({"side_data_list": [{"side_data_type": "Display Matrix", "rotation": 360}]}, (320, 180)),
        ({"side_data_list": [{"side_data_type": "Display Matrix", "rotation": 450}]}, (180, 320)),
        ({"side_data_list": [{"side_data_type": "Display Matrix", "rotation": -450}]}, (180, 320)),
        ({"tags": {"rotate": "0"}}, (320, 180)),
        ({"tags": {"rotate": "90"}}, (180, 320)),
        ({"tags": {"rotate": "-90"}}, (180, 320)),
        ({"tags": {"rotate": "180"}}, (320, 180)),
        ({"tags": {"rotate": "270"}}, (180, 320)),
        ({"tags": {"rotate": "450"}}, (180, 320)),
        ({"tags": {"rotate": "not-a-number"}}, (320, 180)),
        (
            {
                "side_data_list": [{"side_data_type": "Display Matrix", "rotation": 0}],
                "tags": {"rotate": "90"},
            },
            (320, 180),
        ),
        (
            {
                "side_data_list": [{"side_data_type": "Display Matrix", "rotation": "nan"}],
                "tags": {"rotate": "90"},
            },
            (180, 320),
        ),
    ],
)
def test_probe_video_applies_rotation_metadata(monkeypatch, stream_extra, expected):
    stream = {
        "codec_type": "video",
        "r_frame_rate": "24/1",
        "nb_frames": "2",
        "width": 320,
        "height": 180,
        "codec_name": "h264",
        **stream_extra,
    }
    ffprobe_json = json.dumps({"streams": [stream], "format": {"duration": "0.1"}})
    monkeypatch.setattr(ffmpeg_tools, "find_ffprobe", lambda: "ffprobe-test")
    monkeypatch.setattr(
        ffmpeg_tools.subprocess,
        "run",
        lambda cmd, **_kwargs: subprocess.CompletedProcess(cmd, 0, ffprobe_json, ""),
    )
    info = ffmpeg_tools.probe_video("/tmp/rotated.mp4")
    assert (info["width"], info["height"]) == expected


@pytest.mark.parametrize("angle", [0, 90, 180, 270])
def test_probe_video_matches_extracted_frame_size_for_rotation(tmp_path, angle):
    ffmpeg = shutil.which("ffmpeg")
    ffprobe = shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        pytest.skip("ffmpeg/ffprobe not installed")

    base = tmp_path / "base.mp4"
    subprocess.run(
        [
            ffmpeg,
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc=s=320x180:r=10:d=0.2",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            str(base),
        ],
        check=True,
    )
    rotated = tmp_path / f"rot_{angle}.mp4"
    write = subprocess.run(
        [
            ffmpeg,
            "-loglevel",
            "error",
            "-display_rotation:v:0",
            str(angle),
            "-i",
            str(base),
            "-c",
            "copy",
            str(rotated),
        ],
        capture_output=True,
        text=True,
    )
    if write.returncode != 0:
        pytest.skip(f"installed ffmpeg cannot write {angle} degree rotation flag: {write.stderr.strip()}")

    raw = subprocess.run(
        [ffprobe, "-v", "quiet", "-print_format", "json", "-show_streams", str(rotated)],
        capture_output=True,
        text=True,
        check=True,
    )
    vstream = next(s for s in json.loads(raw.stdout)["streams"] if s.get("codec_type") == "video")
    if angle != 0:
        has_flag = any(
            sd.get("side_data_type") == "Display Matrix" and "rotation" in sd
            for sd in (vstream.get("side_data_list") or ())
        ) or "rotate" in (vstream.get("tags") or {})
        if not has_flag:
            pytest.skip(f"installed ffmpeg did not write a {angle} degree rotation flag")

    info = ffmpeg_tools.probe_video(str(rotated))
    out_dir = tmp_path / f"frames_{angle}"
    count = extract_frames(str(rotated), str(out_dir))
    assert count > 0
    frame = cv2.imread(str(sorted(out_dir.glob("*.png"))[0]))
    assert frame is not None
    extracted_h, extracted_w = frame.shape[:2]
    assert (info["width"], info["height"]) == (extracted_w, extracted_h)
