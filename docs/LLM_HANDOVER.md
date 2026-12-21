# CorridorKey: LLM Handover Guide

This document is the technical entry point for working on **CorridorKey Cloud**, an
AI green-screen keying service for professional VFX pipelines. It covers the
architecture, the CorridorKey 2.0 ("v2") inference stack, the runtime asset
layout, and the checks every change must pass.

---

## 1. Project Overview & Architecture

CorridorKey Cloud is a web service: users upload green-screen footage or image
sequences, jobs are sharded across available GPUs, and production-ready EXR
output is returned. No GPU is required on the user's end.

**Components:**

*   `web/frontend/` — the web UI (Vite dev server, port 5173 in dev).
*   `web/api/` — FastAPI application: auth (Supabase), projects, clips, jobs,
    worker endpoints, status.
*   `backend/` — shared service layer used by both the API worker and the node
    agent: `project.py`, `clip_state.py`, `job_queue.py`, `service.py`,
    `v2_engine.py`, `frame_io.py`, `validators.py`, `errors.py`.
*   `web/node/` — the GPU node agent (`python -m web.node`): polls for jobs,
    runs inference, syncs weights from the main server (`weight_sync.py`).
*   `corridorkey/` — the **vendored CorridorKey v2 package** (see §2). This is
    the only inference engine used by the cloud pipeline.
*   `third_party/` — external runtime deps that cannot live in `corridorkey/`
    (currently `MoGe`, loaded by inserting this directory into `sys.path`).
*   Root `device_utils.py` — centralized cross-platform device selection
    (`CORRIDORKEY_DEVICE` env var: `auto`/`cuda`/`mps`/`cpu`, ROCm detection).
    It is imported at module scope by both the backend and the CLI and **must
    remain at the repository root**.
*   Root CLI — `clip_manager.py` (pipeline logic) + `corridorkey_cli.py`
    (Typer entry point, packaged by the root `Dockerfile`). Note: this local
    CLI still drives the **v1** engines (see §3); the cloud pipeline is v2-only.

## 2. The CorridorKey v2 Model (`corridorkey/`)

The vendored package replaces the v1 Hiera backbone + CNN refiner with a
two-stage transformer pipeline plus frozen foundation features. The top-level
model is `corridorkey/model.py::CorridorKeyV3`.

*   **Stage 1 (`stage1.py`)** — "baton producer": a pure-transformer
    spatiotemporal encoder/decoder on the /16 ↔ /64 pyramid. Patchifies RGB +
    hint (patch 16), runs full-spatial and Swin/CSwin 3D blocks, concatenates
    frozen foundation features, and emits a `baton` tensor (d=512 at /16) plus
    auxiliary predictions at /2.
*   **Stage 2 (`stage2.py`)** — refinement at /16: concatenates the stage-1
    baton with a patchified RGB stream, runs mixed spatial/Swin attention, then
    depatchifies to full resolution. Outputs refined `alpha` and `fg`.
*   **Foundations (`foundations.py`)** — frozen feature extractors producing
    per-token features at /64:
    *   **C-RADIOv4-SO400M** (`nvidia/C-RADIOv4-SO400M`): input (H/4, W/4),
        patch 16 → /64 grid.
    *   **MoGe-ViT-B** (`Ruicheng/moge-2-vitb-normal`): input (7H/32, 7W/32),
        patch 14 → /64 grid.
    Features are normalized per-channel by precomputed stats
    (`weights/foundation_stats.safetensors`); without stats, normalization is
    pass-through.
*   **RVM (`rvm.py`)** — PyTorch port of the representations4d Recurrent Video
    MAE (representation path only, ~33M of the 67M-param checkpoint) for
    temporal propagation of features/state.
*   **Runtime (`runtime.py`)** — `RuntimePaths`, `load_model`,
    `run_inference`, `InferenceConfig`, `WriterConfig`, and the EXR/video
    writers (`video_io.py`). `prepare_runtime_environment()` sets
    `HF_HUB_OFFLINE=1` / `TRANSFORMERS_OFFLINE=1` and puts `third_party/MoGe`
    on `sys.path`.

