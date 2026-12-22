# Installation & Operations Guide — Concile

> 🌐 Languages: [English README](../README.md) · [Deutsch](../README.de.md) · [繁體中文（台灣）](../README.zh-TW.md)

Concile runs on pure **Python 3.9+ standard library** (zero external Python runtime dependencies) and ships with a pre-built, single-file, CSP-safe UI bundle (`ui/dist/concile.html`, `471.2 KiB`).  
**Node.js is only required if you modify TypeScript/CSS sources under `ui/src/`** and want to rebuild the UI bundle.

---

## 1. Prerequisites

| Requirement | Minimum | Notes |
|---|---|---|
| **OS** | macOS (primary) / Linux | Uses Unix Domain Sockets (`AF_UNIX`) with `0700`/`0600` permissions |
| **Python** | `3.9+` (e.g. macOS `/usr/bin/python3`) | Zero external pip packages required at runtime |
| **Git** | `2.30+` | Required for workspace anchors, `/rewind files`, and per-seat worktrees |
| **Node.js** *(optional)* | `18+` | Only needed to rebuild `ui/dist/concile.html` from `ui/src/` |
| **AI Provider CLIs** *(at least one)* | `agy`, `codex`, `claude`, `hermes`, `opencode`, `pi` | Concile auto-discovers installed CLIs at runtime |

---

## 2. Quick Install (Recommended — Update-Safe)

Clone the repository and run the installer. It automatically prepares `~/.concile` (empty SQLite WAL database created on first start — **zero pre-seeded SQL data**), writes host configs pointing to your local checkout, and can be re-run safely after updates.

```bash
git clone https://github.com/SiaoZeng/concile.git concile
cd concile
chmod +x scripts/install.sh

# Install for all supported hosts (Antigravity, Codex, Claude Desktop, Hermes)
./scripts/install.sh --all --no-build
```

> **Tip:** Omit `--no-build` if you edited `ui/src/` and have run `npm --prefix ui install`. When `--no-build` is passed, the pre-built `ui/dist/concile.html` is used directly without needing Node.js.

### Install for Specific Hosts Only

```bash
./scripts/install.sh --antigravity --no-build   # Google Antigravity Desktop
./scripts/install.sh --codex --no-build         # ChatGPT / Codex Desktop (+ ~/.codex/config.toml)
./scripts/install.sh --claude --no-build        # Claude Desktop (SEP-1865 MCP App)
./scripts/install.sh --hermes --no-build        # Hermes Desktop & CLI (/concile & concile_open)
```

### Updating the desktop plugins

See [Desktop navigation](desktop-entrypoints.md) for sidebar and thread support, the local Claude side panel, and how project selection works when a host supplies no arguments.

Update the checkout and rerun the installer for the hosts you already use. Keep your original install flags, including `--copy-runtime` if applicable. Plugin manifests and logos are copied separately even when the runtime is linked. Reopen the app after installation. If the host still shows the previous icon, restart that host when there are no unsaved drafts. Check the version at the bottom of the Concile sidebar.

