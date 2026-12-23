#!/usr/bin/env python3
"""Measure the seams left by splitting a clip into shards (dev tool, needs a GPU).

Renders the clip whole, then as N shards with a run-in (``--preroll``) and a
``--tail``, all with one pinned temporal profile, through the same
``keep_range`` publication path nodes use. Writes ``seam.csv`` (per frame) and
``summary.md`` comparing the stitched alpha/fg with the whole render.

    python scripts/shard_seam_test.py --clip <clip dir> --shards 2 3 \
        --preroll 0 40 80 --time-awareness auto medium --out <dir>

Weights are found the way the backend finds them (CK_WEIGHTS_DIR / CK_VMS_DIR).
The source clip is copied into ``--out`` and never written to.
"""

from __future__ import annotations

import argparse
import csv
import logging
import os
import shutil
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("OPENCV_IO_ENABLE_OPENEXR", "1")

import cv2  # noqa: E402
import numpy as np  # noqa: E402

from backend import v2_engine  # noqa: E402
from backend.natural_sort import natsorted  # noqa: E402
from backend.service import CorridorKeyService, InferenceParams, OutputConfig  # noqa: E402

FIXED_PROFILES = {"short": (8, 4), "medium": (24, 12), "long": (48, 24)}
METRICS = ("alpha_mean", "alpha_max", "fg_mean", "fg_max", "fgp_mean", "fgp_max")
OUTPUTS = OutputConfig(
    fg_enabled=True,
    fg_format="exr",
    matte_enabled=True,
    matte_format="exr",
    comp_enabled=False,
    processed_enabled=False,
)


def plan_shards(frames: int, shards: int, preroll: int, tail: int, stride: int) -> list[tuple[int, int, int, int]]:
    """(render_start, render_end, keep_start, keep_end) per shard.

    Windows are laid out from the first rendered frame, so the render start is
    moved back to a multiple of ``stride`` (1 to disable) to line them up with
    the whole render's windows.
    """
    edges = [round(i * frames / shards) for i in range(shards + 1)]
    plan = []
    for keep_start, next_start in zip(edges, edges[1:], strict=False):
        start = max(0, keep_start - preroll)
        start -= start % stride
        plan.append((start, min(frames - 1, next_start - 1 + tail), keep_start, next_start - 1))
    return plan


class Renderer:
    def __init__(self, source: Path, work: Path, profile: tuple[int, int], service: CorridorKeyService):
        self.source = source
        self.work = work
        self.profile = profile
        self.service = service
        self.cache: dict[tuple, Path] = {}
        self.seconds: dict[tuple, float] = {}

    def render(self, name: str, frame_range=None, keep_range=None) -> Path:
        """Render into an isolated clip dir and return its Output dir."""
        key = (frame_range, keep_range) if name != "whole_repeat" else (name,)
        if key in self.cache:
            return self.cache[key]
        clip_dir = self.work / name / "clip"
        clip_dir.mkdir(parents=True)
        (clip_dir / "Frames").symlink_to(self.source.resolve(), target_is_directory=True)
        clip = self.service.scan_clips(str(clip_dir.parent))[0]
        started = time.monotonic()
        self.service.run_inference(
            clip,
            InferenceParams(),
            output_config=OUTPUTS,
            frame_range=frame_range,
            keep_range=keep_range,
            temporal_profile={"chunk": self.profile[0], "stride": self.profile[1]},
        )
        self.seconds[key] = time.monotonic() - started
        print(f"== {name}: range={frame_range} keep={keep_range} {self.seconds[key]:.0f}s", flush=True)
        self.cache[key] = clip_dir / "Output"
        return self.cache[key]


def read(path: Path) -> np.ndarray:
    image = cv2.imread(str(path), cv2.IMREAD_UNCHANGED)
    if image is None:
        raise RuntimeError(f"Could not read {path}")
    return image.astype(np.float32)


def load_frame(output: Path, name: str) -> tuple[np.ndarray, np.ndarray]:
    alpha = read(output / "Matte" / name)
    return (alpha[..., 0] if alpha.ndim == 3 else alpha), read(output / "FG" / name)[..., :3]


def diff(a: tuple[np.ndarray, np.ndarray], b: tuple[np.ndarray, np.ndarray]) -> dict[str, float]:
    """Absolute differences of alpha, fg, and fg premultiplied by each alpha."""
    alpha = np.abs(a[0] - b[0])
    fg = np.abs(a[1] - b[1])
    premultiplied = np.abs(a[1] * a[0][..., None] - b[1] * b[0][..., None])
    values = {"alpha": alpha, "fg": fg, "fgp": premultiplied}
    return {f"{k}_{stat}": float(getattr(v, stat)()) for k, v in values.items() for stat in ("mean", "max")}


