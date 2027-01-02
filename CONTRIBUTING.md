# Contributing to CorridorKey Cloud

Thanks for your interest in improving CorridorKey Cloud! Whether you're a VFX artist, a pipeline TD, or a machine learning researcher, contributions of all kinds are welcome — bug reports, feature ideas, documentation fixes, and code.

## Legal Agreement

By contributing to this project, you agree that your contributions will be licensed under the project's **[CorridorKey Licence](LICENSE)**.

By submitting a Pull Request, you specifically acknowledge and agree to the terms set forth in **Section 6 (CONTRIBUTIONS)** of the license. This ensures that Corridor Digital maintains the full right to use, distribute, and sublicense this codebase, including PR contributions. This is a project for the community, and will always remain freely available here.

## Getting Started

### Prerequisites

- Python 3.11 to 3.13
- Node.js 20 or newer, for the web UI
- [uv](https://docs.astral.sh/uv/) for dependency management

### Dev Setup

```bash
git clone https://github.com/JamesNyeVRGuy/CorridorKey-Cloud.git
cd CorridorKey-Cloud
uv sync --group dev --extra web    # installs all dependencies + dev tools (pytest, ruff)
```

That's it. No manual virtualenv creation, no `pip install` — uv handles everything.

### Running the Web Stack

Use the compose files under `deploy/` (Postgres is required), or the hot-reload stack in [`develop/`](develop/README.md):

```bash
# Full development stack (builds from source, includes Supabase and Postgres)
cd deploy
cp .env.example .env
docker compose -f docker-compose.dev.yml --env-file .env up -d --build
# Or use ./dev-up.sh
```

For production/self-hosted deployments, use `deploy/docker-compose.supabase.yml` with `deploy/docker-compose.web.yml` (or `./prod-up.sh`). See [deploy/DEPLOY.md](deploy/DEPLOY.md) for configuration details.

### Running Tests

```bash
uv run pytest              # run all tests
uv run pytest -v           # verbose (shows each test name)
uv run pytest -m "not gpu" # skip tests that need a CUDA GPU
uv run pytest --cov        # show test coverage (sources and branch mode configured in pyproject.toml)
```

PostgreSQL tests use one local Docker container automatically when Docker is available. To use an existing PostgreSQL server instead, set `CK_TEST_PG_DSN` to its connection string before running pytest; CI supplies this setting with its PostgreSQL service.

Most tests run in a few seconds and don't need a GPU or model weights. Tests that require CUDA are marked with `@pytest.mark.gpu` and will be skipped automatically if no GPU is available.

### Apple Silicon (Mac) Notes

If you are contributing on an Apple Silicon Mac, there are a few extra things to be aware of.

**`uv.lock` drift:** Running `uv run pytest` on macOS regenerates `uv.lock` with macOS-specific dependency markers. **Do not commit this file.** Before staging your changes, always run:

```bash
git restore uv.lock
```

### Linting and Formatting

```bash
uv run ruff check          # check for lint errors
uv run ruff format --check # check formatting (no changes)
uv run ruff format         # auto-format your code
```

CI runs both checks on every pull request. Running them locally before pushing saves a round-trip.

## Making Changes

### Pull Requests

1. Fork the repo and create a branch for your change
2. Make your changes
3. Run `uv run pytest` and `uv run ruff check` to make sure everything passes
4. Open a pull request against `develop`

In your PR description, focus on **why** you made the change, not just what changed. If you're fixing a bug, describe the symptoms. If you're adding a feature, explain the use case. A couple of sentences is plenty.

### What Makes a Good Contribution

- **Bug fixes** — especially for edge cases in EXR/linear workflows, color space handling, or platform-specific issues
- **Tests** — more test coverage is always welcome, particularly for `backend/` and `web/node/`
- **Documentation** — better explanations, usage examples, or clarifying comments in tricky code
- **Performance** — reducing GPU memory usage, speeding up frame processing, or optimizing I/O

### Code Style

- The project uses [ruff](https://docs.astral.sh/ruff/) for both linting and formatting
- Lint rules: `E, F, W, I, B` (basic style, unused imports, import sorting, common bug patterns)
- Line length: 120 characters
- `corridorkey/` (the CorridorKey 2.0 model) and `third_party/` come from [upstream](https://github.com/nikopueringer/CorridorKey2.0) and are not linted. Keep changes there small, so that new upstream versions are easy to take over

### Model Weights

The weights are **not** in the git repo, and the tests don't need them. Nodes download them on first start. To fetch them by hand, run `uv run python scripts/download_weights.py`.

## Questions?

Join the [Discord](https://discord.gg/zvwUrdWXJm) — it's the fastest way to get help or discuss ideas before opening a PR.
