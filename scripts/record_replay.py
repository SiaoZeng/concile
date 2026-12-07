#!/usr/bin/env python3
"""Record a real provider session into a Concile replay transcript (NDJSON, format 1).

The recorder drives the REAL Concile adapter class (so argv, handshake and framing are exactly what
Concile sends) and wraps the spawned provider process: every line Concile writes to the process'
stdin becomes an ``expect_outbound`` entry, every line Concile reads from stdout/stderr becomes an
``emit_inbound`` entry, a signal the process survives becomes ``expect_signal``, and the exit
becomes ``runtime_exit``. Supported transports: JSON-RPC over stdio (Codex app-server, Pi RPC, ACP:
opencode / hermes_acp / agy_acp / acp) and one-shot stream-json (Claude, AGY, Hermes). See
``tests/replay/transcript.py`` for the format.

Provider ``agy`` records the legacy one-shot stream-json transport (``AgyAdapter(agy_bin=...)``);
provider ``agy_acp`` records the default AGY seat transport: native ``agy acp`` driven through
``AgyAdapter(prefer_acp=True).run_acp_turn`` with the Zero-MCP lean ``GEMINI_HOME`` profile in a
throwaway data dir (its ``AcpClient`` spawns from ``concile.providers.acp.adapter``, which is the patched
module). A silent fallback to stream-json is reported as a failed scenario.

Privacy pipeline (every transcript, live or ``--reprocess``ed, passes all three steps in order):

1. Scrubbing: every string goes through ``concile.redaction.redact_text`` and local paths are
   replaced: the workspace becomes ``<workspace>``, the home directory ``<home>`` (and its path slug
   ``<home-slug>``), temp dirs ``<tmp>``, the host name ``<host>``, ``--scrub`` terms
   ``<redacted>``, the provider binary ``<bin>/<name>``. Request ids Concile sends become
   ``$capture`` tokens and the provider's responses ``$ref`` tokens.
2. Minimization (`MINIMIZE_RULES`): a declarative per-protocol table replaces environment-specific
   payloads (installed slash commands/skills, MCP server names and configs, account plan and rate
   limits, model/mode catalogs, config echoes) with neutral synthetic values of the same shape;
   in OUTBOUND frames environment-dependent values become matchers (``$type``), so replay does not
   depend on the recording machine. Each rule names the adapter code that (does not) consume the
   field; the applied rule ids and counts are stored in ``metadata.minimized``.
3. Leak audit (`LeakAudit`): fails (exit 4, NOTHING written) when the output still contains an
   absolute path outside a placeholder, a home-path slug, an e-mail address, the host or user
   name, a JWT or long base64-like token, a ``redact_text`` secret pattern, or any term of
   ``--deny-file``.

Outbound frames an adapter re-sends a timing-dependent number of times (`REDUNDANT_OUTBOUND`, e.g.
Codex' polled ``turn/interrupt``) are added to the header's ``ignore_outbound`` so the recorded
occurrence stays expected while extra copies are tolerated.

The scenario outcome (``{"ok", "error", "action"}``) is stored as the header ``summary`` and the
driver parameters as ``metadata.driver``; ``tests/test_concile_replay_recorded.py`` replays every
fixture under ``tests/replay/recorded/`` through the same `run_scenario` and asserts both.

Usage (run with a throwaway workspace; the adapters run in full-access mode there):

    python3 scripts/record_replay.py --provider codex --scenario simple_turn \
        --workspace /tmp/concile-rec-ws --out tests/replay/recorded/codex/simple_turn.ndjson

    # Minimize + audit an existing recording without re-running the provider; the scenario
    # summary is read from the recorder's JSON output saved next to it (IN with suffix .log).
    python3 scripts/record_replay.py --reprocess old.ndjson --out tests/replay/recorded/x/y.ndjson

Scenarios: ``simple_turn`` (default prompt), ``cancel_during_streaming`` (Stop after the first
streamed delta), ``steer`` (live steer after the first delta: codex, pi, ACP with steering),
``hermes_continuation`` (keep the session open ``--linger`` seconds after the turn to capture
post-settlement updates), ``opencode_question`` (opencode: prompt that makes the agent ask the
user). Any other ``--scenario`` name records a plain turn with ``--prompt``.
ALWAYS review the output manually before committing it.

Python 3.9 standard library only.
"""

from __future__ import annotations

import argparse
import copy
import getpass
import importlib
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import types
from collections import Counter
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, NamedTuple, Optional, Sequence, Tuple

