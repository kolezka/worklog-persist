#!/usr/bin/env bash
# Keep the daily status queue independent of the user's project and Python environment.
set -eu
script="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/daily_status.py"
if command -v uv >/dev/null 2>&1; then
  exec uv run --no-config --no-project --offline python -I "$script" "$@"
fi
exec python3 -I "$script" "$@"
