# CorridorKey

CorridorKey is a deep-learning keying engine for VFX compositing: it
estimates per-pixel alpha mattes from footage shot over green or blue
screens, and composites the result over plates.

## Where Things Live

- **Engine internals** — the handover guide ([LLM_HANDOVER.md](LLM_HANDOVER.md))
  covers the v2 architecture, the `CK_ENGINE_VERSION` v1/v2 engine switch
  (v1 default, canary rollout of v2), the weights layout, and the dataflow
  contract. Start here for deep work on the codebase.
- **Deployment** — `deploy/DEPLOY.md` in the repository root documents the
  cloud stack (Supabase auth, web server, render-farm nodes), the v2 model
  weights, GPU memory planning, and Swarm deployment.
- **Quick start & CLI** — the repository `README.md` covers installation,
  the web UI, and the local CLI wizard.

## Model Weights

CorridorKey v2 weights and foundation models (and, while `CK_ENGINE_VERSION`
is still `v1`, the v1 weights) are not shipped with the
repository. Provision them once per server (main server and GPU nodes
fetch them via the node agent, see the deployment guide):

```bash
python scripts/download_weights.py
```

This downloads the main model, normalization stats, and the foundation
checkpoints (C-RADIO, MoGe, RVM) into `weights/` and `vfms/`.