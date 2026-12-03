#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SHARED_DATA_DIR="${CONCILE_DATA_DIR:-$HOME/.concile}"
OLD_AGY_DB="$HOME/.gemini/antigravity/plugin_data/concile/concile.db"

DO_AGY=0
DO_CODEX=0
DO_CLAUDE=0
DO_HERMES=0
DO_BUILD=1

if [[ $# -eq 0 ]]; then
  DO_AGY=1; DO_CODEX=1; DO_CLAUDE=1; DO_HERMES=1
else
  for arg in "$@"; do
    case "$arg" in
      --all) DO_AGY=1; DO_CODEX=1; DO_CLAUDE=1; DO_HERMES=1 ;;
      --antigravity) DO_AGY=1 ;;
      --codex|--chatgpt) DO_CODEX=1 ;;
      --claude) DO_CLAUDE=1 ;;
      --hermes) DO_HERMES=1 ;;
      --no-build) DO_BUILD=0 ;;
      *) echo "Unknown option: $arg" >&2; exit 2 ;;
    esac
  done
  if [[ "$DO_AGY" -eq 0 && "$DO_CODEX" -eq 0 && "$DO_CLAUDE" -eq 0 && "$DO_HERMES" -eq 0 ]]; then
    DO_AGY=1; DO_CODEX=1; DO_CLAUDE=1; DO_HERMES=1
  fi
fi

if [[ "$DO_BUILD" -eq 1 && -d "$REPO_ROOT/ui/node_modules" ]]; then
  echo "==> Building Concile single-file UI bundle..."
  (cd "$REPO_ROOT/ui" && npm run build >/dev/null)
fi

echo "==> Preparing shared SQLite WAL database in $SHARED_DATA_DIR..."
mkdir -p "$SHARED_DATA_DIR/run"
chmod 700 "$SHARED_DATA_DIR" "$SHARED_DATA_DIR/run"
if [[ ! -f "$SHARED_DATA_DIR/concile.db" && -f "$OLD_AGY_DB" ]]; then
  echo "    Migrating existing Antigravity Concile DB safely via SQLite online backup..."
  /usr/bin/python3 - "$OLD_AGY_DB" "$SHARED_DATA_DIR/concile.db" <<'PY'
import sqlite3, sys, os
src = sqlite3.connect(sys.argv[1])
dst = sqlite3.connect(sys.argv[2])
with dst:
    src.backup(dst)
dst.close()
src.close()
os.chmod(sys.argv[2], 0o600)
print("    Migration complete:", sys.argv[2])
PY
fi

# 1. Google Antigravity Desktop Plugin
if [[ "$DO_AGY" -eq 1 ]]; then
  AGY_DEST="$HOME/.gemini/config/plugins/concile"
  mkdir -p "$AGY_DEST"
  cp "$REPO_ROOT/plugins/antigravity/plugin.json" "$AGY_DEST/plugin.json"
  /usr/bin/python3 - "$REPO_ROOT/concile_server.py" "$SHARED_DATA_DIR" "$AGY_DEST/mcp_config.json" <<'PY'
import json, sys
cfg = {
    "mcpServers": {
        "concile": {
            "command": "/usr/bin/python3",
            "args": [sys.argv[1], "--data-dir", sys.argv[2]],
        }
    }
}
with open(sys.argv[3], "w", encoding="utf-8") as fh:
    json.dump(cfg, fh, indent=2)
    fh.write("\n")
PY
  echo "[OK] Antigravity Desktop plugin -> $AGY_DEST"
fi

# 2. ChatGPT / Codex Desktop Plugin + config.toml MCP registration
if [[ "$DO_CODEX" -eq 1 ]]; then
  CODEX_DEST="$HOME/.codex/plugins/concile"
  mkdir -p "$CODEX_DEST/.codex-plugin" "$CODEX_DEST/skills/concile"
  cp "$REPO_ROOT/plugins/codex/.codex-plugin/plugin.json" "$CODEX_DEST/.codex-plugin/plugin.json"
  cp "$REPO_ROOT/plugins/codex/skills/concile/SKILL.md" "$CODEX_DEST/skills/concile/SKILL.md"
  /usr/bin/python3 - "$REPO_ROOT/concile_server.py" "$SHARED_DATA_DIR" "$CODEX_DEST/.mcp.json" "$HOME/.codex/config.toml" <<'PY'
import json, pathlib, re, sys