ROOT = Path(__file__).resolve().parents[1]
for _p in (ROOT, ROOT / "tests"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from concile.redaction import redact_text
from replay.transcript import TranscriptError, dump_transcript, load_transcript

_REAL_SUBPROCESS = subprocess
ACP_PROVIDERS = ("opencode", "hermes_acp", "agy_acp", "acp")
PROVIDERS = ("codex", "pi", "claude", "agy", "hermes", *ACP_PROVIDERS)
PROTOCOL_BY_PROVIDER = {
    "codex": "jsonrpc-stdio", "pi": "pi-rpc", "claude": "stream-json", "agy": "stream-json",
    "hermes": "stream-json", **{p: "jsonrpc-stdio" for p in ACP_PROVIDERS},
}
SCENARIO_PROMPTS = {
    "simple_turn": "Reply with exactly one short sentence: hello from the replay recorder.",
    "cancel_during_streaming": "Count slowly from 1 to 200, one number per line.",
    "steer": "Write a numbered list of 30 ideas for naming a cat, one per line.",
    "hermes_continuation": ("Start `sleep 5 && echo indexing-done` as a background process, tell me you started it, "
                            "and report the result when it finishes."),
    "opencode_question": "Before doing anything, ask me which database (postgres or sqlite) I want, then stop.",
}
STEER_TEXT = "Stop the list now and answer with the single word: steered."
DEFAULT_ACCESS_MODE = "full-access"
MODULE_BY_PROVIDER = {
    "codex": "concile.codex_adapter", "pi": "concile.pi_adapter", "claude": "concile.claude_adapter",
    "agy": "concile.agy_adapter", "hermes": "concile.hermes_adapter",
    **{p: "concile.providers.acp.adapter" for p in ACP_PROVIDERS},
}
# Modules besides the adapter's own that signal provider process groups: the shared one-shot `ProcessTable`
# sends the Stop of every stream-json CLI (claude, hermes, agy) since task 3G.
SIGNAL_MODULES = ("concile.providers.transport.oneshot",)

EXIT_SCENARIO_FAILED = 3
EXIT_LEAK_AUDIT = 4


class ScenarioError(RuntimeError):
    """The scenario action could not be performed (e.g. no streamed delta arrived)."""


# --------------------------------------------------------------------------- scrubbing


class Scrubber:
    """`redact_text` plus replacement of local paths with transcript placeholders."""

    def __init__(
        self,
        *,
        workspace: Optional[str],
        home: Optional[str],
        binaries: Sequence[str] = (),
        extra_terms: Sequence[str] = (),
        host_names: Optional[Sequence[str]] = None,
        tmp_dirs: Optional[Sequence[str]] = None,
    ) -> None:
        pairs: List[Tuple[str, str]] = []
        for raw in binaries:
            if raw:
                pairs.append((raw, f"<bin>/{Path(raw).name}"))
                real = os.path.realpath(raw)
                if real != raw:
                    pairs.append((real, f"<bin>/{Path(raw).name}"))
        for raw, token in ((workspace, "<workspace>"), (home, "<home>")):
            if raw:
                pairs.append((os.path.realpath(raw), token))
                pairs.append((str(raw).rstrip("/") or "/", token))
        if home:
            # Tools encode paths as slugs (e.g. `/Users/x/proj` -> `-Users-x-proj`); scrub those too.
            for base in {os.path.realpath(home), str(home).rstrip("/")}:
                slug = base.replace("/", "-")
                if len(slug) > 2:
                    pairs.append((slug, "<home-slug>"))
        if tmp_dirs is None:
            tmp_dirs = [tempfile.gettempdir(), "/private/tmp", "/private/var/folders"]
        for raw in tmp_dirs:
            if raw:
                for variant in {os.path.realpath(raw), str(raw).rstrip("/")}:
                    if variant and variant != "/":
                        pairs.append((variant, "<tmp>"))
        if host_names is None:
            host_names = default_host_names()
        for name in host_names:
            # Very short names would corrupt ordinary words; real host names are longer.
            if name and len(name) >= 4 and name.lower() != "localhost":
                pairs.append((name, "<host>"))
        for term in extra_terms:
            if term and len(term) >= 4:
                pairs.append((term, "<redacted>"))
        # Longest first so nested paths (workspace under home, bin under home) win.
        seen = set()
        self._pairs = []
        for src, dst in sorted(pairs, key=lambda p: len(p[0]), reverse=True):
            if src and src != "/" and src not in seen:
                seen.add(src)
                self._pairs.append((src, dst))

    def text(self, value: str) -> str:
        out = redact_text(value)
        for src, dst in self._pairs:
            if src in out:
                out = out.replace(src, dst)
        return out

    def value(self, obj: Any) -> Any:
        if isinstance(obj, str):
            return self.text(obj)
        if isinstance(obj, list):
            return [self.value(v) for v in obj]
        if isinstance(obj, dict):
            return {self.text(str(k)): self.value(v) for k, v in obj.items()}
        return obj


def default_host_names() -> List[str]:
    full = socket.gethostname()
    return [n for n in {full, full.split(".")[0], socket.getfqdn()} if n]


def default_user_names() -> List[str]:
    names = {Path.home().name}
    try:
        names.add(getpass.getuser())
    except (KeyError, OSError) as exc:  # no passwd entry / no login name: the home dir name remains
        print(f"record_replay: could not determine the login name: {exc}", file=sys.stderr)
    return sorted(n for n in names if n)


def summary_with_placeholders(summary: Mapping[str, Any], placeholders: Mapping[str, str]) -> Dict[str, Any]:
    """Map concrete local values (e.g. the replay workspace) back to their placeholders."""
    out: Dict[str, Any] = {}
    for key, value in summary.items():
        if isinstance(value, str):
            for token, concrete in sorted(placeholders.items(), key=lambda kv: len(kv[1]), reverse=True):
                if concrete:
                    value = value.replace(concrete, token)
        out[key] = value
    return out


# --------------------------------------------------------------------------- minimization

# Neutral synthetic values. They keep the JSON shape every adapter parses (verified per rule below).
SYNTHETIC_ID = "00000000-0000-4000-8000-000000000000"
SYNTHETIC_PLAN = "plus"
SYNTHETIC_RATE_PERCENT = 12
SYNTHETIC_RESETS_AT = 1800000000
SYNTHETIC_DIAGNOSTIC = "diagnostic text removed by the replay recorder (environment-specific)"
SYNTHETIC_COMMAND = {"name": "compact", "description": "Compact the session (synthetic entry, replay recorder)."}
SYNTHETIC_COMMAND_WITH_INPUT = {"name": "review", "description": "Review changes (synthetic entry, replay recorder).",
                                "input": {"hint": "<argument>"}}
SYNTHETIC_TIER = {"name": "Synthetic Tier", "id": "synthetic-tier"}


class MinimizeRule(NamedTuple):
    """One declarative (immutable) minimization rule.

    ``direction``: ``inbound`` (provider -> Concile JSON frames), ``outbound`` (Concile -> provider
    frame patterns), ``stderr`` (raw stderr lines) or ``argv`` (header argv items).
    ``on``: frame selectors, any of ``method:<m>`` (frame ``method``), ``response:<m>`` (response
    to Concile's request ``<m>``, resolved via ``$capture``/``$ref``), ``event:<e>`` (stream-json
    ``event``/``type``); empty = every frame.
    ``path``: keys from the frame root; ``*`` = every list item / object value, ``("**", key)`` =
    ``key`` at any depth. ``action``: ``(name, *args)`` from `_ACTIONS`.
    """

    rule_id: str
    direction: str
    action: Tuple[Any, ...]
    path: Tuple[str, ...] = ()
    on: Tuple[str, ...] = ()
    providers: Tuple[str, ...] = ()
    reason: str = ""


_ALL_ACP = ACP_PROVIDERS
MINIMIZE_RULES: Tuple[MinimizeRule, ...] = (
    # ---- every provider, inbound: account / identity data (no adapter reads these values, only
    # codex_adapter copies `account/rateLimits/updated` params into tracker.rate_limits as a dict).
    MinimizeRule("account.plan", "inbound", ("const", SYNTHETIC_PLAN), ("**", "planType"),
                 reason="account plan; codex_adapter never branches on it"),
    MinimizeRule("account.plan", "inbound", ("const", SYNTHETIC_PLAN), ("**", "plan_type")),
    MinimizeRule("account.rate_limits", "inbound", ("rate_limits",), ("**", "rateLimits"),
                 reason="quota usage; codex_adapter stores the dict opaquely (shape kept)"),
    MinimizeRule("account.rate_limits", "inbound", ("rate_limits",), ("**", "rate_limits")),
    *(MinimizeRule("identity.id", "inbound", ("const", SYNTHETIC_ID), ("**", key),
                   reason="persistent installation/account identifiers; never read by adapters")
      for key in ("installationId", "installation_id", "accountId", "account_id", "userId", "user_id",
                  "organizationId", "organization_id")),
    MinimizeRule("identity.email", "inbound", ("const", "<email>"), ("**", "email")),
    MinimizeRule("identity.user_agent", "inbound", ("const", "<user-agent>"), ("**", "userAgent"),
                 reason="contains OS build and client versions; never read by adapters"),
    MinimizeRule("identity.user_agent", "inbound", ("const", "<user-agent>"), ("**", "user_agent")),
    MinimizeRule("account.tier", "inbound", ("synthetic_tier",), ("**", "tier"),
                 reason="subscription tier object (agy session/new _meta); booleans are kept"),
    MinimizeRule("config.instruction_sources", "inbound", ("empty_like",), ("**", "instructionSources"),
                 reason="config echo of the user's AGENTS.md locations; codex_adapter ignores it"),
    MinimizeRule("config.mcp_servers", "inbound", ("empty_like",), ("**", "mcpServers"),
                 reason="user MCP server configs; never read from inbound frames"),
    MinimizeRule("config.mcp_servers", "inbound", ("empty_like",), ("**", "mcp_servers")),
    # ---- every provider, outbound: the MCP server list Concile forwards depends on local config.
    MinimizeRule("config.mcp_servers.outbound", "outbound", ("match_type",), ("**", "mcpServers"),
                 reason="environment-dependent session/new parameter -> `$type` matcher"),
    MinimizeRule("config.mcp_servers.outbound", "outbound", ("match_type",), ("**", "mcp_servers")),
    # ---- Codex app-server.
    MinimizeRule("codex.mcp_server_name", "inbound", ("alias", "mcp"), ("params", "name"),
                 on=("method:mcpServer/startupStatus/updated",), providers=("codex",),
                 reason="user MCP server names; codex_adapter does not handle startupStatus"),
    MinimizeRule("codex.mcp_server_name", "argv", ("argv_alias", r"(mcp_servers\.)(\"(?:[^\"\\]|\\.)*\"|[\w-]+)(\.)",
                                                   "mcp"), providers=("codex",),
                 reason="`-c mcp_servers.<name>.enabled=false` built from ~/.codex/config.toml"),
    MinimizeRule("codex.config_echo", "inbound", ("text", SYNTHETIC_DIAGNOSTIC), ("params", "summary"),
                 on=("method:configWarning",), providers=("codex",),
                 reason="echoes ~/.codex/config.toml keys; codex_adapter does not handle configWarning"),
    MinimizeRule("codex.config_echo", "inbound", ("text", SYNTHETIC_DIAGNOSTIC), ("params", "details"),
                 on=("method:configWarning",), providers=("codex",)),
    MinimizeRule("codex.config_echo", "inbound", ("text", SYNTHETIC_DIAGNOSTIC), ("params", "message"),
                 on=("method:warning",), providers=("codex",),
                 reason="same config echo as thread warning; not handled by codex_adapter"),
    MinimizeRule("codex.config_echo", "stderr", ("text", SYNTHETIC_DIAGNOSTIC), providers=("codex",),
                 reason="app-server logs echo config.toml; stderr only feeds the error tail"),
    MinimizeRule("codex.moderation", "inbound", ("empty_like",), ("params", "metadata"),
                 on=("method:turn/moderationMetadata",), providers=("codex",),
                 reason="per-account moderation classifier output; not handled by codex_adapter"),
    MinimizeRule("agy.account_notice", "stderr", ("text_matching", r"(?i)\baccount\b", SYNTHETIC_DIAGNOSTIC),
                 providers=("agy", "agy_acp"),
                 reason="account entitlement notices; agy_adapter uses stderr only as an error tail"),
    # ---- AGY / Claude stream-json init: installed tool / command / plugin catalogs. agy_adapter
    # reads only init.model; claude_adapter reads none of these keys.
    MinimizeRule("catalog.tools", "inbound", ("const", ["run_command", "view_file", "write_to_file"]),
                 ("init", "tools"), on=("event:init",), providers=("agy",),
                 reason="tool catalog incl. plugin/MCP tools; agy_adapter reads only init.model"),
    MinimizeRule("catalog.tools", "inbound", ("const", ["Bash", "Read", "Edit"]), ("tools",),
                 on=("event:system",), providers=("claude",)),
    MinimizeRule("catalog.commands", "inbound", ("const", ["compact"]), ("slash_commands",),
                 on=("event:system",), providers=("claude",)),
    *(MinimizeRule("catalog.extensions", "inbound", ("empty_like",), (key,), on=("event:system",),
                   providers=("claude",)) for key in ("agents", "skills", "plugins")),
    MinimizeRule("catalog.commands", "inbound", ("synthetic_commands",), ("commands",), providers=("claude",),
                 reason="installed slash commands incl. user skills (control/init frames); claude_adapter reads none"),
    MinimizeRule("claude.socket_path", "inbound", ("const", "<socket>"), ("**", "messaging_socket_path"),
                 providers=("claude",),
                 reason="local IPC socket path of the CLI session; never read by claude_adapter"),
    # ---- Pi RPC: the echoed system prompt (skills, context files) is environment-specific.
    MinimizeRule("pi.prompt_sections", "inbound", ("empty_like",), ("**", "sections"), providers=("pi",),
                 reason="system-prompt sections (installed skills, context files); pi_adapter reads only "
                        "assistant messages (text, usage, stopReason)"),
    # ---- ACP: installed slash commands / skills and model / mode catalogs.
    *(MinimizeRule("acp.available_commands", "inbound", ("synthetic_commands",), ("params", "update", key),
                   on=("method:session/update",), providers=_ALL_ACP,
                   reason="installed skills/commands; acp_adapter keeps name/description/input only")
      for key in ("availableCommands", "available_commands", "commands")),
    *(MinimizeRule("acp.config_catalog", "inbound", ("keep_current_options",), ("**", key), providers=_ALL_ACP,
                   reason="model/mode option lists; acp_adapter._model_option reads only currentValue")
      for key in ("configOptions", "config_options")),
    MinimizeRule("acp.model_catalog", "inbound", ("keep_current_models",), ("**", "models"), providers=_ALL_ACP,
                 reason="acp_adapter._model_option falls back to models.currentModelId only"),
    MinimizeRule("acp.mode_catalog", "inbound", ("keep_current_modes",), ("**", "modes"), providers=_ALL_ACP,
                 reason="user-defined agents/modes; acp_adapter does not read availableModes"),
    # Runs after the catalog reductions above: the remaining *current* model can itself name a private
    # endpoint/router (e.g. a Hermes custom provider). acp_adapter only reports the current model and
    # compares it with an explicitly requested one, so a consistent alias keeps replay semantics.
    *(MinimizeRule("acp.model_identity", "inbound", ("alias_model_options",), ("**", key), providers=_ALL_ACP,
                   reason="current model id/name may name a private endpoint; consistent alias")
      for key in ("configOptions", "config_options")),
    MinimizeRule("acp.model_identity", "inbound", ("alias_model_catalog",), ("**", "models"), providers=_ALL_ACP,
                 reason="current model id/name may name a private endpoint; consistent alias"),
)


# Outbound frames an adapter may legitimately send a varying number of times, depending only on
# thread timing. When a recording contains such a frame, the pattern goes into the header's
# `ignore_outbound`: the recorded occurrence is still expected, extra copies are tolerated.
REDUNDANT_OUTBOUND: Dict[str, Tuple[Dict[str, Any], ...]] = {
    # codex_adapter: Stop calls `interrupt_turn`, and the run_turn poll loop (0.5 s tick) re-sends
    # `turn/interrupt` from a daemon thread whenever it observes the stop before `turn/completed`.
    "codex": ({"method": "turn/interrupt"},),
}


def tolerate_redundant_outbound(header: Dict[str, Any], entries: Sequence[Mapping[str, Any]],
                                provider: str) -> None:
    patterns = list(header.get("ignore_outbound") or [])
    for pattern in REDUNDANT_OUTBOUND.get(provider, ()):
        recorded = any(e.get("type") == "expect_outbound" and isinstance(e.get("frame"), dict)
                       and all(e["frame"].get(k) == v for k, v in pattern.items()) for e in entries)
        if recorded and pattern not in patterns:
            patterns.append(dict(pattern))
    if patterns:
        header["ignore_outbound"] = patterns


class _MinimizeContext:
    def __init__(self) -> None:
        self._aliases: Dict[str, Dict[str, str]] = {}
        self.applied: Counter = Counter()

    def alias(self, category: str, raw: str) -> str:
        table = self._aliases.setdefault(category, {})
        if raw not in table:
            table[raw] = f"{category}-{len(table) + 1}"
        return table[raw]


def _rate_limits(value: Any) -> Any:
    if isinstance(value, dict):
        out = {}
        for key, sub in value.items():
            if key in ("usedPercent", "used_percent") and isinstance(sub, (int, float)):
                out[key] = SYNTHETIC_RATE_PERCENT
            elif key in ("resetsAt", "resets_at") and isinstance(sub, (int, float)):
                out[key] = SYNTHETIC_RESETS_AT
            elif key == "balance" and sub is not None:
                out[key] = "0" if isinstance(sub, str) else 0
            elif key in ("planType", "plan_type") and sub is not None:
                out[key] = SYNTHETIC_PLAN
            else:
                out[key] = _rate_limits(sub)
        return out
    if isinstance(value, list):
        return [_rate_limits(v) for v in value]
    return value


def _empty_like(value: Any) -> Any:
    if isinstance(value, list):
        return []
    if isinstance(value, dict):
        return {}
    if isinstance(value, str):
        return ""
    return value


def _match_type(value: Any) -> Any:
    for typ, name in ((list, "array"), (dict, "object"), (str, "string"), (bool, "boolean")):
        if isinstance(value, typ):
            return {"$type": name}
    return value if value is None else {"$any": True}


def _synthetic_commands(value: Any) -> Any:
    if not isinstance(value, list) or not value:
        return value
    out = [dict(SYNTHETIC_COMMAND)]
    if any(isinstance(item, dict) and item.get("input") is not None for item in value):
        out.append(copy.deepcopy(SYNTHETIC_COMMAND_WITH_INPUT))
    return out


def _keep_current_options(value: Any) -> Any:
    if not isinstance(value, list):
        return value
    out = []
    for option in value:
        if isinstance(option, dict) and isinstance(option.get("options"), list) and (
                option.get("category") in ("model", "mode") or option.get("id") in ("model", "mode")):
            current = option.get("currentValue", option.get("current_value"))
            option = dict(option)
            option["options"] = [o for o in option["options"] if isinstance(o, dict) and o.get("value") == current]
        out.append(option)
    return out


def _keep_current(value: Any, list_keys: Tuple[str, ...], current_keys: Tuple[str, ...],
                  id_keys: Tuple[str, ...]) -> Any:
    if not isinstance(value, dict):
        return value
    current = next((value[k] for k in current_keys if k in value), None)
    out = dict(value)
    for key in list_keys:
        if isinstance(out.get(key), list):
            out[key] = [item for item in out[key]
                        if isinstance(item, dict) and any(item.get(i) == current for i in id_keys)]
    return out


SYNTHETIC_MODEL_DESCRIPTION = "model description removed by the replay recorder (environment-specific)"


def _is_model_option(option: Any) -> bool:
    return isinstance(option, dict) and (option.get("category") == "model" or option.get("id") == "model")


def _alias_model_options(value: Any, ctx: "_MinimizeContext") -> Any:
    """Alias the model option's values/names consistently; other options (mode, thought level) stay."""
    if not isinstance(value, list):
        return value
    out = []
    for option in value:
        if _is_model_option(option):
            option = dict(option)
            for key in ("currentValue", "current_value"):
                if isinstance(option.get(key), str):
                    option[key] = ctx.alias("model", option[key])
            entries = []
            for entry in option.get("options") or []:
                if isinstance(entry, dict):
                    entry = dict(entry)
                    raw = entry.get("value")
                    if isinstance(raw, str):
                        entry["value"] = ctx.alias("model", raw)
                        if isinstance(entry.get("name"), str):
                            entry["name"] = entry["value"]
                    if isinstance(entry.get("description"), str):
                        entry["description"] = SYNTHETIC_MODEL_DESCRIPTION
                entries.append(entry)
            if "options" in option:
                option["options"] = entries
        out.append(option)
    return out


def _alias_model_catalog(value: Any, ctx: "_MinimizeContext") -> Any:
    """Alias `models.currentModelId` and the (already reduced) available model entries consistently."""
    if not isinstance(value, dict):
        return value
    out = dict(value)
    for key in ("currentModelId", "current_model_id"):
        if isinstance(out.get(key), str):
            out[key] = ctx.alias("model", out[key])
    for list_key in ("availableModels", "available_models"):
        if isinstance(out.get(list_key), list):
            items = []
            for item in out[list_key]:
                if isinstance(item, dict):
                    item = dict(item)
                    for id_key in ("modelId", "model_id"):
                        if isinstance(item.get(id_key), str):
                            item[id_key] = ctx.alias("model", item[id_key])
                            if isinstance(item.get("name"), str):
                                item["name"] = item[id_key]
                    if isinstance(item.get("description"), str):
                        item["description"] = SYNTHETIC_MODEL_DESCRIPTION
                items.append(item)
            out[list_key] = items
    return out


def _synthetic_tier(value: Any) -> Any:
    if not isinstance(value, dict):
        return value
    return {key: SYNTHETIC_TIER.get(key, "" if isinstance(sub, str) else sub) for key, sub in value.items()}


_ACTIONS: Dict[str, Callable[..., Any]] = {
    "const": lambda value, ctx, constant: copy.deepcopy(constant),
    "text": lambda value, ctx, text: text if isinstance(value, str) else value,
    "text_matching": lambda value, ctx, pattern, text: (
        text if isinstance(value, str) and re.search(pattern, value) else value),
    "empty_like": lambda value, ctx: _empty_like(value),
    "match_type": lambda value, ctx: _match_type(value),
    "alias": lambda value, ctx, category: ctx.alias(category, value) if isinstance(value, str) else value,
    "rate_limits": lambda value, ctx: _rate_limits(value),
    "synthetic_commands": lambda value, ctx: _synthetic_commands(value),
    "keep_current_options": lambda value, ctx: _keep_current_options(value),
    "keep_current_models": lambda value, ctx: _keep_current(
        value, ("availableModels", "available_models"), ("currentModelId", "current_model_id"),
        ("modelId", "model_id")),
    "keep_current_modes": lambda value, ctx: _keep_current(
        value, ("availableModes", "available_modes"), ("currentModeId", "current_mode_id"), ("id",)),
    "synthetic_tier": lambda value, ctx: _synthetic_tier(value),
    "alias_model_options": lambda value, ctx: _alias_model_options(value, ctx),
    "alias_model_catalog": lambda value, ctx: _alias_model_catalog(value, ctx),
}


def _apply_path(node: Any, path: Tuple[str, ...], fn: Callable[[Any], Any]) -> Any:
    if not path:
        return fn(node)
    head, rest = path[0], path[1:]
    if head == "**":
        key, tail = rest[0], rest[1:]

        def _visit(sub: Any) -> Any:
            if isinstance(sub, dict):
                return {k: (_apply_path(v, tail, fn) if k == key else _visit(v)) for k, v in sub.items()}
            if isinstance(sub, list):
                return [_visit(v) for v in sub]
            return sub

        return _visit(node)
    if head == "*":
        if isinstance(node, list):
            return [_apply_path(v, rest, fn) for v in node]
        if isinstance(node, dict):
            return {k: _apply_path(v, rest, fn) for k, v in node.items()}
        return node
    if isinstance(node, dict) and head in node:
        node = dict(node)
        node[head] = _apply_path(node[head], rest, fn)
    return node


def _selected(rule: MinimizeRule, frame: Any, request_methods: Mapping[str, str]) -> bool:
    if not rule.on:
        return True
    if not isinstance(frame, dict):
        return False
    for sel in rule.on:
        kind, _, name = sel.partition(":")
        if kind == "method" and frame.get("method") == name:
            return True
        if kind == "event" and name in (frame.get("event"), frame.get("type")):
            return True
        if kind == "response" and "method" not in frame:
            rid = frame.get("id")
            if isinstance(rid, dict) and request_methods.get(str(rid.get("$ref"))) == name:
                return True
    return False


def _run_rule(rule: MinimizeRule, value: Any, ctx: _MinimizeContext) -> Any:
    name, args = rule.action[0], rule.action[1:]

    def _fn(sub: Any) -> Any:
        new = _ACTIONS[name](sub, ctx, *args)
        if new != sub:
            ctx.applied[rule.rule_id] += 1
        return new

    return _apply_path(value, rule.path, _fn)


def _rules_for(direction: str, provider: str, rules: Sequence[MinimizeRule]) -> List[MinimizeRule]:
    return [r for r in rules if r.direction == direction and (not r.providers or provider in r.providers)]


def minimize_transcript(header: Mapping[str, Any], entries: Sequence[Mapping[str, Any]], *, provider: str,
                        rules: Sequence[MinimizeRule] = MINIMIZE_RULES
                        ) -> Tuple[Dict[str, Any], List[Dict[str, Any]], Dict[str, int]]:
    """Apply `rules` to a scrubbed transcript; returns (header, entries, applied rule counts)."""
    ctx = _MinimizeContext()
    out_header = copy.deepcopy(dict(header))
    argv = out_header.get("argv")
    if isinstance(argv, list):  # first, so aliases are numbered in order of appearance
        for rule in _rules_for("argv", provider, rules):
            pattern, category = re.compile(rule.action[1]), rule.action[2]

            def _sub(m: "re.Match[str]", _category: str = category) -> str:
                return f"{m.group(1)}{ctx.alias(_category, m.group(2))}{m.group(3)}"

            new_argv = [pattern.sub(_sub, a) for a in argv]
            ctx.applied[rule.rule_id] += sum(1 for a, b in zip(argv, new_argv) if a != b)
            argv = new_argv
        out_header["argv"] = argv
    request_methods: Dict[str, str] = {}
    out_entries: List[Dict[str, Any]] = []
    inbound_rules = _rules_for("inbound", provider, rules)
    outbound_rules = _rules_for("outbound", provider, rules)
    stderr_rules = _rules_for("stderr", provider, rules)
    for raw_entry in entries:
        entry = copy.deepcopy(dict(raw_entry))
        frame = entry.get("frame")
        if entry["type"] == "expect_outbound" and isinstance(frame, dict):
            rid = frame.get("id")
            if isinstance(rid, dict) and "$capture" in rid and isinstance(frame.get("method"), str):
                request_methods[str(rid["$capture"])] = frame["method"]
            for rule in outbound_rules:
                if _selected(rule, frame, request_methods):
                    frame = _run_rule(rule, frame, ctx)
            entry["frame"] = frame
        elif entry["type"] == "emit_inbound" and "frame" in entry:
            for rule in inbound_rules:
                if _selected(rule, frame, request_methods):
                    frame = _run_rule(rule, frame, ctx)
            entry["frame"] = frame
        elif entry["type"] == "emit_inbound" and entry.get("stream") == "stderr":
            line = entry["raw"]
            for rule in stderr_rules:
                line = _run_rule(rule, line, ctx)
            entry["raw"] = line
        out_entries.append(entry)
    return out_header, out_entries, {k: v for k, v in sorted(ctx.applied.items()) if v}


# --------------------------------------------------------------------------- leak audit

_ABS_PATH_RE = re.compile(
    r"(?<![\w>~.\-])/(?:Users|home|private|var|tmp|Volumes|root|opt|mnt|srv|nix|Library|Applications|System)"
    r"(?=/|$|[\s\"'`),;:\]])"
)
_WIN_PATH_RE = re.compile(r"\b[A-Za-z]:\\(?:Users|Documents and Settings)\\", re.IGNORECASE)
_HOME_SLUG_RE = re.compile(r"-(?:Users|home)-[A-Za-z0-9._]+")
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]*")
_LONG_TOKEN_RE = re.compile(r"[A-Za-z0-9+/_-]{40,}={0,2}")