An idle worker updates on the next connection. A busy worker finishes its active runs and goals first. A worker restart ends existing HTTP sessions. Reopen Concile from the host to reconnect. See [CLI compatibility checks](PROVIDERS_AND_SLASH.md#cli-compatibility-checks) before upgrading provider CLIs.

Open **Providers → Room settings → Room design** and choose **Matte** (default) or **Metal**. Each room remembers its choice across clients sharing the database. Use **System**, **Light** or **Dark** in the header to control this client. The [room settings screenshot](images/room-metal.png) shows the two controls.

### Custom Data Directory

By default, all hosts share a single user-private directory at `~/.concile` (mode `0700`) containing `concile.db` and `run/worker.sock` (mode `0600`). Override via:

```bash
CONCILE_DATA_DIR="$HOME/.concile-custom" ./scripts/install.sh --all --no-build
```

---

## 3. What `install.sh` Configures

| Host | Destination Path | Mechanism |
|---|---|---|
| **Google Antigravity** | `~/.gemini/config/plugins/concile/` (`plugin.json`, `mcp_config.json`) | Native SEP-1865 MCP App sidecar / full-page tab |
| **ChatGPT / Codex Desktop** | `~/.codex/plugins/concile/` + `~/.codex/config.toml` (`[mcp_servers.concile]`) | MCP App server (`startup_timeout_sec = 15`, `tool_timeout_sec = 3600`) + `concile` skill |
| **Claude Desktop** | `~/Library/Application Support/Claude/claude_desktop_config.json` | Native SEP-1865 MCP App (`mcpServers.concile`) |
| **Hermes Desktop & CLI** | `~/.hermes/plugins/concile/` (`plugin.yaml`, `__init__.py`) + `~/.hermes/config.yaml` | `/concile` command & `concile_open` tool opening authenticated loopback browser session |

### Manual MCP Host Configuration (Alternative)

If you prefer registering Concile manually in any SEP-1865-compatible MCP host, add:

```json
{
  "mcpServers": {
    "concile": {
      "command": "/usr/bin/python3",
      "args": [
        "/absolute/path/to/concile/concile_server.py",
        "--data-dir",
        "/absolute/path/to/.concile"
      ]
    }
  }
}
```

Templates are also provided under `plugins/antigravity/mcp_config.json`, `plugins/codex/.mcp.json`, and `plugins/claude-desktop/claude_mcp_snippet.json`.

---

## 4. Worker, Loopback HTTP Bridge & Standalone Web Mode

Normally, the first MCP host invocation automatically starts and connects to the user-private Concile worker via `~/.concile/run/worker.sock`. You can also operate the worker and local HTTP UI directly:

```bash
# Start canonical worker + loopback HTTP bridge (127.0.0.1 only)
/usr/bin/python3 concile_server.py --worker --http --host 127.0.0.1 --port 8787 --data-dir ~/.concile

# Inspect worker health, active runs, and active goals
/usr/bin/python3 concile_server.py --status --data-dir ~/.concile

# Gracefully drain before an upgrade or rollback (rejects new mutations, waits for active work)
/usr/bin/python3 concile_server.py --drain --data-dir ~/.concile

# Verified database backup (safe while the worker runs) and offline maintenance (see §8)
/usr/bin/python3 concile_server.py --backup --data-dir ~/.concile
/usr/bin/python3 concile_server.py --maintenance [--vacuum] [--reredact-events] --data-dir ~/.concile
```

### How Loopback HTTP Authentication Works
- `GET /` serves the public HTML shell with strict CSP (`default-src 'none'`).
- Hermes or local launchers mint a short-lived, single-use UDS capability and open `http://127.0.0.1:8787/#cap=<token>`.
- The UI immediately strips `#cap=...` from the URL bar and exchanges it via `POST /api/session/exchange` for a port-scoped `HttpOnly; SameSite=Strict` cookie plus a tab-scoped `sessionStorage` proof (`X-Concile-Proof`).
- Every `POST /api/tool` request enforces cookie + `X-Concile-Proof` + exact loopback `Host` & `Origin`. Sessions expire automatically on worker restart.

---

## 5. Runtime Tuning: Lean MCP Diet & Parallel Mode

- **Single-Layer Anti-Recursion:** Every child seat spawned by Concile automatically receives `CONCILE_CHILD_SEAT=1`. If an underlying harness tries to start `concile_server.py` recursively, Concile responds with a passive zero-tool stub without opening SQLite or spawning another worker.
- **Lean vs. Full MCPs (`mcp_profile`):** Rooms default to `lean` (suppressing external harness MCP servers in child seats for faster startup and leaner prompts). For Antigravity, the lean profile isolates `agy acp` seats completely (no MCP server starts); on the `stream-json` fallback agy ≤ 1.5.25 ignores the lean profile and starts your configured MCP servers, whose tools stay blocked by the session deny rule `mcp(*)` (details: [PROVIDERS_AND_SLASH.md](PROVIDERS_AND_SLASH.md#1-supported-ai-providers--verified-access-mode-matrix)). Keep Antigravity on `agy acp` (the default) for lean isolation. Switch any room to `Full MCPs` directly in the Provider Panel, or keep specific Codex MCP servers enabled even in `lean` mode via `CONCILE_CODEX_MCP_ALLOWLIST`:

```bash
CONCILE_CODEX_MCP_ALLOWLIST="github,postgres" \
  /usr/bin/python3 concile_server.py --worker --data-dir "$HOME/.concile"
```

- **Parallel vs. Serial Multi-Seat Execution (`serial_writers`):** New rooms use Auto: Until Done. This mode can run agents concurrently. In Group chat the Provider Panel setting applies to all selected speakers, including readers. Choose **Parallel** for independent tasks and **Serial** for dependent replies or edits to the same files. The queue between messages remains active in both cases.

---

## First conversation after an update

New rooms start in **Auto: Until Done** with ∞. An agent may continue without an `@` mention. Each follow-up can cost credits and uses the agent’s effective access. Check access and **Next run** before sending. Choose a finite limit to bound rounds, **Manual** for one round or **Group chat** for sequential replies with direct peer requests.

Existing rooms keep their saved mode and limit. If another window changes either setting, review the new preview and send the retained draft again. When upgrading from 1.4, reopen the tab to load the new controls. Old Work records remain available under **Work archive** in provider settings for the relevant room. Send a new message to continue after an old pause. See [examples and recovery](GROUP-CHAT.md).

---

## 6. Rebuilding the UI & Running Tests

```bash
# 1. Verify Python 3.9+ bytecode compilation
/usr/bin/python3 -m compileall -q concile concile_server.py

# 2. Rebuild the single-file UI bundle (only if editing ui/src/)
npm --prefix ui install
npm --prefix ui run build

# 3. Run the full test suite (CI verifies Python 3.9 via uv, 3.12 & 3.13)
uv run --python 3.9 --no-project --with pytest pytest -W error::pytest.PytestUnhandledThreadExceptionWarning tests/ -q
```

---

## 7. Safe Upgrade & Rollback Procedure

1. Drain the running worker with its matching CLI:
   ```bash
   /usr/bin/python3 concile_server.py --drain --data-dir ~/.concile
   /usr/bin/python3 concile_server.py --status --data-dir ~/.concile
   ```
2. Confirm `active_run_count == 0` and `active_goal_count == 0`.
3. Back up the database: `/usr/bin/python3 concile_server.py --backup --data-dir ~/.concile` (verified online copy in `~/.concile/backups/`, see [§8](#8-database-upgrades--backups)).
4. Pull the new Concile version and re-run `./scripts/install.sh --all --no-build`.
5. Restart the worker (or let your MCP host spawn it automatically on next open).
6. **Rollback:** Follow the same drain procedure, restore the previous code commit + SQLite backup together (see [§8](#8-database-upgrades--backups) for the automatic pre-migration backups).

---

## 8. Database Upgrades & Backups

The database schema is versioned (`PRAGMA user_version`). When an updated worker starts and finds an older schema, it upgrades the database automatically while holding the data directory's owner lock (`run/worker.lock`); other processes wait and then use the upgraded database.

- **Automatic backup first.** Before the first pending migration, the worker copies the database to `<data_dir>/backups/concile-<UTC timestamp>-v<old version>.db` (directory `0700`, file `0600`, a single self-contained file). Each migration then runs in its own transaction; a failed migration is rolled back and the worker does not start.
- **Backups are never deleted automatically.** Remove old files from `<data_dir>/backups/` yourself once you no longer need them.
- **Restore a backup** (always together with the Concile version that wrote it; `v<version>` in the file name is the schema version the backup holds, `v0` = written by 1.2.0 or older):
  ```bash
  /usr/bin/python3 concile_server.py --shutdown --data-dir ~/.concile   # drains; stops if idle, else exit 2 and stays draining
  /usr/bin/python3 concile_server.py --status --data-dir ~/.concile     # repeat until it fails: worker stopped
  cp ~/.concile/backups/concile-<timestamp>-v<version>.db ~/.concile/concile.db
  rm -f ~/.concile/concile.db-wal ~/.concile/concile.db-shm
  ```
  Remove the `-wal`/`-shm` files: they belong to the replaced database and must not be applied to the restored one. Then install the matching Concile version (§7) and let your MCP host start the worker again.
- **Downgrade guard.** A Concile version refuses to open a database that a newer version has already upgraded, and changes nothing (no write, no backup). The worker exits with status 2 and the message (in the configured language): `The database <path> has schema version <n>, but this Concile version supports at most version <m>: the database is newer than this Concile version. Nothing was changed. Upgrade Concile, or restore a backup from <data_dir>/backups.` Either run the newer Concile version again, or restore the backup taken before the upgrade (see above). `--maintenance` refuses such a database the same way (exit code `2`, same message, before any backup or write); `--backup` still works on it, because it only copies the database.

  The guard exists from 1.3.0 on. Concile 1.2.x and older have no such check: they open a database migrated by 1.3.0 (schema version 7) without refusing it (a live test with 1.2.0 found nothing broken, but nothing guarantees it). To go back to 1.2.x or older, restore the backup that the first 1.3.0 start wrote before its migrations, `<data_dir>/backups/concile-<timestamp>-v0.db` (schema version 0, i.e. the database as the old version left it), as described above, instead of pointing the old version at the migrated database.
- **Columns from another Concile code line** are kept: the upgrade only adds missing columns to such a table, logs a warning and never drops data.

### Manual backup

```bash
/usr/bin/python3 concile_server.py --backup --data-dir ~/.concile
```

Writes `<data_dir>/backups/concile-<UTC timestamp>-v<schema version>.db` with SQLite's online backup API and prints `{"ok": true, "backup_path": ..., "size_bytes": ...}`. It is safe while the worker runs: the copy is one consistent snapshot and writers are not blocked. The backup is a single self-contained file (rollback journal, no `-wal`/`-shm`, directory `0700`, file `0600`); it is reopened read-only and must have the same schema and the same row count in every table as the snapshot, otherwise it is removed and the command fails. Restore it as described above. Exit codes: `0` written and verified, `1` failed, `2` refused (no database in the data directory).

### Maintenance (integrity check, optimize, VACUUM)

```bash
/usr/bin/python3 concile_server.py --shutdown --data-dir ~/.concile       # maintenance needs the data directory to itself
/usr/bin/python3 concile_server.py --backup --data-dir ~/.concile         # recommended before --vacuum
/usr/bin/python3 concile_server.py --maintenance --data-dir ~/.concile    # check + optimize
/usr/bin/python3 concile_server.py --maintenance --vacuum --data-dir ~/.concile   # also VACUUM (rewrites the file)
/usr/bin/python3 concile_server.py --maintenance --reredact-events --data-dir ~/.concile   # also redact old events
```

- **Owner lock.** `--maintenance` takes the data directory's owner lock (`run/worker.lock`). If a worker, standalone or HTTP server owns the directory, it refuses with exit code `2` and changes nothing: stop the worker with `--shutdown` (repeat `--status` until it fails; exit code `2` means it was busy: it names the active runs and goals, stays draining and refuses new runs until you repeat `--shutdown` once idle or run `--undrain`), run the maintenance, then let your MCP host start the worker again. While maintenance runs, an MCP host cannot start the worker ("Concile worker unavailable"); retry afterwards.
- **What it does.** `PRAGMA integrity_check` and `PRAGMA foreign_key_check`. Only on a database that passes the integrity check: `PRAGMA incremental_vacuum` (once `auto_vacuum` is `INCREMENTAL`), `VACUUM` with `--vacuum`, `PRAGMA optimize` and a WAL checkpoint. A damaged database is only reported, never written.
- **auto_vacuum.** Databases created since 1.3.0 start with `auto_vacuum=INCREMENTAL`; databases created by older versions start with `auto_vacuum=NONE`. Switching to `INCREMENTAL` requires a full `VACUUM`, so it happens only with `--vacuum` (once); without it the report says `"auto_vacuum_switch": "pending"`. Afterwards every `--maintenance` run returns free pages to the file system without a full `VACUUM` (`"not_needed"`).
- **Nothing is deleted.** Retention is unlimited: maintenance never removes events, runs, goals, interactions, workflows or backups. Foreign key violations (dangling references from old versions) are listed, not repaired.
- **Re-redacting old events (`--reredact-events`, opt-in, never automatic).** Messages stored before a redaction rule existed may still hold text that today's rules would mask; new messages, forks and the search index are already redacted. With `--reredact-events` maintenance first writes a verified backup (under the owner lock, so it is exactly the state before the change; if the backup fails, nothing is changed and the exit code is `1`), then, on a database that passes the integrity check, rewrites in one transaction every event whose stored text or metadata differs from what Concile would store today. The search index is updated by its trigger and merged, and the old text is overwritten in the database file (`secure_delete`). The report's `reredact_events` holds counts only: `rows_scanned`, `content_changed`, `metadata_changed`, `search_index` (`reindexed` or `absent` without FTS5), `duration_ms`, `backup_path`, `done`. A second run changes nothing. **The backup still holds the unredacted rows**: delete it (`<data_dir>/backups/…`) once you no longer need it. On a database that is not yet `auto_vacuum=INCREMENTAL` (created before 1.3.0, see *auto_vacuum*) the rewrite leaves the pages of the replaced text as free pages (they are overwritten, the file does not shrink; measured: 68 → 1078 free pages on a 10 MB database), so run `--maintenance --vacuum` afterwards, or add `--vacuum` to the same run; it also switches the database to `INCREMENTAL`.
- **Report (JSON on stdout).** `ok`, `integrity_ok`, `integrity_check` (up to 100 messages), `foreign_key_violation_count` / `foreign_key_violations`, `schema_version` / `latest_schema_version`, `journal_mode`, `auto_vacuum`, `auto_vacuum_switch` (`pending`, `done`, `not_needed`, `skipped`, `failed`), `vacuumed`, `optimized`, `incremental_vacuum_pages`, `wal_checkpoint`, `before` / `after` (`db_size_bytes`, `wal_size_bytes`, `page_size`, `page_count`, `free_pages`), `backups` (`dir`, `count`, `total_bytes`) and `messages`.
- **Exit codes.** `0` healthy, `1` integrity check failed (restore the newest verified backup, see above) or the command failed, `2` refused (no database, another process owns the data directory, or the database is newer than this Concile version; see *Downgrade guard*).

---

## 9. Troubleshooting

| Symptom | Cause & Fix |
|---|---|
| `Concile UI bundle missing` | Ensure `ui/dist/concile.html` exists, or run `npm --prefix ui install && npm --prefix ui run build`. |
| Seat blocked when switched to `read-only` or `workspace-edit` | By design (fail-closed): brand-new rooms default to `Turbo / Full-Access`, while explicit `read-only` runs verified on **Antigravity**, **Claude Code**, and **Pi** (`workspace-edit` requires a verified approval bridge such as **Claude Code**). Use the 1-click **Switch to Turbo / Full Access** button inside the seat warning to unblock. |
| Workspace lease awaiting / requiring recovery | A durable `/goal` turn ended with an unknown outcome (`needs_reconcile`) and holds the shared workspace lease fail-closed. Resolve the **Recovery** banner (surfaced automatically in any room sharing that workspace) via **Resume** or **Discard** to unlock. |
| Worker protocol mismatch after update | Drain and stop the older worker (`--drain`), then let the updated `concile_server.py` spawn the new worker cleanly. |
| Changing UI language | Use the header switcher (`🌐 EN` / `🌐 繁中` / `🌐 DE`), URL query `?lang=en|de|zh-TW`, Hermes `/concile lang <locale>`, or `CONCILE_LANG=zh-TW`. |