srv_path, data_dir, mcp_json_path, config_toml_path = sys.argv[1:5]
mcp_cfg = {
    "mcpServers": {
        "concile": {
            "command": "/usr/bin/python3",
            "args": [srv_path, "--data-dir", data_dir],
            "startup_timeout_sec": 15,
            "tool_timeout_sec": 3600,
        }
    }
}
pathlib.Path(mcp_json_path).write_text(json.dumps(mcp_cfg, indent=2) + "\n", encoding="utf-8")

toml_p = pathlib.Path(config_toml_path)
if toml_p.is_file():
    raw = toml_p.read_text(encoding="utf-8")
    block = (
        "\n[mcp_servers.concile]\n"
        'command = "/usr/bin/python3"\n'
        f'args = ["{srv_path}", "--data-dir", "{data_dir}"]\n'
        "startup_timeout_sec = 15\n"
        "tool_timeout_sec = 3600\n"
    )
    pattern = re.compile(r"(?ms)^\[mcp_servers\.concile\]\n.*?(?=^\[|\Z)")
    if pattern.search(raw):
        updated = pattern.sub(block.lstrip("\n"), raw)
    else:
        updated = raw.rstrip() + "\n" + block
    if updated != raw:
        toml_p.write_text(updated, encoding="utf-8")
PY
  echo "[OK] ChatGPT / Codex Desktop plugin -> $CODEX_DEST (+ ~/.codex/config.toml [mcp_servers.concile])"
fi

# 3. Claude Desktop App (SEP-1865 native MCP-App via claude_desktop_config.json)
if [[ "$DO_CLAUDE" -eq 1 ]]; then
  CLAUDE_DIR="$HOME/Library/Application Support/Claude"
  mkdir -p "$CLAUDE_DIR"
  CLAUDE_CFG="$CLAUDE_DIR/claude_desktop_config.json"
  /usr/bin/python3 - "$REPO_ROOT/concile_server.py" "$SHARED_DATA_DIR" "$CLAUDE_CFG" <<'PY'
import json, pathlib, sys
srv_path, data_dir, cfg_path = sys.argv[1:4]
p = pathlib.Path(cfg_path)
data = {}
if p.is_file():
    try:
        data = json.loads(p.read_text(encoding="utf-8") or "{}")
    except Exception:
        data = {}
if not isinstance(data, dict):
    data = {}
servers = data.setdefault("mcpServers", {})
if not isinstance(servers, dict):
    servers = {}
    data["mcpServers"] = servers
servers["concile"] = {
    "command": "/usr/bin/python3",
    "args": [srv_path, "--data-dir", data_dir],
}
p.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
PY
  echo "[OK] Claude Desktop MCP-App config -> $CLAUDE_CFG"
fi

# 4. Hermes Desktop & CLI Plugin
if [[ "$DO_HERMES" -eq 1 ]]; then
  HERMES_DEST="$HOME/.hermes/plugins/concile"
  mkdir -p "$HERMES_DEST"
  cp "$REPO_ROOT/plugins/hermes/plugin.yaml" "$HERMES_DEST/plugin.yaml"
  /usr/bin/python3 - "$REPO_ROOT/plugins/hermes/__init__.py" "$HERMES_DEST/__init__.py" "$REPO_ROOT" <<'PY'
import pathlib, sys
src, dst, repo_root = sys.argv[1:4]
text = pathlib.Path(src).read_text(encoding="utf-8")
text = text.replace('__CONCILE_REPO_DIR__', repo_root, 1)
pathlib.Path(dst).write_text(text, encoding="utf-8")
PY
  # Enable plugin in ~/.hermes/config.yaml safely if present
  if [[ -f "$HOME/.hermes/config.yaml" ]]; then
    /usr/bin/python3 - "$HOME/.hermes/config.yaml" <<'PY'
import pathlib, re, sys
p = pathlib.Path(sys.argv[1])
raw = p.read_text(encoding="utf-8")
if "  enabled:\n" in raw and "- concile" not in raw:
    # Insert `- concile` under plugins.enabled
    updated = re.sub(
        r"(plugins:\n(?:[ \t]+.*\n)*?[ \t]+enabled:\n)",
        r"\1    - concile\n",
        raw,
        count=1,
    )
    if updated != raw:
        p.write_text(updated, encoding="utf-8")
PY
  fi
  echo "[OK] Hermes Desktop & CLI plugin -> $HERMES_DEST (/concile & concile_open)"
fi

echo "==> Done! Shared DB: $SHARED_DATA_DIR/concile.db"