**Forward contract (model.py):** RGB is **asinh-encoded scene-linear**
`(B, T, 3, H, W)`; hint is `(B, T, 1, H, W)` in [0, 1]; H and W must be
multiples of 64 (the runtime pads inputs to `shape_quantum`, default 128, so
Hann windows divide the /16 grid cleanly). Outputs include stage-2 `alpha` and
`fg`, stage-1 aux heads, and optional bottleneck/baton debug tensors.

## 3. v1 / v2 Coexistence (Do Not Confuse These)

The repository still contains the v1 engines — but they serve **only the local
CLI**, not the cloud:

*   **Cloud pipeline is v2-only.** `backend/service.py` runs every clip
    through the vendored `corridorkey` package via `backend/v2_engine.py`,
    whole-clip in a single pass. CorridorKey v2 produces alpha natively, so the
    GVM / VideoMaMa hint pre-passes no longer exist: `run_gvm()` and
    `run_videomama()` are aliases that run full v2 inference, kept so existing
    job payloads and call sites (`web/api/worker.py`, `web/node/agent.py`,
    `web/shared/gpu_subprocess.py`) keep working. Legacy knobs
    (`auto_despeckle`, `despeckle_size`, `refiner_scale`) are handled internally
    by v2; `v2_engine` logs a warning if the UI sends them non-default.
*   **Local CLI is still v1.** `clip_manager.py` drives `CorridorKeyModule`
    (keying), `gvm_core`, `VideoMaMaInferenceModule`, and `BiRefNetModule`
    (alpha-hint generation). Those v1 directories (`CorridorKeyModule/`,
    `gvm_core/`, `VideoMaMaInferenceModule/`, `BiRefNetModule/`) remain in the
    repo for the CLI, but the **node/GPU images no longer ship them** —
    `web/Dockerfile.node` copies `corridorkey/` and `third_party/` instead.
*   Clip state reflects the change: `backend/clip_state.py` allows
    `RAW/MASKED → COMPLETE` and no longer requires an `alpha_asset` for
    completion (there is no hint pre-pass in v2).

When changing inference behavior, ask first which side owns it: cloud
(`corridorkey/` + `backend/` + `web/node/`) or local CLI (`clip_manager.py`).

## 4. Runtime Assets & Weights Layout

v2 weights live in two host directories at the repository root, provisioned by
`scripts/download_weights.py`:

```
weights/
  corridorkey_v2.safetensors      main keying model (HF: nikopueringer/CorridorKey2.0)
  foundation_stats.safetensors    precomputed C-RADIO/MoGe normalization stats
vfms/
  rvm/pretrain_rvm_small16_256_204031069.npz
  moge/model.pt                   Ruicheng/moge-2-vitb-normal
  cradio/C-RADIOv4-SO400M         nvidia/C-RADIOv4-SO400M
```

*   `corridorkey.runtime.RuntimePaths.from_package()` resolves these paths
    against the **repository root** (not the package directory):
    `weights/corridorkey_v2[.safetensors|.pt]`, `weights/foundation_stats`,
    and the three `vfms/` assets above.
*   **Offline-first loading.** The bundled snapshot loader is primary. The
    HuggingFace `AutoModel.from_pretrained(..., local_files_only=True)` path is
    a fallback only, reading from the HF cache (`HF_HOME`, default
    `/app/.cache/huggingface` in containers). `HF_TOKEN` is only needed for
    gated repos on that fallback path.
*   **Container mounts.** Node/dev compose files mount `${CK_WEIGHTS_DIR:-./weights}:/app/weights`,
    `${CK_VMS_DIR:-./vfms}:/app/vfms`, and an HF-cache volume
    (`node-hf-cache` / `hf-cache`) at `/app/.cache/huggingface`, passing
    `HF_HOME`/`HF_TOKEN`. The hardened node image runs with `read_only: true`,
    so the HF cache **must** be a volume.
*   The node image intentionally does **not** include
    `scripts/download_weights.py`; weights are provisioned on the main server
    and synced to nodes by the node agent (`web/node/weight_sync.py`).
*   VRAM planning helpers: `estimate_peak_vram_gb(megapixels, frames,
    low_vram)` and `select_vram_profile` (margin: ×1.1 scale + 0.3 GB).

## 5. Critical Dataflow Properties (Do Not Break These)