def baseline_of(output: Path, names: list[str]) -> dict[str, float]:
    """Mean frame-to-frame difference inside one render."""
    previous = load_frame(output, names[0])
    rows = []
    for name in names[1:]:
        current = load_frame(output, name)
        rows.append(diff(current, previous))
        previous = current
    return {metric: float(np.mean([row[metric] for row in rows])) for metric in METRICS}


def compare(whole: Path, outputs: list[Path], plan, names: list[str], window: int) -> list[dict]:
    boundaries = [shard[2] for shard in plan[1:]]
    rows = []
    for index, ((_start, _end, keep_start, keep_end), output) in enumerate(zip(plan, outputs, strict=True)):
        published = sorted(p.name for p in (output / "Matte").iterdir())
        if published != names[keep_start : keep_end + 1]:
            raise RuntimeError(f"Shard {index} published {len(published)} frames, expected {keep_start}-{keep_end}")
        for frame in range(keep_start, keep_end + 1):
            nearest = min(boundaries, key=lambda b: abs(frame - b + 0.5))
            rows.append(
                {
                    "frame": frame,
                    "shard": index,
                    "boundary": nearest,
                    "offset": frame - nearest,
                    "near_boundary": int(-window <= frame - nearest < window),
                    **diff(load_frame(whole, names[frame]), load_frame(output, names[frame])),
                }
            )
    return rows


def worst(rows: list[dict], metric: str) -> dict:
    return max(rows, key=lambda row: row[metric])


def summarise(setting: dict, rows: list[dict], baseline: dict) -> dict:
    near = [row for row in rows if row["near_boundary"]]
    judged = ("alpha_mean", "alpha_max", "fg_mean", "fg_max")
    result = dict(setting)
    for metric in METRICS:
        result[metric] = worst(near, metric)[metric]
        result[f"avg_{metric}"] = float(np.mean([row[metric] for row in rows]))
    result["passes"] = all(result[m] <= baseline[m] for m in judged)
    result["worst_frames"] = {
        boundary: worst([r for r in near if r["boundary"] == boundary], "alpha_mean")
        for boundary in sorted({r["boundary"] for r in near})
    }
    return result


def markdown(clip: Path, profiles: dict, baselines: dict, floors: dict, results: list[dict], notes: list[str]) -> str:
    out = ["# Shard seam test", "", f"Clip: `{clip}`", *notes]
    out.append("A later shard that starts at frame 0 renders the same history as the whole clip, so it proves nothing.")
    for mode, (chunk, stride) in profiles.items():
        baseline = baselines[mode]
        out += ["", f"## Time awareness `{mode}` (chunk {chunk}, stride {stride})", ""]
        out.append("Differences from the whole render; the worst frame within one window of a shard boundary.")
        out += [
            "",
            "| shards | preroll | tail | later shards start at | alpha mean | alpha max | fg mean | fg max "
            "| fg×alpha mean | passes |",
            "|---|---|---|---|---|---|---|---|---|---|",
        ]
        cells = ("alpha_mean", "alpha_max", "fg_mean", "fg_max", "fgp_mean")
        cells_text = " | ".join(f"{baseline[m]:.5f}" for m in cells)
        out.append(f"| **baseline** (frame to frame) | | | | {cells_text} | |")
        if mode in floors:
            cells_text = " | ".join(f"{floors[mode][m]:.5f}" for m in cells)
            out.append(f"| whole vs whole again | | | | {cells_text} | |")
        mine = [r for r in results if r["mode"] == mode]
        for r in mine:
            values = " | ".join(f"{r[m]:.5f}" for m in cells)
            verdict = "yes" if r["passes"] else "no"
            out.append(f"| {r['shards']} | {r['preroll']} | {r['tail']} | {r['starts']} | {values} | {verdict} |")
        out += ["", "Worst frame per boundary (by alpha mean):", ""]
        for r in mine:
            frames = ", ".join(
                f"boundary {b}: frame {w['frame']} ({w['alpha_mean']:.5f} / max {w['alpha_max']:.3f})"
                for b, w in r["worst_frames"].items()
            )
            out.append(f"- shards={r['shards']} preroll={r['preroll']}: {frames}")
        out.append("")
        prerolls = sorted({r["preroll"] for r in mine})
        passing = [p for p in prerolls if all(r["passes"] for r in mine if r["preroll"] == p)]
        if passing:
            tail = max(r["tail"] for r in mine if r["preroll"] == passing[0])
            out.append(f"**Recommended:** run-in {passing[0]}, tail {tail}.")
        else:
            out.append("**No tested setting** keeps the boundary differences at or below the baseline.")
    return "\n".join(out) + "\n"