_TOKEN_SEGMENT_SPLIT_RE = re.compile(r"[/_.\-]")


def _looks_like_token(candidate: str) -> bool:
    """Base64/API-key-like: a separator-free stretch of >= 16 chars mixing upper, lower and digits.

    Hex ids (no upper case), UUIDs and slash/dash separated paths or timestamps do not qualify.
    """
    for segment in _TOKEN_SEGMENT_SPLIT_RE.split(candidate):
        if (len(segment) >= 16 and any(c.isupper() for c in segment) and any(c.islower() for c in segment)
                and any(c.isdigit() for c in segment)):
            return True
    return False


def _excerpt(text: str, start: int, end: int) -> str:
    hit = text[start:end]
    return hit if len(hit) <= 24 else hit[:12] + "..." + hit[-6:]


class LeakAudit:
    """Final check over the serialized transcript; any finding blocks writing."""

    def __init__(self, *, host_names: Optional[Sequence[str]] = None, user_names: Optional[Sequence[str]] = None,
                 deny_terms: Sequence[str] = ()) -> None:
        hosts = default_host_names() if host_names is None else list(host_names)
        self._hosts = sorted({h.lower() for h in hosts if len(h) >= 4 and h.lower() != "localhost"})
        users = default_user_names() if user_names is None else list(user_names)
        self._users = [re.compile(rf"(?<![A-Za-z0-9_]){re.escape(u)}(?![A-Za-z0-9_])") for u in users if len(u) >= 3]
        self._deny = sorted({t.strip().lower() for t in deny_terms if t.strip()})

    def check_string(self, text: str) -> List[str]:
        found: List[str] = []
        for rule, regex in (("absolute-path", _ABS_PATH_RE), ("windows-path", _WIN_PATH_RE),
                            ("home-slug", _HOME_SLUG_RE), ("email", _EMAIL_RE), ("jwt", _JWT_RE)):
            m = regex.search(text)
            if m:
                found.append(f"{rule} {_excerpt(text, m.start(), m.end() + 24)!r}")
        for m in _LONG_TOKEN_RE.finditer(text):
            if _looks_like_token(m.group(0)):
                found.append(f"long-token {_excerpt(text, m.start(), m.end())!r}")
                break
        lowered = text.lower()
        for host in self._hosts:
            if host in lowered:
                found.append("host-name")
        for regex in self._users:
            if regex.search(text):
                found.append("user-name")
        for term in self._deny:
            if term in lowered:
                found.append(f"deny-term #{self._deny.index(term) + 1}")
        if redact_text(text) != text:
            found.append("secret-pattern (redact_text would change it)")
        return found

    def scan_text(self, ndjson: str, source: str = "<transcript>") -> List[str]:
        findings: List[str] = []
        for lineno, line in enumerate(ndjson.splitlines(), 1):
            if not line.strip():
                continue
            for where, text in _iter_strings(json.loads(line), "$"):
                findings.extend(f"{source}:{lineno} {where}: {hit}" for hit in self.check_string(text))
        return findings


