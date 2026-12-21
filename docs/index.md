# CorridorKey

CorridorKey is a deep-learning keying engine for VFX compositing: it
estimates per-pixel alpha mattes from footage shot over green or blue
screens, and composites the result over plates.

## Where Things Live

- **Engine internals** — the handover guide ([LLM_HANDOVER.md](LLM_HANDOVER.md))
  covers the v2-only architecture, weights layout, and dataflow contract.
- **Deployment** — `deploy/DEPLOY.md` in the repository root documents the
  cloud stack (Supabase auth, web server, render-farm nodes), the v2 model
  weights, GPU memory planning, and Swarm deployment.
- **Quick start & CLI** — the repository `README.md` covers installation,
  the web UI, and the local CLI wizard.

## Model Weights

CorridorKey v2 weights and foundation models are not shipped with the
repository. Provision them once per server (GPU nodes fetch them on startup,
see the deployment guide):

```bash
python scripts/download_weights.py
```

This downloads the main model, normalization stats, and the foundation
checkpoints (C-RADIO, MoGe, RVM) into `weights/` and `vfms/`.