def write_summary(args, profiles, baselines, floors, results, notes) -> None:
    rendered = {mode: profiles[mode] for mode in baselines}
    (args.out / "summary.md").write_text(markdown(args.clip, rendered, baselines, floors, results, notes))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--clip", type=Path, required=True, help="clip directory containing Frames/")
    parser.add_argument("--shards", type=int, nargs="+", default=[2])
    parser.add_argument("--preroll", type=int, nargs="+", default=[40])
    parser.add_argument("--tail", type=int, nargs="+", help="default: one chunk")
    parser.add_argument("--time-awareness", nargs="+", default=["auto"], choices=["auto", *FIXED_PROFILES])
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--no-align", action="store_true", help="do not move render starts onto the window stride")
    parser.add_argument("--repeat-whole", action="store_true", help="render whole twice to measure the noise floor")
    args = parser.parse_args()
    logging.basicConfig(level=logging.WARNING)

    work = args.out / "work"
    shutil.rmtree(work, ignore_errors=True)
    source = work / "source"
    source.mkdir(parents=True)
    frames = natsorted(
        p.name for p in (args.clip / "Frames").iterdir() if p.suffix.lower() in {".png", ".jpg", ".jpeg", ".exr"}
    )
    for name in frames:
        shutil.copyfile(args.clip / "Frames" / name, source / name)
    os.environ.setdefault("CK_TEMP_DIR", str(work / "tmp"))

    service = CorridorKeyService()
    service.detect_device()
    profiles = {}
    for mode in args.time_awareness:
        if mode == "auto":
            # Pin what auto picks for the whole clip, with the model resident as it would be.
            service._select_impl("v2").load_model(service._device)
            height, width = cv2.imread(str(source / frames[0]), cv2.IMREAD_UNCHANGED).shape[:2]
            shape = tuple((side + 127) // 128 * 128 for side in (height, width))
            chunk, stride, _low, _peak = v2_engine.select_vram_profile(shape, len(frames), v2_engine._vram_budget_gb())
            profiles[mode] = (chunk, stride)
        else:
            profiles[mode] = FIXED_PROFILES[mode]
        print(f"== {mode}: chunk/stride {profiles[mode]}", flush=True)

    baselines, floors, results, csv_rows = {}, {}, [], []
    done: dict[tuple[int, int], str] = {}
    notes = [f"Frames: {len(frames)}. Render starts {'not ' if args.no_align else ''}aligned to the window stride."]
    for mode, profile in profiles.items():
        if profile in done:
            notes.append(f"\n`{mode}` pins the same profile as `{done[profile]}`, so it has the same results.")
            continue
        done[profile] = mode
        renderer = Renderer(source, work / mode, profile, service)
        whole = renderer.render("whole")
        names = sorted(p.name for p in (whole / "Matte").iterdir())
        baselines[mode] = baseline_of(whole, names)
        if args.repeat_whole:
            again = renderer.render("whole_repeat")
            rows = [diff(load_frame(whole, n), load_frame(again, n)) for n in names]
            floors[mode] = {m: max(row[m] for row in rows) for m in METRICS}
        tails = args.tail or [profile[0]]
        for shards in args.shards:
            for preroll in args.preroll:
                for tail in tails:
                    stride = 1 if args.no_align else profile[1]
                    plan = plan_shards(len(names), shards, preroll, tail, stride)
                    outputs = [renderer.render(f"s{rs}-{re}_k{ks}-{ke}", (rs, re), (ks, ke)) for rs, re, ks, ke in plan]
                    rows = compare(whole, outputs, plan, names, max(profile[0], 24))
                    setting = {"mode": mode, "shards": shards, "preroll": preroll, "tail": tail}
                    starts = ", ".join(str(shard[0]) for shard in plan[1:])
                    results.append({**summarise(setting, rows, baselines[mode]), "starts": starts})
                    csv_rows += [{**setting, **row} for row in rows]
                    # Write after every setting so a long run can be read while it goes.
                    with open(args.out / "seam.csv", "w", newline="") as stream:
                        writer = csv.DictWriter(stream, fieldnames=list(csv_rows[0]))
                        writer.writeheader()
                        writer.writerows(csv_rows)
                    write_summary(args, profiles, baselines, floors, results, notes)
    # Again at the end: notes about deduplicated profiles are added after the last setting.
    write_summary(args, profiles, baselines, floors, results, notes)
    print((args.out / "summary.md").read_text())


if __name__ == "__main__":
    main()