def _iter_strings(value: Any, path: str) -> Iterable[Tuple[str, str]]:
    if isinstance(value, str):
        yield path, value
    elif isinstance(value, dict):
        for key, sub in value.items():
            yield f"{path}.{key}<key>", str(key)
            yield from _iter_strings(sub, f"{path}.{key}")
    elif isinstance(value, list):
        for idx, sub in enumerate(value):
            yield from _iter_strings(sub, f"{path}[{idx}]")


def load_deny_terms(path: Optional[str]) -> List[str]:
    if not path:
        return []
    lines = Path(path).expanduser().read_text(encoding="utf-8").splitlines()
    return [ln.strip() for ln in lines if ln.strip() and not ln.lstrip().startswith("#")]


class LeakAuditError(RuntimeError):
    def __init__(self, findings: Sequence[str]) -> None:
        super().__init__(f"leak audit failed with {len(findings)} finding(s)")
        self.findings = list(findings)


def finalize_transcript(header: Mapping[str, Any], entries: Sequence[Mapping[str, Any]], *, provider: str,
                        audit: LeakAudit, source: str, summary: Optional[Mapping[str, Any]] = None,
                        driver: Optional[Mapping[str, Any]] = None) -> Tuple[str, Dict[str, int], List[str]]:
    """Minimize, attach summary/driver metadata, serialize (validated) and audit one transcript."""
    out_header, out_entries, applied = minimize_transcript(header, entries, provider=provider)
    out_header.pop("type", None)
    tolerate_redundant_outbound(out_header, out_entries, provider)
    metadata = dict(out_header.get("metadata") or {})
    # A `--reprocess`ed transcript keeps the counts of its earlier minimization passes.
    prior = metadata.get("minimized") if isinstance(metadata.get("minimized"), dict) else {}
    metadata["minimized"] = {rule: int(prior.get(rule, 0)) + int(applied.get(rule, 0))
                             for rule in sorted(set(prior) | set(applied))}
    if driver is not None:
        metadata["driver"] = dict(driver)
    out_header["metadata"] = metadata
    if summary is not None:
        out_header["summary"] = dict(summary)
    text = dump_transcript(out_header, out_entries)
    return text, applied, audit.scan_text(text, source)


