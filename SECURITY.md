# Security Policy — Concile v1.0.0

## Security Model & Protections

Concile is designed as a **local-first, user-private** multi-provider agent orchestrator. Its core security boundaries are:

1. **User-Private Local Transport:**
   - The canonical worker Unix Domain Socket lives in `~/.concile/run/worker.sock` (`0700` directory, `0600` socket) with symlink rejection.
   - The optional HTTP bridge binds strictly to loopback (`127.0.0.1` / `::1`) and refuses non-loopback bind hosts.
2. **Authenticated Loopback HTTP Sessions:**
   - `GET /` serves only the static public UI shell under strict CSP:
     `default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data: blob:; font-src data:; connect-src 'self'; base-uri 'none'; form-action 'none'`.
   - API access (`POST /api/tool`) requires a short-lived one-time UDS capability exchanged via `POST /api/session/exchange` into a port-scoped `HttpOnly; SameSite=Strict` cookie **plus** an explicit `X-Concile-Proof` header and exact loopback `Host` & `Origin` validation.
3. **Fail-Closed Provider Access Control:**
   - Fresh rooms default to `read-only`. Providers without a verified read-only or workspace-edit boundary are explicitly blocked until the user elevates their access mode.
   - Pending interactions (`approval`, `user_input`, `reconcile_confirm`, `rewind_confirm`, `handover_confirm`) are cryptographically bound to room, seat, policy hash, and workspace anchor hash and fail closed on drift or expiration.
4. **Worktree & Workspace Integrity:**
   - Per-seat Git worktrees enforce `0700` ownership, reject symlinks (including symlinked subdirectories inside untracked folders), validate `base_commit` / HEAD / SHA-256 patch digests before `apply_patch`, and fail closed if `.gitignore` filtering errors.
   - Concile's own Git calls scrub `GIT_*` environment variables (allowlist), disable `core.fsmonitor`, external diff/textconv drivers and color, and run **without repository hooks** by default. To let Concile's Git calls run a repository's hooks (for example `post-checkout` on worktree creation), opt in per repository with `git config --local concile.allowHooks true`; the key is read only from that repository's own `.git/config` file, so clones, tracked files, includes, global config and environment variables cannot enable it.
   - Workspace anchors mark skipped/ignored untracked subtrees as `truncated=True` so recovery reconciliation fails closed rather than assuming clean state.
5. **Secret Redaction & Native Slash Isolation:**
   - Outbound telemetry, error logs, diffs, and persisted notes pass through `concile/redaction.py`.
   - Raw peer chat history is never injected into native slash command prompts; normal chat turns pass `--disable-slash-commands` to prevent prompt-injected slash execution.

---

## Reporting a Vulnerability

If you discover a security vulnerability in Concile:

1. **Do not open a public issue** with exploit details or sensitive local logs.
2. Report it privately to the repository maintainers with:
   - Affected file(s) and Concile version (`concile --status` / `concile/__init__.py`)
   - Minimal reproduction steps or failing test case
   - Assessed impact (privilege escalation, origin/CSRF bypass, path traversal, secret leak, etc.)
3. Never include real API keys, session cookies, or `~/.concile/concile.db` files in bug reports.
