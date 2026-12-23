#!/usr/bin/env bash
# Run the repo test suite (delegates to ./test.sh at the repo root).
# Usage: ./test.sh [--no-gpu]
set -euo pipefail
exec "$(dirname "$0")/../../test.sh" "$@"