def write_all_or_nothing(outputs: Sequence[Tuple[Path, str, List[str]]]) -> List[Path]:
    """Write every transcript only when no transcript has leak-audit findings."""
    findings = [f for _, _, found in outputs for f in found]
    if findings:
        raise LeakAuditError(findings)
    written = []
    for target, text, _ in outputs:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        written.append(target)
    return written


# --------------------------------------------------------------------------- stream tees


class _ProcessRecording:
    """Ordered event log of one provider process."""

    def __init__(self, argv: List[str], stdin_piped: bool) -> None:
        self.argv = argv
        self.stdin_piped = stdin_piped
        # ("out", text) | ("out_eof", None) | ("in", (stream, line)) | ("signal", name)
        self.events: List[Tuple[str, Any]] = []
        self.returncode: Optional[int] = None
        self._lock = threading.Lock()

    def add(self, kind: str, payload: Any) -> None:
        with self._lock:
            if kind == "signal" and self.events and self.events[-1] == (kind, payload):
                return  # terminate_tree's fallback calls proc.send_signal: one signal, two hooks
            self.events.append((kind, payload))


def _as_text(data: Any) -> str:
    if isinstance(data, (bytes, bytearray, memoryview)):
        return bytes(data).decode("utf-8", errors="replace")
    return str(data)


def _signal_name(sig: Any) -> str:
    try:
        return signal.Signals(int(sig)).name
    except (TypeError, ValueError):
        return "SIGTERM"


class TeeWriter:
    """Wraps the child's stdin; records everything the adapter writes."""

    def __init__(self, inner: Any, rec: _ProcessRecording) -> None:
        self._inner = inner
        self._rec = rec
        self._closed_recorded = False

    # Record BEFORE forwarding: once the bytes (or EOF) reach the child, its reply can be read and
    # recorded by the adapter's reader thread; recording afterwards could order the reply first.
    def write(self, data: Any) -> Any:
        self._rec.add("out", _as_text(data))
        return self._inner.write(data)

    def close(self) -> None:
        if not self._closed_recorded:
            self._closed_recorded = True
            self._rec.add("out_eof", None)
        self._inner.close()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


class TeeReader:
    """Wraps the child's stdout/stderr; records every line the adapter reads."""

    def __init__(self, inner: Any, rec: _ProcessRecording, stream: str) -> None:
        self._inner = inner
        self._rec = rec
        self._stream = stream
        self._partial = ""

    def _note(self, data: Any) -> None:
        text = self._partial + _as_text(data)
        lines = text.split("\n")
        self._partial = lines.pop()
        for line in lines:
            self._rec.add("in", (self._stream, line.rstrip("\r")))

    def _note_eof(self) -> None:
        if self._partial:
            self._rec.add("in", (self._stream, self._partial.rstrip("\r")))
            self._partial = ""

    def readline(self, *args: Any) -> Any:
        line = self._inner.readline(*args)
        if line:
            self._note(line)
        else:
            self._note_eof()
        return line

    def read(self, *args: Any) -> Any:
        data = self._inner.read(*args)
        if data:
            self._note(data)
        else:
            self._note_eof()
        return data

    def __iter__(self) -> "TeeReader":
        return self

    def __next__(self) -> Any:
        line = self.readline()
        if not line:
            raise StopIteration
        return line

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


