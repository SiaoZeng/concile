# Providers, Access Modes & Slash Commands — Concile

> 🌐 Languages: [English README](../README.md) · [Deutsch](../README.de.md) · [繁體中文（台灣）](../README.zh-TW.md)

---

## CLI compatibility checks

[Concile’s compatibility manifest](../concile/providers/compat.json) covers Antigravity, Codex, Claude Code, Hermes, OpenCode and Pi. The [version checker](../concile/providers/compat.py) reads the first non-empty version line. A matching `broken` or `unsupported` range blocks that instance. An unrecognized version is `unknown`. Passing the version gate alone gives no evidence that a provider turn works.

For a team using all six CLIs, a practical maintenance schedule is to review stable releases twice a week, for example on Monday and Thursday. Compare installed versions with upstream release notes. Check changed options, model identifiers, permissions, MCP and ACP handshakes, streaming, session recovery and cancellation. Record which versions and platforms were actually tested. Review pre-releases separately.

Run the offline contract tests from the repository root.

```bash
uv run --python 3.9 --no-project --with pytest pytest tests/test_concile_providers_contract.py -q
```

Run affected adapter tests as well. Keep live provider calls opt-in. Investigate regressions in access enforcement, delivery or session recovery immediately. Batch routine changes for a monthly release when needed. This is a suggested review cadence. Installing Concile does not schedule reviews or upgrade any CLI.

## 1. Supported AI Providers & Verified Access-Mode Matrix

Concile enforces **fail-closed access policies**: restricted modes (`read-only`, `workspace-edit`) are ONLY permitted when the underlying provider CLI/transport enforces an actual tool/path boundary.

