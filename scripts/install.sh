#!/usr/bin/env bash
# Concile installer entry point.
#
#   scripts/install.sh [--antigravity] [--codex|--chatgpt] [--claude] [--hermes] [--all]
#                      [--no-build] [--dry-run] [--copy-runtime] [--uninstall]
#
# Builds the single-file UI bundle (when ui/node_modules exists) and delegates all host
# configuration to the stdlib-only, fail-closed Python installer (scripts/concile_install.py).
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PYTHON="${CONCILE_PYTHON:-/usr/bin/python3}"

if ! "$PYTHON" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)' 2>/dev/null; then
  echo "Concile requires Python >= 3.9 (set CONCILE_PYTHON to a suitable interpreter)." >&2
  exit 2
fi

DO_BUILD=1
for arg in "$@"; do
  [[ "$arg" == "--no-build" ]] && DO_BUILD=0
done

if [[ "$DO_BUILD" -eq 1 && -d "$REPO_ROOT/ui/node_modules" ]]; then
  echo "==> Building Concile single-file UI bundle..."
  (cd "$REPO_ROOT/ui" && npm run build >/dev/null)
fi

exec "$PYTHON" "$REPO_ROOT/scripts/concile_install.py" "$@"