class RecordingSubprocessModule(types.ModuleType):
    """Stand-in for `subprocess` inside one adapter module; `Popen` spawns and tees the real process."""

    def __init__(self, recorder: "Recorder") -> None:
        super().__init__("subprocess")
        self._recorder = recorder
        self.Popen = recorder.popen

    def __getattr__(self, name: str) -> Any:
        return getattr(_REAL_SUBPROCESS, name)


# --------------------------------------------------------------------------- recorder


class Recorder:
    def __init__(self, *, provider: str, scenario: str, workspace: Optional[str], home: Optional[str] = None,
                 binaries: Sequence[str] = (), cli_version: str = "unknown",
                 popen_impl: Optional[Callable[..., Any]] = None, scrub_terms: Sequence[str] = ()) -> None:
        self.provider = provider
        self.scenario = scenario
        self.cli_version = cli_version
        self.scrub = Scrubber(workspace=workspace, home=home if home is not None else str(Path.home()),
                              binaries=binaries, extra_terms=scrub_terms)
        self._popen_impl = popen_impl or _REAL_SUBPROCESS.Popen
        self.recordings: List[_ProcessRecording] = []
        self.processes: List[Any] = []
        self._lock = threading.Lock()

    def popen(self, args: Any, *pargs: Any, **kwargs: Any) -> Any:
        proc = self._popen_impl(args, *pargs, **kwargs)
        argv = [str(a) for a in (args if isinstance(args, (list, tuple)) else [args])]
        rec = _ProcessRecording(argv, stdin_piped=kwargs.get("stdin") == _REAL_SUBPROCESS.PIPE)
        if proc.stdin is not None:
            proc.stdin = TeeWriter(proc.stdin, rec)
        if proc.stdout is not None:
            proc.stdout = TeeReader(proc.stdout, rec, "stdout")
        if proc.stderr is not None:
            proc.stderr = TeeReader(proc.stderr, rec, "stderr")
        real_send = proc.send_signal

        def _send_signal(sig: Any, _real: Callable[[Any], Any] = real_send, _rec: _ProcessRecording = rec) -> Any:
            if proc.poll() is None:
                _rec.add("signal", _signal_name(sig))
            return _real(sig)

        # `Popen.terminate()`/`kill()` call `self.send_signal`, so the instance override sees them too.
        proc.send_signal = _send_signal
        with self._lock:
            self.recordings.append(rec)
            self.processes.append(proc)
        return proc

    def note_signal(self, proc: Any, name: str) -> None:
        with self._lock:
            pairs = list(zip(self.processes, self.recordings))
        for known, rec in pairs:
            if known is proc and proc.poll() is None:
                rec.add("signal", name)

    def install(self, module: types.ModuleType) -> None:
        module.subprocess = RecordingSubprocessModule(self)  # type: ignore[attr-defined]
        for target in (module, *(importlib.import_module(name) for name in SIGNAL_MODULES)):
            real_terminate_tree = getattr(target, "terminate_tree", None)
            if not callable(real_terminate_tree):
                continue
            # terminate_tree signals the process GROUP via os.killpg, which bypasses the Popen object: without
            # this hook a Stop the CLI survives (it prints its interrupted result) is lost from the transcript.
            def _terminate_tree(proc: Any, *args: Any, _real: Callable[..., Any] = real_terminate_tree,
                                **kwargs: Any) -> Any:
                self.note_signal(proc, "SIGTERM")
                return _real(proc, *args, **kwargs)

            target.terminate_tree = _terminate_tree  # type: ignore[attr-defined]

    def wait_all(self, timeout: float = 30.0) -> None:
        for proc, rec in zip(self.processes, self.recordings):
            try:
                rec.returncode = proc.wait(timeout=timeout)
            except _REAL_SUBPROCESS.TimeoutExpired:
                proc.kill()
                rec.returncode = proc.wait(timeout=5)

    # ------------------------------------------------------------------ transcript building
    def build(self, rec: _ProcessRecording) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
        out_text = "".join(p for k, p in rec.events if k == "out")
        if not rec.stdin_piped:
            framing = "none"
        else:
            lines = [ln for ln in out_text.split("\n") if ln.strip()]
            framing = "lines" if out_text.endswith("\n") and all(_is_json(ln) for ln in lines) else "eof"
            if not out_text:
                framing = "lines"
        last_in = max((i for i, (k, _) in enumerate(rec.events) if k == "in"), default=-1)
        entries: List[Dict[str, Any]] = []
        captured: Dict[str, str] = {}
        inbound_ids: set = set()
        out_buf = ""
        eof_payload: List[str] = []
        for idx, (kind, payload) in enumerate(rec.events):
            if kind == "out":
                if framing == "eof":
                    eof_payload.append(payload)
                    continue
                out_buf += payload
                while "\n" in out_buf:
                    line, out_buf = out_buf.split("\n", 1)
                    if line.strip():
                        entries.append(self._outbound(line, captured, inbound_ids))
            elif kind == "out_eof":
                if framing == "eof":
                    entries.append({"type": "expect_outbound", "raw": self.scrub.text("".join(eof_payload))})
                elif out_buf.strip():
                    entries.append(self._outbound(out_buf, captured, inbound_ids))
                out_buf = ""
                entries.append({"type": "expect_outbound", "eof": True})
            elif kind == "signal":
                # A signal followed by more output was survived (e.g. a one-shot CLI printing its
                # interrupted result); a final signal is represented by runtime_exit below.
                if idx < last_in:
                    entries.append({"type": "expect_signal", "signal": payload})
            else:
                stream, line = payload
                if line.strip():
                    entries.append(self._inbound(stream, line, captured, inbound_ids))
        rc = rec.returncode if rec.returncode is not None else 0
        if framing == "lines" and entries and entries[-1] == {"type": "expect_outbound", "eof": True}:
            # Warm JSON-RPC servers end when Concile closes stdin; Concile then also signals the tree,
            # so EOF and SIGTERM race. `stdin_eof` accepts either, exactly like the real process.
            entries.pop()
            entries.append({"type": "runtime_exit", "trigger": "stdin_eof", "code": max(0, int(rc))})
        elif rc < 0:
            entries.append({"type": "runtime_exit", "trigger": "signal", "signal": _signal_name(-rc)})
        else:
            entries.append({"type": "runtime_exit", "trigger": "self", "code": int(rc)})
        argv = list(rec.argv)
        if argv:
            argv[0] = f"<bin>/{Path(argv[0]).name}"
        header = {
            "provider": self.provider,
            "protocol": PROTOCOL_BY_PROVIDER.get(self.provider, "stream-json"),
            "scenario": self.scenario,
            "version": self.scrub.text(self.cli_version) or "unknown",
            "argv": [self.scrub.text(a) for a in argv],
            "stdin_framing": framing,
            "metadata": {"recorded_by": "scripts/record_replay.py",
                         "recorded_at": time.strftime("%Y-%m-%d", time.gmtime())},
        }
        return header, entries

    def _outbound(self, line: str, captured: Dict[str, str], inbound_ids: set) -> Dict[str, Any]:
        try:
            frame = json.loads(line)
        except json.JSONDecodeError:
            return {"type": "expect_outbound", "raw": self.scrub.text(line)}
        frame = self.scrub.value(frame)
        if isinstance(frame, dict):
            if "id" in frame and frame["id"] is not None:
                key = json.dumps(frame["id"], sort_keys=True)
                if key not in inbound_ids and key not in captured:
                    name = f"req_{len(captured) + 1}"
                    captured[key] = name
                    frame["id"] = {"$capture": name}
            params = frame.get("params")
            info = params.get("clientInfo") if isinstance(params, dict) else None
            if isinstance(info, dict) and "version" in info:
                info["version"] = {"$type": "string"}
        return {"type": "expect_outbound", "frame": frame}

    def _inbound(self, stream: str, line: str, captured: Dict[str, str], inbound_ids: set) -> Dict[str, Any]:
        entry: Dict[str, Any] = {"type": "emit_inbound"}
        if stream == "stderr":
            entry["stream"] = "stderr"
            entry["raw"] = self.scrub.text(line)
            return entry
        try:
            frame = json.loads(line)
        except json.JSONDecodeError:
            entry["raw"] = self.scrub.text(line)
            return entry
        frame = self.scrub.value(frame)
        if isinstance(frame, dict) and frame.get("id") is not None:
            key = json.dumps(frame["id"], sort_keys=True)
            if key in captured and "method" not in frame:
                frame["id"] = {"$ref": captured[key]}
            else:
                inbound_ids.add(key)
        entry["frame"] = frame
        return entry

    def write(self, out: Path, *, summary: Optional[Mapping[str, Any]] = None,
              driver: Optional[Mapping[str, Any]] = None, audit: Optional[LeakAudit] = None) -> List[Path]:
        """Minimize + audit every process transcript; write all of them or none (LeakAuditError).

        `summary`/`driver` (scenario outcome and inputs) are stored in the first process' transcript.
        """
        audit = audit if audit is not None else LeakAudit()
        outputs: List[Tuple[Path, str, List[str]]] = []
        for idx, rec in enumerate(self.recordings):
            header, entries = self.build(rec)
            target = out if idx == 0 else out.with_name(f"{out.stem}-{idx + 1}{out.suffix}")
            text, _, findings = finalize_transcript(
                header, entries, provider=self.provider, audit=audit, source=str(target),
                summary=self.scrub.value(dict(summary)) if idx == 0 and summary is not None else None,
                driver=self.scrub.value(dict(driver)) if idx == 0 and driver is not None else None)
            outputs.append((target, text, findings))
        return write_all_or_nothing(outputs)


