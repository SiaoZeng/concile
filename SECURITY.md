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