| Provider | Transport | `read-only` | `workspace-edit` | `full-access` / `turbo` | Highlights |
|---|---|---|---|---|---|
| **Antigravity** (`antigravity`) | `agy acp` (ACP v1, default); `stream-json` fallback (`transport` config or `CONCILE_AGY_TRANSPORT=stream-json`) | Protected Stream-JSON only, with `--sandbox` and session `--settings` deny rules. Restricted ACP prompts are blocked. | Blocked *(no stdio approval bridge)* | `turbo` (default for fresh rooms) | Gemini 4, Gemini Helium and Claude models, `--effort`, native `/goal` start, live `/steer` and native `/compact` + Auto-Compact on `acp` only, warm streaming follow-ups on `stream-json`, live `transcript.jsonl` thinking & step-indexed tool telemetry, Lean/Full MCP settings |
| **ChatGPT / Codex** (`codex`) | `codex app-server` (persistent stdio) | Blocked *(external MCP tools)* | Blocked *(external MCP tools)* | `full-access` (default for fresh rooms) | GPT-5.x / 6.x, reasoning effort, native `/goal` lifecycle (clean `usage_limited` lease release), `/compact`, `/review`, `/fork`, `/grill-me`, live `/steer`, attachments, Lean/Full MCP routing |
| **Claude Code** (`claude`) | `claude` CLI (`stream-json` + host permission bridge) | **Verified** (`--restricted --strict-mcp-config`) | **Verified** (bidirectional approval bridge) | `full-access` | [CLI model discovery, automatic aliases and fixed versions](#claude-code-models), `--effort`, native `/goal`, `--max-budget-usd`, `--add-dir`, `--fork-session` |
| **Pi Coding Agent** (`pi`) | `pi --mode rpc` | **Verified** (`--tools read,grep,find,ls --no-mcp --no-extensions`) | Blocked *(no path jail)* | `full-access` | Dynamic RPC model discovery, persistent RPC stream, native live `/steer`, warm LRU+TTL pool |
| **OpenCode** (`opencode`) | `opencode acp` (ACP v1) | Blocked *(unbounded tools)* | Blocked *(unbounded tools)* | `full-access` | Automatic `opencode models` + ACP model discovery, dynamic `available_commands_update`, `session/request_permission` approval bridge, live `/steer` |
| **Antigravity ACP** (`acp`) | `agy acp` (ACP v1) | Blocked | Blocked | `full-access` | Capability-gated ACP v1 session, runtime `availableModels`/`configOptions` discovery, permission prompts |
| **Hermes ACP** (`hermes_acp`) | `hermes acp` (ACP v1) | Blocked | Blocked | `full-access` | Capability-gated ACP v1 session, runtime `availableModels`/`configOptions` discovery, permission prompts |
| **Hermes Agent** (`hermes`) | `hermes` CLI (optional) | Blocked *(honestly `unavailable`)* | Blocked *(honestly `unavailable`)* | `full-access` | Compact `<optgroup>` discovery over `profiles/*`, custom `providers:` in `config.yaml`, and `provider_models_cache.json` (`mtime`-reactive), `--provider`, `--model`, `--reasoning` |

> **Antigravity lean MCP isolation:** with the `Lean MCPs` profile, `agy acp` seats run on a private profile (`--gemini-dir`) and start none of your MCP servers (0 measured, agy 1.5.25). The `stream-json` fallback cannot be isolated this way: agy ≤ 1.5.25 ignores `GEMINI_HOME` in print/stream-json mode and has no `--gemini-dir` there, so every stream-json process starts the MCP servers configured for your agy (6 measured on the test machine). Their tools still cannot run: the session deny rule `mcp(*)` (lean profile and `read-only`) blocks every MCP tool call, and a recursive Concile server answers only as a passive stub (`CONCILE_CHILD_SEAT=1`). What remains is the start-up cost of those servers per process. Use `agy acp` (the default) when you want lean isolation. Opt-in live checks: `test_live_agy_acp_lean_profile_spawns_zero_child_mcp_servers` and `test_live_agy_stream_json_lean_profile_keeps_mcp_calls_denied` (`--run-live`).

### Claude Code models

Choose **Automatic** to keep the alias, for example `opus`. Claude Code resolves it each time it starts.
Choose **Fixed version** to send the same full model ID on later turns, including after a CLI update.
The picker shows the installed CLI version. Refresh the catalog after changing accounts or updating Claude Code.

Concile asks the installed CLI for [SDK model information](https://platform.claude.com/docs/en/agent-sdk/typescript#modelinfo)
with a stream-JSON initialization request. It runs in an empty directory with user settings, no tools,
MCP servers, user hooks or session persistence, and sends no prompt. A fixed ID comes from the CLI's
`value` or `resolvedModel`. The display text is never converted into an ID. The configured model
(`ANTHROPIC_MODEL` or the Claude settings file) remains selectable even if the CLI cannot confirm it.

**Listed** means the local CLI advertises that choice. Account, gateway and permission settings can
still affect a turn. **Unverified** marks saved or configured choices missing from the catalog and
the fallback aliases used when discovery fails. Concile keeps those selections intact. It blocks
known incompatible versions, including Opus 5.6 and Sonnet 5.6 with Claude Code earlier than
[2.1.354](https://code.claude.com/docs/en/model-config#model-aliases). The effort controls follow the
levels reported by the CLI. A stale unsupported effort is omitted from the command.

The reply badge uses the model ID from the top-level assistant message or its streaming start.
Hover over it to compare the requested and reported IDs. Initialization alone cannot confirm which
model answered. In particular, a restricted seat or a provider fallback can use a different model.
Historical replies keep their own evidence when you change the seat or update the CLI.

The optional installed-CLI check only initializes the protocol. Run it with
`uv run --python 3.9 --no-project --with pytest pytest tests/test_claude_models.py --run-live -q`.

> **Provider = CLI Harness, `@handle` = Selected Model:** Changing a seat's Provider or Model automatically updates its `@handle` (e.g. `@neon`, `@carbon`, `@gpt-6.2-astra`, `@qwen3.8-flash-next`, collision-safe `-2`/`-3`) while keeping the CLI badge visible across cards, mention chips, and transcript headers. Click any idle `@handle` to rename it manually (clear to re-enable model auto-sync); active runs, goals, workflows, approvals, and worktrees lock the seat cleanly (`🔒`). Model cards auto-sync in the UI whenever CLI background refreshes finish or local Hermes/Claude configs change (`catalog_revision`).

> **Access on provider changes.** Fresh rooms default to `Turbo / Full-Access`. Switching providers preserves the requested access level, including blocked modes. The seat card shows the block and offers an explicit mode change when possible. Save a provider, instance or handle change before increasing access with `update_seats`. If several handles disappear at once, a new handle can only inherit the narrowest of their access levels in that edit. A pure addition from the UI uses the room default.
>
> **Routing and completion.** In the composer, `/discuss` targets all enabled seats even with a leading mention. For `/goal` and `/btw`, only leading mentions select seats. Manual live guidance with a run ID is bound to that run. An ambiguous Codex native review or a successful Claude Code process without exactly one result record leaves the outcome unconfirmed. Check the partial output before resending.

### 1.1 OpenAI-compatible HTTP endpoints (`openai_http`)

Local or remote servers that speak the OpenAI chat-completions API (llama.cpp `llama-server`, MLX servers, Ollama, vLLM, LM Studio, hosted gateways) run as seats through the `openai_http` driver. There is no default instance: create one per endpoint in the provider panel or with the app dispatch action `instance_action` (`save`, see §1.2), then give a seat `provider: "openai_http"` and `instance: "<id>"`.

```json
{"action": "instance_action", "subaction": "save", "instance_id": "local-llm", "driver": "openai_http",
 "label": "Local LLM", "config": {"base_url": "http://127.0.0.1:8013/v1", "default_model": "",
 "api_key_ref": "env:LOCAL_LLM_KEY", "headers": {}, "allow_insecure_http": false, "connect_timeout_s": 10}}
```

| Config key | Meaning |
|---|---|
| `base_url` (required) | API root; requests go to `<base_url>/models` and `<base_url>/chat/completions`. `https`, or plain `http` for loopback hosts only (`localhost`, `127.0.0.0/8`, `::1`). No credentials, query or fragment. |
| `api_key_ref` | Optional secret **reference** (`env:NAME` or `keychain:SERVICE:ACCOUNT`), resolved when the instance is bound and sent only as `Authorization: Bearer …`. Literal keys are refused; an unresolvable reference makes the instance unavailable. |
| `default_model` | Model when the seat names none; otherwise the first model of `GET /models`. |
| `headers` | Extra non-secret headers; credential-like names (`Authorization`, `*-Key`, `*Token*`, `Cookie`, …) and headers Concile sets are refused. |
| `allow_insecure_http` | Explicit opt-in for plain `http` to a non-loopback host (e.g. a LAN GPU box without TLS): the prompt and the bearer key then cross the network unencrypted. |
| `connect_timeout_s` | Connect timeout (1–120 s, default 10), also the read bound of the model listing. |

- **Read-only by construction:** the endpoint gets no tools, so it never reads or writes the workspace. Every configured mode runs with the effective mode `read-only` (never blocked, never escalated).
- **Context:** no server-side session; each turn sends the room projection (full transcript within the projection budget) as one `user` message.
- **Streaming:** `stream: true` with `stream_options.include_usage`; `delta.content` streams the answer, `delta.reasoning_content` / `delta.reasoning` the thinking; usage comes from the final chunk (or the JSON body of a server that does not stream).
- **Stop** closes the HTTP connection (no native steer, fork, compaction or durable goal). Total/idle/progress deadlines apply as for the CLI providers.
- **Failures:** HTTP 429 → `usage_limit` (by status, whatever the message says) with `Retry-After` as `reset_at`; 401/403 → code `auth`; 5xx, 408/409/425 and network errors are retryable (a `Retry-After` on them is kept as `reset_at` too). The turn engine retries them up to 3 attempts (see 1.4).
- The connection ignores environment proxies and never follows redirects, so the key and the prompt only reach the configured host.

### 1.2 Provider instances

An **instance** is a configured driver: an id (`[a-z0-9][a-z0-9_-]{0,47}`), a driver, a label, a config validated by the driver, an optional env overlay and an `enabled` flag (table `provider_instances`). A seat runs on its `instance`; without one it runs on its provider's default instance. The seat's `provider` must name the instance's driver, directly or through a default instance id of that driver (`opencode` → `acp`); otherwise the seat is blocked (`driver_mismatch`).

- **Default instances** (`antigravity`, `codex`, `claude`, `hermes`, `opencode`, `pi`, `acp`, `hermes_acp`) are created at startup when missing and never overwritten. They keep their built-in config and take no env overlay; only `label` and `enabled` change, and they can be disabled but not deleted.
- **Further instances:** the drivers `pi`, `acp` (flavors `opencode`, `agy`, `hermes`, `generic` with `command`/`args`) and `openai_http` (§1.1) accept several instances; `pi` and `acp` also take an env overlay.
- **Catalog:** `concile_app_catalog` carries every stored instance in any state as `providerInstances` (`instance_id`, `driver`, `label`, `enabled`, `default`, `config`, `env`, `available`, plus `reason_code`/`reason` when unavailable and the `models` of non-default instances, or `models_reason_code`) and every driver's editor description as `providerDrivers` (`driver`, `label`, `multi_instance`, `env_overlay`, `fields`). A field has `name`, `kind` (`text`, `url`, `ref`, `select`, `lines`, `headers`, `bool`, `int`), `required`, `enum` (select), `label_key`/`help_key` (UI i18n) and `default`. The schema is declared next to the driver's validator, which enforces it. The provider panel renders the instance editor from it; instance changes reach open UIs through `catalog_revision`.
- **Changes:** `concile_app_dispatch` action `instance_action` with `subaction` `save`, `delete` or `enable`, validated before anything is written (rejections are journaled as `failed`). An instance with a running seat refuses changes; an instance a seat references cannot be deleted.

```json
{"action": "instance_action", "subaction": "save", "instance_id": "pi-work", "driver": "pi", "label": "Pi (work)",
 "config": {}, "env": [{"name": "PI_API_KEY", "ref": "keychain:pi:work"}, {"name": "PI_THEME", "value": "dark"}]}
```

**Custom ACP agents.** Any agent that speaks the Agent Client Protocol v1 over stdio can be seated through an `acp` instance with the flavor `generic` and its own `command` (an executable on `PATH` or an absolute path) plus optional `args` (one per line in the editor, at most 64 single-line entries). The preset flavors `opencode`, `agy` and `hermes` launch their known CLI; a `command` set on them replaces the preset executable. Seat it with `provider: "acp"` and `instance: "<id>"`. A generic agent's models and session commands come from what it advertises at runtime (`availableModels`/`configOptions`, `available_commands_update`); mid-turn steering is used only when the agent advertises it. Like the other ACP agents it runs only in `full-access` (Concile cannot verify a tool boundary of an arbitrary agent, so `read-only` and `workspace-edit` stay blocked); its `session/request_permission` requests go through Concile's fail-closed permission bridge (`concile/providers/acp/policy.py`). The env overlay follows the rules below.

```json
{"action": "instance_action", "subaction": "save", "instance_id": "my-agent", "driver": "acp", "label": "My ACP agent",
 "config": {"flavor": "generic", "command": "my-agent", "args": ["acp", "--stdio"]},
 "env": [{"name": "MY_AGENT_API_KEY", "ref": "env:MY_AGENT_API_KEY"}]}
```

**Secrets are stored as references only.** An env entry is `{"name", "value"}` or `{"name", "ref"}`; a reference is `env:NAME` (a variable of the Concile process) or `keychain:SERVICE:ACCOUNT` (macOS keychain via `/usr/bin/security`, 5 s timeout), resolved when the instance is bound and passed only to that instance's child process. Names that look like secrets (`*KEY*`, `*TOKEN*`, `*SECRET*`, `*PASSWORD*`, `*CREDENTIAL*`) must use a `ref`; internal `CONCILE_*` names are refused, and so are names that inject code into the provider or the programs it runs, as a value or a reference (`unsafe_env`): the loader variables `LD_*` and `DYLD_*`, `NODE_OPTIONS`, `NODE_PATH`, the shell startup hooks `BASH_ENV`, `ENV`, `ZDOTDIR`, `PROMPT_COMMAND`, `SHELLOPTS`, `PS4`, the interpreter hooks `PYTHONPATH`, `PYTHONHOME`, `PYTHONSTARTUP`, `PYTHONUSERBASE`, `PERL5OPT`, `PERL5LIB`, `PERLLIB`, `RUBYOPT`, `RUBYLIB`, `JAVA_TOOL_OPTIONS`, `JDK_JAVA_OPTIONS`, `_JAVA_OPTIONS`, and git's `GIT_CONFIG*`, `GIT_EXEC_PATH`, `GIT_SSH`, `GIT_SSH_COMMAND`, `GIT_ASKPASS`, `SSH_ASKPASS`, `GIT_PROXY_COMMAND`, `GIT_EXTERNAL_DIFF`, `GIT_TEMPLATE_DIR` (one-line rationale each in `concile/proc_utils.py` `UNSAFE_ENV_NAMES`). `PATH`, `HOME`, a CLI's own `*_HOME` and the git identity stay allowed. Child processes never receive such an overlay entry even from a stored row (skipped and logged by name). Any literal — an env value or a config string — that secret redaction would alter is refused at save time ("looks like a secret"), so stored values round-trip through the editor verbatim. A row stored before this rule that breaks it is reported unavailable (`secret_literal`) with the value withheld until it is replaced by a reference.

**Reason codes.** An unavailable instance carries a machine-readable code, set by the provider registry where it decides (`registry.Unavailable.code`), and an English `reason` detail for logs (redacted, never a secret value). The UI shows the code's message in EN/DE/zh-TW (`instance.reason.<code>`).

| Code | Meaning |
|---|---|
| `disabled` | The instance is disabled. |
| `invalid_config` | The stored config or env overlay fails validation (unknown key, wrong type, malformed JSON, driver without overlay, …). |
| `secret_literal` | A stored literal looks like a secret; replace it with an `env:`/`keychain:` reference. |
| `default_modified` | A default instance was hand-edited to another config or an env overlay. |
| `secret_unresolved` | An `env:`/`keychain:` reference cannot be resolved. |
| `driver_mismatch` | The seat's provider is not the instance's driver. |
| `unknown_instance` | No instance with this id exists. |
| `bind_failed` | The driver could not build the instance (adapter or runtime error, or a CLI version the compat table rejects). |
| `models_unavailable` | The model listing of a custom instance failed (the instance itself stays usable). |
| `unsafe_env` | A stored env entry names a loader, interpreter or git hook variable (e.g. `DYLD_*`, `LD_PRELOAD`, `NODE_OPTIONS`, `GIT_CONFIG_*`); remove it. The row is reported, never rewritten. |

### 1.3 Warm process pool

Every warm provider process (Antigravity stream-json follow-ups, `agy acp` seat clients, Pi RPC processes, ACP seat clients) lives in one session pool: a session in use is never evicted; idle sessions are closed by LRU per instance, by a global budget and by an idle TTL. `concile_server.py --status` shows it under `session_pool`. Sizes are read from the environment when Concile starts (invalid values are logged and replaced by the default):

| Variable | Default | Meaning |
|---|---|---|
| `CONCILE_POOL_MAX_SESSIONS` | 64 | Live pooled sessions across all providers and instances |
| `CONCILE_POOL_IDLE_TTL_S` | 600 | Idle seconds before a session is closed (`0` = never) |
| `CONCILE_POOL_MAX_AGY` | 16 | Antigravity stream-json warm processes per instance |
| `CONCILE_POOL_MAX_AGY_ACP` | 16 | Antigravity `agy acp` seat clients per instance |
| `CONCILE_POOL_MAX_PI` | 16 | Pi RPC processes per instance |
| `CONCILE_POOL_MAX_ACP` | 32 | ACP seat clients per instance (OpenCode, Hermes ACP, …) |

### 1.4 Retry and backoff

A failed provider attempt is retried under the instance's **retry policy** (`concile/providers/retry.py`), applied in one place of the seat turn (`SeatTurn._invoke`). The decision is generic over the driver's `ProviderFailure`: only a failure the driver marked `retryable` whose class the policy names (`usage_limit`, `provider_error`, `timeout`) is retried. A reset time (`reset_at`, HTTP `Retry-After`) is waited for exactly, unless it lies beyond `max_delay_s` (a usage limit that resets in hours ends the turn instead); otherwise the delay is `base_delay_s · 2^(attempt−1)`, capped at `max_delay_s` and spread by ±`jitter`.

**Never retried:** a Stop; auth and config errors (`access_blocked`, HTTP 401/403, no model); an uncertain outcome (`outcome_unknown`); a lost session (the seat's own one-time retry with the full history handles it); an attempt whose prompt reached the provider (delivery confirmed, output streamed, or a new native session created) or that had side effects (a mutating send, tool activity, an approval request).

While it waits the seat shows `Retrying in Ns (rate limit), attempt 2/3…` (EN/DE/zh-TW). A Stop ends the wait at once and the turn ends as `cancelled`. The seat **keeps its leases** during the wait (the heartbeat keeps them alive): the retry belongs to the same turn and its single `seat.turn.start` effect, and releasing them would let another turn take the seat in the middle; each wait is bounded by `max_delay_s` (at most 300 s).

| Driver | `max_attempts` | `base_delay_s` | `max_delay_s` | `jitter` | `classes` |
|---|---|---|---|---|---|
| `openai_http` | 3 | 2 | 60 | 0.2 | `usage_limit,provider_error` |
| every CLI driver (`codex`, `claude`, `antigravity`, `hermes`, `pi`, `acp`) | 1 (off) | 2 | 60 | 0.2 | `usage_limit,provider_error` |

A CLI retries its own transport errors, and its usage limits reset in hours, so the turn engine does not retry it again by default. An instance overrides the default field by field with the optional `retry` config field (`lines`: one `key=value` per line; keys `max_attempts` 1–5, `base_delay_s` 0–60, `max_delay_s` 0–300, `jitter` 0–1, `classes` comma-separated). The merged policy is validated when the instance is saved (e.g. `base_delay_s` may not exceed `max_delay_s`) and stored in canonical form; without an override the config has no `retry` key. Default instances keep their built-in config, so only custom instances (`pi`, `acp`, `openai_http`) can change it:

```json
{"action": "instance_action", "subaction": "save", "instance_id": "local-llm", "driver": "openai_http",
 "config": {"base_url": "http://127.0.0.1:8013/v1", "retry": ["max_attempts=5", "max_delay_s=120"]}}
```

The Autopilot detects a usage limit when a seat's failure class is `usage_limit` (`ProviderFailure.cls`), not by matching error text. It parks only that seat while the others go on, and pauses the session (`usage_limit`, resumable) once no other seat can go on; CLIs that report a limit only as text are classified at the provider boundary (`providers/failure.py`). When every limited seat reported a reset time, the stop note names it ("… resets at 2026-12-07 18:00 CET") and its metadata carries `reset_at`.

---

## 2. Multi-Seat Routing & Consensus

- **Broadcast (no `@mention`):** Sent to all enabled seats in the room; every seat contributes to the shared room history.
- **Targeted (`@codex`, `@antigravity`, `@claude`, `@pi`, etc.):** Only addressed seats reply, while the Q&A remains visible to all peers on their next turn.
- **Consensus Rounds (`/discuss` or Discuss button):** Runs a structured peer-discussion round over prior answers with automatic dissent detection.
- **Shared workspace.** Parallel chat and discussion let participants work in the same checkout. Agree on who edits each file and hand off overlapping edits. Concile respects exclusive workspace leases from other runs but does not lock individual files. Choose `Serial` for sequential chat writes.
- **Separate checkouts.** In a Git repository with commits, `/worktree enable` assigns a detached checkout to each seat. Its prompt and working directory point to that checkout. Uncommitted changes in the main checkout are absent. The provider still validates the selected access mode, including `full-access` and `turbo`. A worktree is not a sandbox. Full-access processes can reach other checkouts. Plan mode and read-only restrictions still apply. A missing binding blocks execution. Outside Git, the explicit single-writer fallback keeps other seats read-only. Use `/worktree disable` to return to the shared directory. Review and apply any wanted patches separately.

---

## 3. Complete Slash Command Families

Concile uses a unified declarative command registry (`concile/slash/`, one `SlashCommandSpec` per command with its help text, argument parser and handler; parsed, listed and validated by `concile/slash_commands.py`) with 4 execution kinds (`native`, `concile`, `prompt_template`, `native_ui_only`) plus collision-safe workspace skill discovery (`.agents/skills`, `.claude/skills`, `.codex/skills`, `~/.hermes/skills`).

| Category | Commands | Notes |
|---|---|---|
| **Long-Horizon Goals** | `/goal <objective>`, `/goal status`, `/goal pause`, `/goal resume`, `/goal budget ...`, `/goal clear` | Durable goal ledger with lease fencing, budget enforcement, pre-send serial warning for shared folders (suggesting `/worktree enable` for parallel writers), and restart reconciliation. Codex supports full native lifecycle; Claude receives isolated authorized objective; AGY supports start & status. |
| **Session & History** | `/fork [title]`, `/rewind [seq] [chat\|files]`, `/clear [@seat]`, `/compact [focus]`, `/btw <question>` | `/rewind` shows a confirmation banner with Git baseline verification; `/fork` forks Codex/Claude sessions natively; `/compact` and Auto-Compact compact natively on Codex and on Antigravity over `agy acp` only (on the `stream-json` fallback agy passes `/compact` to the model as a normal message, so stream-json seats are never auto-compacted); a typed `/compact` follows the seat's bound instance, not its provider id: native only where the instance declares `native_compact`, otherwise (Claude, OpenCode, Pi, Hermes, Antigravity on `stream-json`) the summary prompt template, and only a native compaction resets the seat's usage accounting (compaction baseline). The catalog's `provider_modes` show each provider's default instance, `seat_capabilities` each seat's instance; `/btw` honors leading `@mentions` only, badges live & committed replies, and never interrupts active Autopilot or goals. |
| **Control & Automation** | `/steer <hint>`, `/schedule list\|once\|cron\|pause\|resume\|delete`, `/review [uncommitted\|branch\|commit\|ultrareview]`, `/discuss`, `/stop [@seat]` | `/steer` routes natively to Antigravity over ACP, Codex, Pi and OpenCode; queued seats across all providers accept pre-turn notes via targeted `@seat` messages or inline `Queue note` without workspace-lease collisions; `/schedule` uses journaled admission + conflict checks. |
| **Planning & Inspection** | `/plan [on\|off\|task]`, `/grill-me`, `/boost`, `/diff`, `/context`, `/usage`, `/tasks`, `/add-dir <path>` | `/grill-me` uses Codex structured interview mode with interactive question cards; `/plan on` toggles read-only planning on verifiable seats. |
| **Git Worktrees** | `/worktree status\|create\|diff\|apply\|prune\|enable\|disable` | Detached per-seat worktrees on identical `base_commit`, SHA-256 patch preview/apply with drift protection, clean-only prune. |
| **Configuration & Discovery** | `/model`, `/effort`, `/mode`, `/skills`, `/agents`, `/mcp`, `/hooks` | Live inspection and per-seat updates directly from the chat composer. |
| **Structured Workflows** | `/teamwork`, `/swarm`, `/research`, `/brainstorm`, `/learn`, `/alien-science` | Multi-step resumable workflows with independent Verifier gate (immutable criteria) and confirmed provider handovers (`handover_confirm`). Each kind is one `WorkflowKind` in `concile/workflow/kinds.py` (default steps, verifier policy, handover rules, preamble). |

**Execution kind per seat.** `concile/providers/slash_modes.py` (`PROVIDER_MODES`) assigns each built-in command an execution kind per provider; the ACP instances share OpenCode's Concile and template modes. A `native` mode that depends on a verified capability holds only on an instance that declares it (`NATIVE_REQUIRES`: `/compact` needs `native_compact`), otherwise the command falls back fail-closed (to the prompt template). The catalog shows the default instance per provider (`provider_modes`) and the resolved kind per seat (`seat_capabilities`).

**Steering an Antigravity seat.** Use `@antigravity /steer <hint>` with the seat’s actual handle. A queued seat can accept a note before its turn starts. For a running seat, Concile pins the run and checks the instance and native session before sending. The inline control appears once a bound ACP turn starts streaming. Stream-JSON and sidecar questions have no such control. An ACP queue acknowledgement means the client queued the request. It does not prove the model read it.

A peer may still be working after the target finished. A local refusal records the request as failed and creates no steering event or paid follow-up. Check the draft before resending. Use an ordinary `@antigravity` message for a new turn. If acknowledgement was lost, check the conversation before repeating the instruction.

### 3.1 Antigravity native slash commands

For Antigravity seats the catalog lists `/goal`, `/plan`, `/grill-me`, `/boost`, `/teamwork`, `/swarm`, `/learn`, `/browser` and `/agents` as `native`. For the commands agy expands itself (`AGY_NATIVE_SLASH` in `concile/slash_commands.py`: `goal`, `plan`, `grill-me`, `compact`, `boost`, `teamwork`, `swarm`, `learn`, `browser`; capability `native_slash_expansion`), Concile sends the bare command in the prompt instead of a Concile template; when such a seat is a round's only target, `/teamwork`, `/swarm` and `/learn` run as one native step on it instead of a multi-step Concile workflow. `/compact` is native only over `agy acp` (§3, Session & History). `/agents` is answered by Concile itself (`concile/slash/info.py`): it lists the room's seats and the subagents `agy agents` discovers. On every other provider `/browser` is the prompt template.

**Transports (verified with agy 1.5.25, 2026-12-07).** Expansion on `stream-json` was checked with real turns; over `agy acp` the commands agy offers are its `available_commands_update` session commands.

| Command | Expanded by agy on `stream-json` | Offered by agy over ACP |
|---|---|---|
| `/goal`, `/plan`, `/grill-me`, `/boost`, `/teamwork`, `/swarm`, `/learn` | yes | yes |
| `/browser` | yes (agy hands the task to its browser subagent) | yes |
| `/compact` | no: plain text to the model, the stored context stays | yes (native compaction) |
| `/agents` | no: CLI-internal (`/agents takes no arguments`); Concile answers it | no |

Over ACP agy also offers `/schedule`, `/run-workflow`, `/agy-customizations` and `/antigravity-guide`; Concile's own `/schedule` keeps its meaning in the composer.

**Read-only and side questions.** The specialized Antigravity driver runs read-only prompts in a separate Stream-JSON process, including when ACP is preferred. The CLI's [ACP permission callback](https://antigravity.google/docs/ide/extensions/acp/) can be skipped for local pregrants. The terminal sandbox alone cannot block direct file tools. Concile applies per-session [deny rules](https://antigravity.google/docs/cli/permissions/) for file writes, command execution, MCP calls, URL execution and downloads. This limits agent tools. It does not isolate installed plugins or hooks at the OS level. A read-only `/plan` may answer inline when artifact creation is blocked. Live steering and native compaction require unrestricted ACP.

An Antigravity `/btw` uses a fresh read-only process, a short room digest and any live seat snapshot. The process receives no parent ID or additional room directories. It cannot advance the parent projection. General ACP fork requests require advertised support and a distinct returned session ID before a prompt is sent.

**Compaction and reported settings.** Only ordinary unrestricted prompts can fall back to a warm stream after an ACP connection failure. A native `/compact` requires the same existing ACP session and the observed command completion signature (a clean `end_turn` with no model answer). A normal summary or a changed thread cannot rebase usage. This signature is not a measurement of freed tokens. A requested effort is separate from the ACP server's reported thought level. Unknown values stay unknown. The count of `--add-dir` arguments records what was forwarded, without implying that the agent accessed those paths. Changing or revoking a room directory replaces the pooled process on its next turn.

The isolated regression tests in [test_concile_agy_acp_and_fast_btw.py](../tests/test_concile_agy_acp_and_fast_btw.py) and [test_compact_integration.py](../tests/test_compact_integration.py) exercise a scripted CLI peer. They verify routing, flags, a simulated pregrant and session identity. They do not independently certify a specific installed CLI's sandbox implementation.

---

## 4. Interactive Approvals, Attachments & Scheduler

- **Bidirectional Interactions (`pending_interactions` & Cross-Room Recovery):** Supports `approval`, `user_input`, `reconcile_confirm`, `rewind_confirm`, and `handover_confirm` — all bound to exact room, seat, and policy/anchor hashes with fail-closed expiration. Pending `reconcile_confirm` recovery banners also surface across sibling rooms sharing the same canonical workspace (`workspace_recovery_interactions`, respecting isolated worktree bindings) so blocked workspaces can be resolved in-place without leaving the active room. Deterministic provider usage/rate-limit errors on durable `/goal` runs transition cleanly to `usage_limited` and release workspace/seat/session leases instead of deadlocking sibling seats.
- **Attachments (max 10 MiB/file):** Composer-scoped attachments for the next regular message. Supported images and UTF-8 text files are forwarded to authorized Codex seats; unsupported MIME types or recipients are rejected before provider invocation.
- **Durable Scheduler:** Every due one-shot (`once`) or `cron` schedule gets a persisted execution ID before dispatch, checks budget/policy/provider conflicts at admission, and transitions cleanly to terminal status.

### Recovering after Stop

1. Check the recovery preview and any jobs that might still be running outside Concile. A stopped seat only proves that the local turn ended. The file list may be incomplete.
2. For a cancelled Antigravity ACP goal, choose **Resume from checkpoint** in the original room. Concile checks the goal revision, workspace snapshot, original provider session, explicit stop request and completed cancellation of the local turn. A missing confirmation or a changed workspace keeps the barrier in place. Review the updated preview before trying again.
3. Once the goal is paused, send a regular chat message to the intended seats. The recovery confirmation itself starts no paid Antigravity turn. The original goal and partial answer stay in the transcript. The next chat can include the partial answer under the normal context budget, even on the same native session. Check the history for queued hints before resending anything. Saved hints alone do not establish that a model received them.
4. If a seat never started, Concile closes its unused first reservation separately. It does not rerun that seat automatically. For providers with a native goal API, the provider's turn history remains authoritative.

**Discard goal** ends the goal and keeps the workspace files. It is a separate decision. Neither action rolls back external processes or file changes.