def _is_json(text: str) -> bool:
    try:
        json.loads(text)
        return True
    except json.JSONDecodeError:
        return False


# --------------------------------------------------------------------------- reprocessing


def read_summary_log(path: Path) -> Dict[str, Any]:
    """Return the ``summary`` object from the recorder's JSON stdout line saved in `path`."""
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict) and isinstance(obj.get("summary"), dict):
            return dict(obj["summary"])
    raise ValueError(f"{path}: no recorder output line with a 'summary' object")


def reprocess(in_path: Path, *, summary: Mapping[str, Any], driver: Mapping[str, Any], audit: LeakAudit,
              out_source: str, scrub_terms: Sequence[str] = (),
              expect_signal_after: Optional[int] = None) -> Tuple[str, Dict[str, int], List[str]]:
    """Re-scrub, minimize and audit an existing transcript (no provider is run).

    `expect_signal_after` (1-based entry number) inserts an ``expect_signal`` entry for recordings
    made before the recorder captured signals (a cancelled one-shot CLI that survived SIGTERM).
    """
    tr = load_transcript(in_path)
    scrub = Scrubber(workspace=None, home=str(Path.home()), extra_terms=scrub_terms)
    header = scrub.value(dict(tr.header))
    entries = [scrub.value(e) for e in tr.entries]
    if expect_signal_after is not None:
        if not 1 <= expect_signal_after < len(entries):
            raise ValueError(f"--expect-signal-after must be within 1..{len(entries) - 1}")
        entries.insert(expect_signal_after, {
            "type": "expect_signal", "signal": "SIGTERM",
            "note": "inserted by --reprocess: the recorder did not capture this Stop signal"})
    return finalize_transcript(header, entries, provider=str(header["provider"]), audit=audit,
                               source=out_source, summary=scrub.value(dict(summary)), driver=scrub.value(dict(driver)))


# --------------------------------------------------------------------------- provider drivers


BINARY_BY_PROVIDER = {"opencode": "opencode", "hermes_acp": "hermes", "agy_acp": "agy", "agy": "agy",
                      "hermes": "hermes", "codex": "codex", "pi": "pi", "claude": "claude"}


def _resolve_bin(provider: str, explicit: Optional[str]) -> Optional[str]:
    if explicit:
        return explicit
    name = BINARY_BY_PROVIDER.get(provider)
    return shutil.which(name) if name else None


def probe_version(binary: Optional[str]) -> str:
    if not binary:
        return "unknown"
    try:
        res = _REAL_SUBPROCESS.run([binary, "--version"], capture_output=True, text=True, timeout=15,
                                   stdin=_REAL_SUBPROCESS.DEVNULL)
        line = (res.stdout or res.stderr or "").strip().splitlines()
        return line[0][:120] if line else "unknown"
    except (OSError, _REAL_SUBPROCESS.TimeoutExpired):
        return "unknown"


def build_adapter(provider: str, binary: Optional[str], *, data_dir: Optional[Path] = None) -> Any:
    """The adapter exactly as Concile builds it for `provider` (`data_dir`: AGY lean profile root)."""
    if provider == "codex":
        from concile.codex_adapter import CodexAdapter
        return CodexAdapter(codex_bin=binary, approval_bridge_enabled=False)
    if provider == "pi":
        from concile.pi_adapter import PiAdapter
        return PiAdapter(pi_bin=binary)
    if provider == "claude":
        from concile.claude_adapter import ClaudeCodeAdapter
        return ClaudeCodeAdapter(claude_bin=binary)
    if provider == "agy":
        from concile.agy_adapter import AgyAdapter
        return AgyAdapter(agy_bin=binary)
    if provider == "agy_acp":
        from concile.agy_adapter import AgyAdapter
        if data_dir is None:
            raise ValueError("agy_acp needs a throwaway data_dir for the lean GEMINI_HOME profile")
        return AgyAdapter(agy_bin=binary, prefer_acp=True, data_dir=data_dir)
    if provider == "hermes":
        from concile.hermes_adapter import HermesAdapter
        return HermesAdapter(hermes_bin=binary)
    from concile.providers.acp.adapter import AcpAdapter
    return AcpAdapter(provider, command=[binary, *_acp_args(provider)] if binary else None)


def _acp_args(provider: str) -> List[str]:
    from concile.providers.acp.flavors import flavor_for_adapter_id
    from concile.providers.drivers import ACP_FLAVORS
    return list(flavor_for_adapter_id(ACP_FLAVORS, provider).command)[1:]


