# Security Policy — Concile

## Security Model & Protections

Concile is designed as a **local-first, user-private** multi-provider agent orchestrator. Its core security boundaries are:

1. **User-Private Local Transport:**
   - The canonical worker Unix Domain Socket lives in `~/.concile/run/worker.sock` (`0700` directory, `0600` socket) with symlink rejection.
   - The optional HTTP bridge binds strictly to loopback (`127.0.0.1` / `::1`) and refuses non-loopback bind hosts.
2. **Authenticated Loopback HTTP Sessions:**
   - `GET /` serves only the static public UI shell under strict CSP:
     `default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data: blob:; font-src data:; connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'`.
   - Every HTTP response (HTML, JSON, errors incl. malformed request lines, `304`) carries `X-Frame-Options: DENY`; responses without their own CSP get `default-src 'none'; frame-ancestors 'none'` (clickjacking protection for Approve/Apply).
   - API access (`POST /api/tool`) requires a short-lived one-time UDS capability exchanged via `POST /api/session/exchange` into a port-scoped `HttpOnly; SameSite=Strict` cookie **plus** an explicit `X-Concile-Proof` header and exact loopback `Host` & `Origin` validation.
3. **Fail-Closed Provider Access Control:**
   - New rooms and seats start with the access mode configured as product default (`turbo` / `full-access` for the built-in seats); a stored access mode that is unknown or missing (legacy rooms) always falls back to `read-only`. Providers without a verified read-only or workspace-edit boundary are explicitly blocked for those modes until the user elevates their access mode.
   - Pending interactions (`approval`, `user_input`, `reconcile_confirm`, `rewind_confirm`, `handover_confirm`) are cryptographically bound to room, seat, policy hash, and workspace anchor hash and fail closed on drift or expiration.
4. **Worktree & Workspace Integrity:**
   - Per-seat Git worktrees enforce `0700` ownership, reject symlinks (including symlinked subdirectories inside untracked folders), validate `base_commit` / HEAD / SHA-256 patch digests before `apply_patch`, and fail closed if `.gitignore` filtering errors.
   - Concile's own (unsandboxed) Git calls never execute anything a sandboxed seat could have written into a workspace or worktree (`concile/git_utils.py`):
     - `GIT_*` environment variables are scrubbed (allowlist); `GIT_NO_LAZY_FETCH=1` stops partial-clone lazy fetches from starting a transport.
     - Concile-managed linked worktrees run with `--git-dir`/`--work-tree` pinned to the admin dir recorded by the main repository; if the worktree's `.git` pointer was changed, the call fails closed. Other repositories get `--work-tree` pinned, so `core.worktree` cannot redirect reads or `git apply` writes.
     - `core.fsmonitor`, submodule recursion, external diff/textconv drivers and color are disabled; `status`/`diff` use `--ignore-submodules=dirty` so Git never spawns itself inside an agent-populated nested repository.
     - Content filter drivers (`filter.<name>.clean/smudge/process`) run only if every key of the driver comes from your global or system Git config in a file outside the repository **and** no seat has sandboxed write access to the repository's main work tree (a `workspace-edit` seat working directly in the room workspace or its extra dirs, judged from the persisted room/seat configuration). Read-only seats write nothing; full-access seats are unsandboxed and could already run anything as you, so neither withdraws trust. Any driver touched by repository config (`.git/config`, `config.worktree`, their includes) is always blanked, and so is every driver if Concile cannot determine the seat configuration.
     - **Git LFS:** `git lfs install` (global) keeps working in repositories whose writer seats use per-seat worktrees. Where a sandboxed seat can write `.git`, LFS is blanked too, because git-lfs would read program paths (`lfs.customtransfer.*.path`, `lfs.extension.*`, credential/ssh settings) from that `.git/config`. Blanked LFS means Concile's Git calls see LFS pointer files.
     - Repository **hooks are off** by default. To let Concile's Git calls run a repository's hooks (for example `post-checkout` on worktree creation), add the repository's top-level path (or its `.git` directory) as one line to `<data_dir>/git-hooks-allowlist` (default `~/.concile/git-hooks-allowlist`; must be a regular file owned by you, not group/world-writable). The opt-in lives outside every repository, so a seat that can write `.git/config`, clones, tracked files, includes, global config and environment variables cannot enable it. Hooks under a relative `core.hooksPath` (husky) live in the worktree, where writer seats can edit them.
     - Residual risk: an agent that can write the *main* workspace's `.git` directory (a `workspace-edit` seat working directly in the room workspace under a provider whose sandbox does not protect `.git`) can race filter configuration changes against Concile's calls; the same access already lets it plant hooks and filters for the user's own `git`. Per-seat worktrees keep `.git` out of the seat's reach.
   - Workspace anchors mark skipped/ignored untracked subtrees as `truncated=True` so recovery reconciliation fails closed rather than assuming clean state.
