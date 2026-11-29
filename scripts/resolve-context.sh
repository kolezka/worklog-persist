#!/usr/bin/env bash
# Resolve the identity and Outline address of the current work item.
# Thin wrapper: the logic lives in resolve_context.py (it parses the plugin's
# YAML config). Usage: resolve-context.sh [task-slug]
set -euo pipefail
resolver="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/resolve_context.py"
if command -v uv >/dev/null 2>&1; then
  exec uv run --no-config --no-project --isolated --with 'PyYAML==6.0.3' python -I "$resolver" "$@"
fi
exec python3 "$resolver" "$@"