1.  **v2 EXR contract** (`backend/v2_engine.py`, writer in
    `corridorkey/runtime.py`): `fg`, `checker` and `cutout` color is
    **scene-linear, unclamped** float; `alpha` is a matte clamped to [0, 1].
    PNG publication sRGB-encodes the RGB channels; EXR-to-EXR publication is a
    lossless copy. v2 writes BGR(A) order, which matches `cv2.imwrite`'s
    expectation — do not add a channel swap.
2.  **Output layout** — `Output/{FG, Matte, Comp, Processed}`:
    *   `Processed`: 4-channel EXR, linear, premultiplied RGBA.
    *   `FG`: 3-channel EXR (foreground color).
    *   `Matte`: 1-channel EXR, linear alpha.
    *   `Comp`: sRGB PNG over a checkerboard, quick preview only.
3.  **Color math** lives in `corridorkey/color_utils.py`
    (`linear_to_srgb`, `srgb_to_linear`, premultiply, despill). If the user
    reports "crushed shadows" or "dark fringes", suspect a sRGB↔linear step in
    the wrong order — and never substitute an approximate gamma 2.2 curve for
    the piecewise real sRGB transfer functions.
4.  **OpenEXR**: `OPENCV_IO_ENABLE_OPENEXR=1` must be set before any `cv2`
    import touching `.exr` files (`frame_io.py` and the CLI do this).
5.  **Inference entry points**: cloud clips go through
    `backend.service.run_inference()` → `v2_engine.run_clip_inference()`
    (per-clip scratch directory) → `publish_outputs()`. A
    `.corridorkey_manifest.json` is written next to the outputs.

## 6. The Inference Pipeline (Cloud)

1.  Upload creates a project + clip (`RAW`); a job is queued.
2.  A GPU worker — the node agent (`web/node/`) or the API worker — picks it
    up and calls `backend.service.run_inference()`.
3.  `v2_engine.load_runtime_model()` caches the model; a single-model-residency
    policy (one model on the GPU at a time, behind the service's GPU lock)
    manages eviction.
4.  `run_clip_inference()` runs the v2 pipeline into a per-clip scratch
    directory; `publish_outputs()` copies results into the cloud `Output/`
    layout (see §5).
5.  Clip state advances to `COMPLETE`; progress is reported via the
    `on_progress` callback (per-frame).

The local CLI (`corridorkey_cli.py` → `clip_manager.py`) is a separate,
v1-based wizard path used for offline work; it shares only `backend.frame_io`
and `device_utils`.

## 7. Development Stack & Checks

*   **Dev compose** (`develop/`): base `compose.yaml` + `compose.supabase.yaml`
    + `compose.node.yaml` (+ `compose.gpu.yaml` for GPU). The `api` service
    bind-mounts `web/`, `backend/`, `corridorkey/`, `third_party/` and
    `device_utils.py` for hot reload; weights/vfms/HF-cache come from host
    volumes (`CK_WEIGHTS_DIR`, `CK_VMS_DIR`, named `hf-cache`).
*   **Deploy compose** (`deploy/`): `docker-compose.node.yml` and
    `docker-compose.node-hardened.yml` (read-only root, `cap_drop: ALL`,
    `no-new-privileges`, non-root user), `docker-compose.web.yml`
    (production web stack), `docker-compose.dev.yml`.
*   **Checks** (run before finishing any change):

    ```
    uv run --group dev --extra web pytest -q -m "not gpu"
    uvx ruff check .
    uvx ruff format --check web tests backend
    ```

*   Tests live in `tests/`: import smoke tests for the v2 package and backend,
    color/gamma regression tests, device-selection tests, CLI tests, and an
    end-to-end workflow test. GPU-marked tests are excluded by `-m "not gpu"`.

## 8. Pointers for Future Work

*   **Training code is deliberately absent** from the inference package. Keep
    `corridorkey/` pristine; do not add training logic (gradient checkpointing,
    aux-loss returns, `.detach()` paths) to it.
*   **PointRend** appears only in old history; it was replaced by the v2
    architecture.
*   **GVM / VideoMaMa / BiRefNet** are legacy: cloud jobs no longer use them
    (see §3). The v1 directories exist solely for the local CLI.
*   When touching `web/api/`, remember the parallel ownership of that tree;
    when touching containers, re-validate with
    `docker compose -f <file> config -q` (duplicate keys in `deploy/.env`
    resolve first-wins, so check the whole file when adding variables).