def driver_params(scenario: str, *, prompt: Optional[str] = None, model: Optional[str] = None,
                  access_mode: str = DEFAULT_ACCESS_MODE, steer_text: str = STEER_TEXT,
                  provider_options: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """Scenario driver inputs stored in ``metadata.driver`` so a replay calls `run_scenario` identically.

    ``provider_options`` are extra provider-specific ``run_turn`` keyword arguments (e.g. Hermes
    ``hermes_provider``); recordings made before they existed carry none.
    """
    return {"prompt": prompt or SCENARIO_PROMPTS.get(scenario) or SCENARIO_PROMPTS["simple_turn"],
            "model": model, "access_mode": access_mode, "steer_text": steer_text,
            "provider_options": dict(provider_options or {})}


def _provider_options(args: argparse.Namespace) -> Dict[str, str]:
    """Provider-specific `run_turn` options from the CLI (only for the provider they belong to)."""
    if getattr(args, "hermes_provider", None) and getattr(args, "provider", None) == "hermes":
        return {"hermes_provider": str(args.hermes_provider)}
    return {}


def run_scenario(adapter: Any, provider: str, scenario: str, *, prompt: str, workspace: str, model: Optional[str],
                 access_mode: str, timeout: int, steer_text: str,
                 settle: Optional[Callable[[], None]] = None,
                 provider_options: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """Drive one turn (plus cancel/steer) through the adapter and close it; returns the summary.

    `settle` runs after the turn and before `adapter.close()`: the live recorder lingers there for
    post-settlement provider output, the replay test waits for the transcript's last inbound frame.
    Raises `ScenarioError` when the scenario action cannot be performed.
    """
    run_key = f"room_record:{provider}"
    first_delta = threading.Event()
    turn_ids: Dict[str, str] = {}
    cancel_flag = threading.Event()

    def on_delta(full: str, _chunk: str) -> None:
        if full:
            first_delta.set()

    def on_turn_started(thread_id: str, turn_id: str) -> None:
        turn_ids.update(thread_id=thread_id, turn_id=turn_id)

    kwargs: Dict[str, Any] = dict(workspace_path=workspace, timeout=timeout, idle_timeout=timeout, on_delta=on_delta)
    if model:
        kwargs["model"] = model
    kwargs.update(provider_options or {})
    if provider == "codex":
        kwargs.update(room_id="room_record", seat_handle="codex", run_id="run_record", access_mode=access_mode,
                      on_turn_started=on_turn_started, cancellation_requested=cancel_flag.is_set)
    else:
        kwargs.update(run_key=run_key, access_mode=access_mode)
    box: Dict[str, Any] = {}

    # AGY's native ACP transport has its own entry point; `run_turn` would be the stream-json path.
    turn_fn = adapter.run_acp_turn if provider == "agy_acp" else adapter.run_turn

    def _turn() -> None:
        try:
            box["result"] = turn_fn(prompt, **kwargs)
        except Exception as exc:  # noqa: BLE001 - recorded sessions may legitimately end in cancel/errors
            box["error"] = f"{type(exc).__name__}: {redact_text(str(exc))[:300]}"

    worker = threading.Thread(target=_turn, daemon=True, name=f"record-replay-turn-{provider}")
    worker.start()
    try:
        if scenario in ("cancel_during_streaming", "steer"):
            if not first_delta.wait(timeout):
                raise ScenarioError("no streamed delta arrived; cannot perform the scenario action")
            if scenario == "cancel_during_streaming":
                # Explicit Stop first, then the polled flag (codex): the Stop's own `turn/interrupt`
                # is always the first one on the wire; the poll loop's re-send is tolerated
                # (see REDUNDANT_OUTBOUND).
                box["action"] = bool(adapter.cancel(run_key))
                cancel_flag.set()
            elif provider == "codex":
                box["action"] = adapter.steer_turn(room_id="room_record", text=steer_text, seat_handle="codex",
                                                   run_id="run_record").get("ok")
            else:
                box["action"] = adapter.steer_turn(steer_text, run_key=run_key).get("ok")
        worker.join(timeout + 30)
        if worker.is_alive():
            box.setdefault("error", f"turn did not finish within {timeout + 30}s")
        elif settle is not None:
            settle()
    finally:
        close = getattr(adapter, "close", None)
        if callable(close):
            close()
    result = box.get("result")
    if provider == "agy_acp" and isinstance(result, dict) and result.get("transport") != "agy_acp_stdio":
        # run_acp_turn falls back to stream-json when `agy acp` fails to start; that run is neither
        # native ACP nor recorded (it spawns from agy_adapter), so the scenario failed.
        return {"ok": False, "error": f"native ACP fell back to transport {result.get('transport')!r}",
                "action": box.get("action")}
    return {"ok": "result" in box, "error": box.get("error", ""), "action": box.get("action")}


# --------------------------------------------------------------------------- CLI


def _print_findings(findings: Sequence[str]) -> None:
    print(f"LEAK AUDIT FAILED ({len(findings)} finding(s)); nothing was written:", file=sys.stderr)
    for finding in findings[:200]:
        print(f"  - {finding}", file=sys.stderr)


def _main_reprocess(args: argparse.Namespace, audit: LeakAudit) -> int:
    in_path = Path(args.reprocess)
    out_path = Path(args.out)
    try:
        header = load_transcript(in_path).header
        scenario = str(header["scenario"])
        summary_log = Path(args.summary_log) if args.summary_log else in_path.with_suffix(".log")
        summary = read_summary_log(summary_log)
        driver = driver_params(scenario, prompt=args.prompt, model=args.model, access_mode=args.access_mode,
                               steer_text=args.steer_text, provider_options=_provider_options(args))
        text, applied, findings = reprocess(in_path, summary=summary, driver=driver, audit=audit,
                                            out_source=str(out_path), scrub_terms=args.scrub,
                                            expect_signal_after=args.expect_signal_after)
        write_all_or_nothing([(out_path, text, findings)])
    except LeakAuditError as exc:
        _print_findings(exc.findings)
        return EXIT_LEAK_AUDIT
    except (OSError, ValueError, TranscriptError) as exc:
        print(f"reprocess failed: {exc}", file=sys.stderr)
        return 2
    print(json.dumps({"summary": summary, "minimized": applied, "written": [str(out_path)]}, ensure_ascii=False))
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--provider", choices=PROVIDERS)
    parser.add_argument("--scenario")
    parser.add_argument("--workspace", help="throwaway workspace directory (created if missing)")
    parser.add_argument("--out", required=True, help="output .ndjson path (extra processes get -2, -3 suffixes)")
    parser.add_argument("--reprocess", metavar="IN",
                        help="minimize + audit an existing transcript instead of recording (no provider runs)")
    parser.add_argument("--summary-log", metavar="LOG",
                        help="--reprocess: recorder output holding the summary JSON line (default: IN with .log)")
    parser.add_argument("--expect-signal-after", type=int, metavar="N",
                        help="--reprocess: insert expect_signal after entry N (legacy recording of a cancelled "
                             "one-shot CLI that survived SIGTERM)")
    parser.add_argument("--deny-file", metavar="FILE",
                        help="terms (one per line, # comments) that must not appear in the output")
    parser.add_argument("--prompt", default=None, help="prompt text (defaults per scenario)")
    parser.add_argument("--bin", default=None, help="provider binary (default: PATH lookup)")
    parser.add_argument("--model", default=None)
    parser.add_argument("--hermes-provider", default=None,
                        help="hermes: inference provider passed to `hermes chat --provider` (e.g. openai-codex)")
    parser.add_argument("--access-mode", default=DEFAULT_ACCESS_MODE)
    parser.add_argument("--timeout", type=int, default=300)
    parser.add_argument("--linger", type=float, default=None,
                        help="seconds to keep the session open after the turn (default 20 for hermes_continuation)")
    parser.add_argument("--steer-text", default=STEER_TEXT)
    parser.add_argument("--scrub", action="append", default=[], metavar="TERM",
                        help="extra literal to replace with <redacted> (e.g. internal host or provider names); "
                             "repeatable. Host name, temp dirs and home-path slugs are scrubbed automatically")
    args = parser.parse_args(argv)

    try:
        audit = LeakAudit(deny_terms=load_deny_terms(args.deny_file))
    except OSError as exc:
        print(f"cannot read --deny-file: {exc}", file=sys.stderr)
        return 2
    if args.reprocess:
        return _main_reprocess(args, audit)
    if not (args.provider and args.scenario and args.workspace):
        parser.error("--provider, --scenario and --workspace are required unless --reprocess is given")

    workspace = Path(args.workspace).expanduser()
    workspace.mkdir(parents=True, exist_ok=True)
    workspace_str = str(workspace.resolve())
    binary = _resolve_bin(args.provider, args.bin)
    if not binary:
        print(f"provider binary for {args.provider!r} not found", file=sys.stderr)
        return 2
    driver = driver_params(args.scenario, prompt=args.prompt, model=args.model, access_mode=args.access_mode,
                           steer_text=args.steer_text, provider_options=_provider_options(args))
    linger = args.linger if args.linger is not None else (20.0 if args.scenario == "hermes_continuation" else 0.0)

    module = importlib.import_module(MODULE_BY_PROVIDER[args.provider])
    recorder = Recorder(provider=args.provider, scenario=args.scenario, workspace=workspace_str,
                        binaries=[binary], cli_version=probe_version(binary), scrub_terms=args.scrub)
    recorder.install(module)
    # Throwaway Concile data dir (AGY lean GEMINI_HOME); never the user's ~/.concile.
    data_dir = Path(tempfile.mkdtemp(prefix="concile-rec-data-"))
    try:
        adapter = build_adapter(args.provider, binary, data_dir=data_dir)
        try:
            summary = run_scenario(adapter, args.provider, args.scenario, prompt=driver["prompt"],
                                   workspace=workspace_str, model=driver["model"], access_mode=driver["access_mode"],
                                   timeout=args.timeout, steer_text=driver["steer_text"],
                                   settle=(lambda: time.sleep(linger)) if linger > 0 else None,
                                   provider_options=driver["provider_options"])
        except ScenarioError as exc:
            print(f"scenario failed: {exc}", file=sys.stderr)
            return EXIT_SCENARIO_FAILED
        recorder.wait_all()
    finally:
        # The lean profile only holds symlinks into ~/.gemini; rmtree removes links, not targets.
        shutil.rmtree(data_dir, onerror=lambda _fn, path, exc: print(
            f"record_replay: could not remove {path}: {exc[1]}", file=sys.stderr))
    try:
        written = recorder.write(Path(args.out), summary=summary, driver=driver, audit=audit)
    except LeakAuditError as exc:
        _print_findings(exc.findings)
        return EXIT_LEAK_AUDIT
    print(json.dumps({"summary": summary, "written": [str(p) for p in written]}, ensure_ascii=False))
    print("Review the transcript(s) manually before committing.", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