5. **Secret Redaction & Native Slash Isolation:**
   - Outbound telemetry, log output (incl. rendered tracebacks), diffs, persisted notes and text forwarded to *other* seats pass through `concile/redaction.py`.
   - Redaction is table-driven (`SECRET_RULES`, tested by a positive/negative corpus in `tests/test_concile_redaction_corpus.py`): private-key blocks (PEM/OpenSSH/PGP, also truncated and JSON-escaped), `Authorization`/`Proxy-Authorization` headers, bearer tokens, ~20 vendor token shapes (e.g. `ghp_`/`github_pat_`, `glpat-`, `sk-`/`sk_live_`, `hf_`, `npm_`, `ya29.`, `AKIA…`, `GOCSPX-`, `pypi-`), credentials in URL userinfo of any scheme, `Cookie`/`Set-Cookie`, signed-URL signatures, secret CLI flags and quoted/unquoted key assignments (`api_key`, `*_secret*`, `*_access_key`, `*_token`, `AccountKey`, `passwd`, …). Structured payloads are additionally redacted by key (`{"password": …}`); references such as `$GITHUB_TOKEN` stay readable because they contain no secret.
   - Raw peer chat history is never injected into native slash command prompts; normal chat turns pass `--disable-slash-commands` to prevent prompt-injected slash execution.
6. **Provider Child-Process Environment:**
   - Provider CLIs inherit the host environment **minus** the model-provider credential variables of *other* drivers (e.g. a Claude seat does not see `OPENAI_API_KEY`) and minus internal `CONCILE_*` variables except `CONCILE_CHILD_SEAT`.
   - Variables a driver's own **user-level** configuration references (Codex `model_providers.*.env_key`, opencode `{env:VAR}`, Hermes `api_key_env` incl. profiles, Pi `models.json`, Claude `mcpServers`) stay visible to that driver; workspace/project config files are never consulted, so a cloned repository cannot widen the set. Generic tool credentials (`GH_TOKEN`, `HF_TOKEN`, cloud CLIs) are not filtered.
   - Provider process trees run in their own process group and are terminated with SIGTERM → SIGKILL escalation that also completes during shutdown; process groups that only contain zombies are recognised as gone.
7. **Room Lifecycle:**
   - `delete_room` first fences the room against new work from every caller (UI dispatch, scheduler, slash/interaction resumption, Autopilot rounds and rolling waves, auto-live-steer), stops running seats and Autopilot sessions, and waits up to 20 s for the room to become idle; otherwise the deletion is rejected and the room stays intact.
   - Access to an unknown or deleted room id fails with `room.not_found`; rooms are created only explicitly, never as a side effect of opening, polling or dispatching.
8. **Patch Review Before Apply:**
   - The worktree patch preview lists every changed file and highlights CI/automation paths, dotfiles, new executable bits, symlinks (`120000`), other mode changes and binary files. A truncated preview is announced in a visible banner; **Apply** stays disabled until the complete patch is shown, otherwise only an explicit two-step "apply unreviewed" confirmation applies it.
9. **Search index and room export/import:**
   - The full-text index (`events_fts`, migration 007) is contentless: it stores tokens of the redacted event text only, never a copy of the text. Event writers redact before storing; the migration's backfill (and the first-use build without FTS5 at migration time) re-redacts older rows, so a secret is not findable by its raw value. Snippets are built from the stored text and redacted again before they leave the process. Queries are sanitized into literal FTS5 strings (no operators, column filters or syntax errors). Hits of a room under its deletion barrier are never returned, and deleted rooms take their index entries with them.
   - `export_room` writes room settings, sanitized seat configurations (provider, instance id, model, access mode; no env overlays or credentials), events, runs, seat items, goals, goal attempts, interactions and workflows. It never exports provider instances or secrets, provider session bindings (`seat_sessions`, external thread/turn/goal/request ids), leases, effects, the request journal, schedules, attachments, worktree bindings, rewind bases or staged handover workspace payloads. Every free text passes `redact_text` and every JSON value `redact_nested`, so rows written before a redaction rule existed are redacted in the export too. The document contains the room's workspace path and conversation history: treat it like the room itself.
   - `import_room` treats the document as untrusted input: strict validation before any write (exact key sets, types, enumerations, id syntax, unique ids, references, 8 MiB and per-collection limits, no NaN/Infinity), re-redaction of every text and JSON value, fresh ids, and one transaction (nothing is written on any refusal or error). It never overwrites a room. The imported room is quarantined so a crafted document cannot grant access: every seat and the room default are `read-only`, Autopilot is `off`, extra (writable) directories, the primary writer and worktrees are dropped, a workspace path that does not exist locally is cleared, and live states are settled (`running` → `interrupted`, open goals → `paused`, pending interactions → `cancelled`), so nothing runs until the user raises access and starts work.
10. **Logging:**
   - All processes log to stderr (never stdout, which carries MCP JSON-RPC). The owner process (worker/standalone/HTTP) additionally writes `<data_dir>/logs/concile.log` (`0700` directory, `0600` files, symlinks refused, 5 × 5 MiB rotation). Every rendered record — message, arguments and tracebacks — is redacted. Failures on critical background paths (Codex reader, scheduler tick, lease heartbeat) are counted in `--status` (`critical_error_counts`).

---

## Reporting a Vulnerability

If you discover a security vulnerability in Concile:

1. **Do not open a public issue** with exploit details or sensitive local logs.
2. Report it privately to the repository maintainers with:
   - Affected file(s) and Concile version (`concile --status` / `concile/__init__.py`)
   - Minimal reproduction steps or failing test case
   - Assessed impact (privilege escalation, origin/CSRF bypass, path traversal, secret leak, etc.)
3. Never include real API keys, session cookies, or `~/.concile/concile.db` files in bug reports.
