#!/usr/bin/env bash
# Lint + format check (requires uv on the host).
set -euo pipefail
cd "$(dirname "$0")/../.."

uv run ruff check
uv run ruff format --check