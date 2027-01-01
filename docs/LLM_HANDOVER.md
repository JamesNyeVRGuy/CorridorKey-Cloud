# CorridorKey Cloud Handover Guide

CorridorKey Cloud is a web service for processing green-screen footage. The
cloud API and GPU nodes use CorridorKey 2.0 (`corridorkey/`) for every
inference job. `backend/v2_engine.py` is the only backend inference engine;
legacy `engine` request fields are accepted during upgrades and ignored.

## Components

- `web/frontend/` contains the Vite user interface.
- `web/api/` contains the FastAPI application, job queue integration, and
  worker endpoints.
- `web/node/` contains the GPU node agent. It syncs the v2 keyer and foundation
  weights at startup, then runs inference and pipeline jobs.
- `backend/` contains clip state, job queue, service, and v2 engine code.
- `corridorkey/` contains the v2 model and runtime. `third_party/MoGe/` contains
  the MoGe utilities loaded by the runtime.
- `clip_manager.py` and the older root CLI still contain local legacy workflow
  code. They are separate from the cloud node/API inference path and are not
  packaged into the node image.

## Inference and pipeline behavior

CorridorKey 2.0 processes a complete clip in one inference job and produces
alpha natively. Frame ranges and multi-GPU clip sharding do not apply. Pipeline
jobs preserve video extraction and stitching, and use one whole-clip inference
job between those steps. Legacy GVM and VideoMaMa job types were removed; stored
or in-flight values map to v2 inference on load and claim.

`backend/service.py` owns service-level inference, while
`backend/v2_engine.py` invokes the `corridorkey` runtime. Keep output handling,
job cancellation, and isolated temporary scratch paths intact when changing
the engine boundary. Video extraction and stitching are non-inference work and
must remain available independently of the model engine.

## Weights and node rollout

The node syncs only these model sets from the server:

- CorridorKey 2.0 checkpoint and normalization statistics under `weights/`.
- C-RADIO, MoGe, and RVM foundation assets under `vfms/`.

The sync code verifies the server manifest and file hashes, protects against
path traversal, serializes concurrent downloads per file, and caches local
hash checks using file metadata and the pinned digest. Keep those checks when
changing the sync protocol. Frozen Windows builds resolve their weight root
from `CK_WEIGHTS_DIR` or the bundled resource directory.

After a node image or code update, the node downloads missing v2 weights during
startup. Existing v1 checkpoint, GVM, and VideoMaMa volumes are no longer read
by the cloud node and can be removed once the rollout is complete. Compose
configurations use persistent v2 weight and foundation-model directories.

## Useful checks

Run `ruff check` and `ruff format --check` on changed Python files, followed by
the pytest suite. Validate any changed deployment file with
`docker compose -f <file> config -q`. GPU parity and performance checks require
the project CUDA environment and an available GPU.
