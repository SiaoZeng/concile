"""Subprocess lifecycle helpers: child environment, isolated process groups, tree termination.

Provider CLIs (`agy`, `claude`, `hermes`, `codex`, `pi`, `opencode`) spawn their own children
(tool commands, subagents, MCP servers). Killing only the direct child leaves orphaned
grandchildren that keep stdout pipes open (blocking our reader loops forever) and leak CPU/RAM.
Every provider process is therefore started in its own session/process group and terminated as
a whole tree.

Child environment (refactoring plan v1.1, §1 and Anhang A.4): host environment MINUS a denylist
(credential variables declared for *other* drivers, internal `CONCILE_*` variables except
`CONCILE_CHILD_SEAT`) PLUS a per-instance overlay. There is deliberately no strict allowlist:
agents run arbitrary tools that rely on the ordinary host environment.

Pure Python 3.9+ standard library.
"""

from __future__ import annotations

import atexit
import errno
import os
import signal
import subprocess
import threading
import time
from typing import Any, Callable, Dict, FrozenSet, List, Mapping, Optional, Sequence, Tuple, Union

from concile.i18n import t
from concile.log import get_logger
from concile.redaction import SessionResumeError

logger = get_logger(__name__)

_IS_POSIX = os.name == "posix"
_MAX_EXTERNAL_ID_LEN = 256


def is_safe_external_id(value: Optional[str]) -> bool:
    """True when a provider-supplied session/conversation id is safe for argv and path joins.

    Rejects ids that a CLI could parse as a flag (leading ``-``), that could escape a directory
    join (path separators, ``..``, NUL) or that contain whitespace/control characters.
    """
    if value is None:
        return False
    s = str(value)
    if not s or len(s) > _MAX_EXTERNAL_ID_LEN or s != s.strip():
        return False
    if s.startswith("-") or s.startswith(".") or ".." in s:
        return False
    if "/" in s or "\\" in s or os.sep in s or (os.altsep and os.altsep in s):
        return False
    return not any(ord(ch) < 0x21 or ord(ch) == 0x7F for ch in s)


def validate_resume_id(value: Optional[str], provider: str, *, locale: Optional[str] = None) -> str:
    """Return the cleaned resume id ('' when empty) or fail closed with `SessionResumeError` (F33)."""
    cleaned = str(value or "").strip()
    if not cleaned:
        return ""
    if not is_safe_external_id(cleaned):
        shown = cleaned[:64].encode("unicode_escape").decode("ascii", "replace")
        raise SessionResumeError(t("error.session_id_invalid", locale, provider=provider, id=repr(shown)))
    return cleaned


CHILD_SEAT_VAR = "CONCILE_CHILD_SEAT"
_INTERNAL_PREFIX = "CONCILE_"

# --------------------------------------------------------------------------- credential table
#
# Environment variable NAMES (never values) through which each driver's CLI authenticates against
# its model provider. Sources (2026-12-06): `strings` of the installed codex 0.171.0, claude-code,
# agy and opencode 2.3.2 binaries; pi-coding-agent 1.6.0 `pi-ai/dist/env-api-keys.js`; hermes-agent
# Python sources. Only model-provider credentials are listed. Generic tool/cloud credentials
# (GH_TOKEN, GITHUB_TOKEN, HF_TOKEN, AWS_ACCESS_KEY_ID/AWS_SECRET_ACCESS_KEY,
# GOOGLE_APPLICATION_CREDENTIALS, search/scraping keys, ...) are intentionally NOT listed: agents
# call tools (gh, aws, gcloud, MCP servers) that need them, and they are not specific to a driver.
#
# Multi-provider drivers (pi, hermes, opencode) can reach almost any model provider, so they are
# treated conservatively: they declare every model-provider key they read. A driver never loses
# a variable it declares itself (see `denied_credential_env`), so these seats keep all keys they
# can use, while single-provider seats (codex, claude, antigravity) only keep their own family.
# The table moves into the provider drivers (`ProviderDriver.credential_env`) in task 3A.

_OPENAI_ENV = frozenset({"OPENAI_API_KEY"})
_CODEX_ENV = frozenset({"CODEX_API_KEY", "CODEX_ACCESS_TOKEN"})
_ANTHROPIC_ENV = frozenset({"ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"})
_CLAUDE_CODE_ENV = frozenset({
    "CLAUDE_CODE_OAUTH_TOKEN",
    "CLAUDE_CODE_OAUTH_REFRESH_TOKEN",
    "ANTHROPIC_FOUNDRY_API_KEY",
    "ANTHROPIC_FOUNDRY_AUTH_TOKEN",
    "AWS_BEARER_TOKEN_BEDROCK",
})
_GOOGLE_ENV = frozenset({
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "GOOGLE_GENERATIVE_AI_API_KEY",
    "GOOGLE_CLOUD_API_KEY",
    "GOOGLE_VERTEX_API_KEY",
})
# Third-party model gateways/providers reachable through the multi-provider drivers.
_GATEWAY_ENV = frozenset({
    "AI_GATEWAY_API_KEY",
    "AWS_BEARER_TOKEN_BEDROCK",
    "AZURE_OPENAI_API_KEY",
    "BASETEN_API_KEY",
    "CEREBRAS_API_KEY",
    "COHERE_API_KEY",
    "DASHSCOPE_API_KEY",
    "DEEPINFRA_API_KEY",
    "DEEPSEEK_API_KEY",
    "FIREWORKS_API_KEY",
    "GLM_API_KEY",
    "GROQ_API_KEY",
    "KIMI_API_KEY",
    "MINIMAX_API_KEY",
    "MISTRAL_API_KEY",
    "MOONSHOT_API_KEY",
    "MOONSHOTAI_API_KEY",
    "NVIDIA_API_KEY",
    "OPENCODE_API_KEY",
    "OPENROUTER_API_KEY",
    "TOGETHER_AI_API_KEY",
    "TOGETHER_API_KEY",
    "XAI_API_KEY",
    "XIAOMI_API_KEY",
    "ZAI_API_KEY",
})
_MULTI_PROVIDER_ENV = _OPENAI_ENV | _ANTHROPIC_ENV | _GOOGLE_ENV | _GATEWAY_ENV

CREDENTIAL_ENV: Mapping[str, FrozenSet[str]] = {
    "codex": _OPENAI_ENV | _CODEX_ENV,
    "claude": _ANTHROPIC_ENV | _CLAUDE_CODE_ENV,
    "antigravity": _GOOGLE_ENV,
    "pi": _MULTI_PROVIDER_ENV | {"ANTHROPIC_OAUTH_TOKEN", "COPILOT_GITHUB_TOKEN"},
    # hermes-agent also reuses Claude Code / Codex logins and its own Nous Portal key.
    "hermes": _MULTI_PROVIDER_ENV | {"ANTHROPIC_TOKEN", "NOUS_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN",
                                     "CODEX_ACCESS_TOKEN"},
    # opencode bundles the Claude Agent SDK, which hands CLAUDE_CODE_OAUTH_TOKEN to `claude`.
    "opencode": _MULTI_PROVIDER_ENV | {"CLAUDE_CODE_OAUTH_TOKEN"},
}

# Provider/adapter ids that run one of the CLIs above.
_DRIVER_ALIASES: Mapping[str, str] = {
    "agy": "antigravity",
    "acp": "antigravity",  # the built-in `acp` seat runs `agy acp --stdio`
    "agy_acp": "antigravity",
    "hermes_acp": "hermes",
}


def canonical_driver(driver: str) -> str:
    """Map a provider/adapter id (`agy_acp`, `hermes_acp`, ...) to its credential-table driver."""
    key = str(driver or "").strip().lower()
    return _DRIVER_ALIASES.get(key, key)


def denied_credential_env(driver: str) -> FrozenSet[str]:
    """Credential variable names a child of `driver` must not inherit.

    Union of every other driver's `credential_env` minus the driver's own declaration (a name
    shared by two drivers, e.g. OPENAI_API_KEY for codex and pi, stays visible to both). An
    unknown driver owns nothing and therefore loses every declared credential.
    """
    own = CREDENTIAL_ENV.get(canonical_driver(driver), frozenset())
    others: set = set()
    for names in CREDENTIAL_ENV.values():
        others.update(names)
    return frozenset(others - own)


def child_seat_env(
    driver: Union[str, Mapping[str, str], None] = None,
    overlay: Optional[Mapping[str, str]] = None,
) -> Dict[str, str]:
    """Build the environment for a provider child process (Anhang A.4).

    1. Start from `os.environ`.
    2. Drop credential variables declared for OTHER drivers (`denied_credential_env`).
    3. Drop every internal `CONCILE_*` variable except `CONCILE_CHILD_SEAT`.
    4. Apply the per-instance `overlay`.
    5. Force `CONCILE_CHILD_SEAT=1` (prevents recursive MCP loops; an overlay cannot clear it).

    Backwards compatibility until the codex/pi/acp adapters pass their driver (task 3A): a call
    without a driver (`child_seat_env()` or the legacy `child_seat_env(extra_env_dict)`) skips
    step 2 but still scrubs `CONCILE_*` and marks the child seat.
    """
    if isinstance(driver, Mapping):
        if overlay is not None:
            raise TypeError("child_seat_env(): pass the overlay either positionally or as `overlay`, not both")
        driver, overlay = None, driver
    env = dict(os.environ)
    if driver is not None:
        for name in denied_credential_env(driver):
            env.pop(name, None)
    for name in [n for n in env if n.startswith(_INTERNAL_PREFIX) and n != CHILD_SEAT_VAR]:
        del env[name]
    if overlay:
        for name, value in overlay.items():
            if not isinstance(name, str) or not isinstance(value, str):
                raise TypeError(f"child_seat_env(): overlay entries must be str -> str (bad entry {name!r})")
            env[name] = value
    env[CHILD_SEAT_VAR] = "1"
    return env


def popen_group_kwargs() -> Dict[str, Any]:
    """Extra `subprocess.Popen` kwargs that isolate the child in its own process group."""
    if _IS_POSIX:
        return {"start_new_session": True}
    flag = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    return {"creationflags": flag} if flag else {}


Runner = Callable[..., "subprocess.CompletedProcess[str]"]


def run_probe(
    argv: Sequence[str],
    *,
    driver: str,
    timeout: float,
    cwd: Optional[str] = None,
    runner: Optional[Runner] = None,
) -> Optional["subprocess.CompletedProcess[str]"]:
    """Run a short, passive CLI probe (`--version`, `models`, `--help`, `auth status`).

    The probe never inherits our stdin (the MCP stdio server owns it), runs in its own session
    and gets the same scrubbed environment as a seat of `driver`. Returns None when the binary
    cannot be started or the probe times out; output is decoded as UTF-8 with replacement.
    `runner` defaults to `subprocess.run`; adapters pass their module-level `subprocess.run` so
    the replay harness (which substitutes an adapter's `subprocess`) keeps intercepting probes.
    """
    run = runner or subprocess.run
    args = [str(a) for a in argv]
    label = os.path.basename(args[0]) if args else "?"
    try:
        return run(
            args,
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=child_seat_env(driver),
            timeout=timeout,
            **popen_group_kwargs(),
        )
    except subprocess.TimeoutExpired:
        logger.warning("Probe `%s %s` timed out after %.1fs", label, " ".join(args[1:2]), float(timeout))
    except (OSError, subprocess.SubprocessError) as exc:
        logger.debug("Probe `%s` could not run: %s", label, type(exc).__name__, exc_info=True)
    return None


# --------------------------------------------------------------------------- tree termination

_SENT = "sent"
_GONE = "gone"  # ESRCH, or only zombies left: nothing in the group can run any more
_DENIED = "denied"  # EPERM with a live member (or unknown members): the group is not ours to signal

_PS_TIMEOUT_S = 2.0


def _group_member_states(pgid: int) -> Optional[List[str]]:
    """`ps` state codes (`S`, `R`, `Z`, ...) of every process in group `pgid`; None if unknown."""
    try:
        out = subprocess.run(["ps", "-A", "-o", "pid=,pgid=,stat="], stdin=subprocess.DEVNULL, capture_output=True,
                             text=True, timeout=_PS_TIMEOUT_S, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        logger.debug("Listing members of process group %d failed: %s", pgid, type(exc).__name__)
        return None
    if out.returncode != 0:
        logger.debug("Listing members of process group %d failed: ps exit %s", pgid, out.returncode)
        return None
    states: List[str] = []
    for line in out.stdout.splitlines():
        fields = line.split()
        if len(fields) >= 3 and fields[1] == str(pgid):
            states.append(fields[2])
    return states


def _classify_eperm(pgid: int) -> str:
    """Disambiguate EPERM from `killpg`.

    `kill(-pgid, sig)` succeeds as soon as ONE member can be signalled, so EPERM means no member
    can: either every remaining member is a zombie (macOS reports EPERM, not ESRCH, for a group
    whose members are all zombies, e.g. a grandchild whose parent never reaped it), or a live
    member belongs to someone else (other uid, setuid helper). Zombies cannot run and are released
    by their parent/launchd, so a zombie-only group counts as gone; a live foreign member (or
    members that cannot be listed) stays denied.
    """
    states = _group_member_states(pgid)
    if states is not None and all(s.startswith("Z") for s in states):
        logger.debug("Process group %d holds only zombie members (%d); treating it as gone", pgid, len(states))
        return _GONE
    return _DENIED


def _killpg(pgid: int, sig: int) -> str:
    """Signal a process group; ESRCH or zombie-only -> `_GONE`, EPERM otherwise -> `_DENIED`."""
    try:
        os.killpg(pgid, sig)
        return _SENT
    except ProcessLookupError:
        return _GONE
    except OSError as exc:
        if exc.errno == errno.ESRCH:
            return _GONE
        if exc.errno == errno.EPERM:
            return _classify_eperm(pgid)
        logger.debug("killpg(%d, %d) failed: %s", pgid, sig, errno.errorcode.get(exc.errno or 0, exc.errno))
        return _DENIED


def _group_state(proc: "subprocess.Popen[Any]", pgid: int) -> str:
    """`_GONE`, `_SENT` (group alive and ours) or `_DENIED` (exists, but not ours to signal).

    Reaps an exited leader first: macOS reports EPERM for a group whose only member is our own
    zombie leader. Once the leader is reaped, the kernel keeps the pgid reserved for as long as any
    member lives, so a remaining group with this id is still ours.
    """
    proc.poll()
    state = _killpg(pgid, 0)
    if state == _GONE and proc.returncode is None:
        # The leader left its group (setpgid) but is still running: it is ours, keep waiting.
        return _SENT
    return state


def _send(proc: "subprocess.Popen[Any]", pgid: Optional[int], sig: int) -> bool:
    if pgid is not None:
        state = _killpg(pgid, sig)
        if state == _SENT:
            return True
        if proc.poll() is not None:
            return False
        if state == _DENIED:
            logger.warning("Process group %d refuses signal %d (EPERM); signalling the leader only", pgid, sig)
    if proc.poll() is not None:
        return False
    try:
        if sig == getattr(signal, "SIGKILL", None):
            proc.kill()
        else:
            proc.terminate()
        return True
    except OSError as exc:
        logger.debug("Signalling provider process failed: %s", type(exc).__name__)
        return False


def remember_process_group(proc: Optional["subprocess.Popen[Any]"]) -> Optional[int]:
    """Record (and return) the child's own process-group id while the leader is still alive.

    Every provider process is spawned with ``popen_group_kwargs()`` (``start_new_session``), so
    its pgid equals its pid. The value is cached on the Popen object so that the group can still
    be reaped after the leader itself has exited (see :func:`terminate_tree`).
    """
    if proc is None or not _IS_POSIX:
        return None
    cached = getattr(proc, "_concile_pgid", None)
    if cached is not None:
        return int(cached) if cached else None
    pgid: Optional[int] = None
    if proc.returncode is None:
        try:
            cand = os.getpgid(proc.pid)
            if cand == proc.pid and cand != os.getpgrp():
                pgid = cand
        except (ProcessLookupError, PermissionError, OSError):
            pgid = None
        try:
            proc._concile_pgid = pgid if pgid is not None else 0  # type: ignore[attr-defined]
        except AttributeError:  # handles with __slots__: the group is simply not remembered
            logger.debug("Cannot remember the process group of %s", type(proc).__name__)
    return pgid


def _orphaned_group_id(proc: "subprocess.Popen[Any]") -> Optional[int]:
    """Process-group id of an already-exited leader (POSIX only), or None."""
    if not _IS_POSIX:
        return None
    cached = getattr(proc, "_concile_pgid", None)
    if cached is not None:
        return int(cached) or None
    # Not observed while alive: provider processes are always spawned with
    # ``start_new_session`` so pgid == pid. POSIX never reuses a pid while a process group with
    # that id still exists, so a live group with this id right after the leader exited is ours.
    if not isinstance(proc, subprocess.Popen):
        return None  # test doubles / foreign handles: never guess a pgid
    try:
        pgid = int(proc.pid)
    except (TypeError, ValueError):
        return None
    if pgid <= 1 or pgid == os.getpgrp():
        return None
    return pgid


def _wait_gone(proc: "subprocess.Popen[Any]", pgid: Optional[int], timeout: float) -> str:
    """Wait until the whole group (or, without a group, the process) is gone."""
    deadline = time.monotonic() + max(0.0, float(timeout))
    if pgid is None:
        try:
            proc.wait(timeout=max(0.01, deadline - time.monotonic()))
            return _GONE
        except subprocess.TimeoutExpired:
            return _SENT
    while True:
        state = _group_state(proc, pgid)
        if state != _SENT:
            return state
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return _SENT
        time.sleep(min(0.02, remaining))


def _log_foreign_group(pgid: Optional[int]) -> None:
    logger.warning("Process group %s is no longer ours (a live member refuses signals, EPERM); skipping SIGKILL",
                   pgid)


def _escalate(proc: "subprocess.Popen[Any]", pgid: Optional[int], grace: float, kill_timeout: float) -> None:
    state = _wait_gone(proc, pgid, grace)
    if state == _DENIED:
        _log_foreign_group(pgid)
        return
    if state == _SENT:
        kill_sig = getattr(signal, "SIGKILL", signal.SIGTERM)
        # Verify the group still exists right before SIGKILL (it may have exited meanwhile).
        if pgid is not None:
            state = _group_state(proc, pgid)
            if state == _DENIED:
                _log_foreign_group(pgid)
                return
            if state == _GONE:
                return
        _send(proc, pgid, kill_sig)
        if _wait_gone(proc, pgid, kill_timeout) == _SENT:
            logger.warning("Provider process %s survived SIGKILL for %.1fs", proc.pid, kill_timeout)
            return
    # Reap the leader so it does not linger as a zombie.
    try:
        proc.wait(timeout=0.5)
    except subprocess.TimeoutExpired:
        logger.debug("Provider process %s not yet reaped", proc.pid)


# Background escalations still pending. Daemon threads die with the interpreter, so whatever is
# left at exit is SIGKILLed synchronously by the atexit hook below.
_pending_lock = threading.Lock()
_pending: Dict[int, Tuple["subprocess.Popen[Any]", Optional[int]]] = {}


def _kill_pending_at_exit() -> None:
    with _pending_lock:
        items: List[Tuple["subprocess.Popen[Any]", Optional[int]]] = list(_pending.values())
        _pending.clear()
    kill_sig = getattr(signal, "SIGKILL", signal.SIGTERM)
    for proc, pgid in items:
        if pgid is not None and _group_state(proc, pgid) != _SENT:
            continue
        _send(proc, pgid, kill_sig)


atexit.register(_kill_pending_at_exit)


def terminate_tree(
    proc: Optional["subprocess.Popen[Any]"],
    *,
    grace: float = 3.0,
    wait: bool = False,
    kill_timeout: float = 2.0,
) -> bool:
    """SIGTERM the whole process group, escalating to SIGKILL after `grace` seconds.

    Returns True when a signal was delivered to a still-running process: the leader or, when the
    leader already exited, any remaining member of its process group (F01). Leftover members
    (tool commands, MCP servers, background jobs) are therefore reaped even after the leader exited
    normally, so it is safe - and intended - to call this unconditionally in ``finally`` blocks.

    - `wait=True` escalates synchronously in the calling thread and returns only once the group is
      gone (or `grace + kill_timeout` elapsed); use it for shutdown paths, including calls from
      daemon threads, because the caller itself keeps the escalation alive.
    - `wait=False` (Stop handlers) escalates on a daemon thread; if the interpreter exits first,
      an atexit hook SIGKILLs every group whose escalation is still pending.
    - ESRCH, or EPERM with only zombie members left (macOS), means the group is gone; EPERM with a
      live member means it is not ours, which is logged and never escalated blindly. Before SIGKILL
      the group's existence is re-checked.
    """
    if proc is None:
        return False
    if proc.poll() is not None:
        # Leader gone: reap what is left of its group, but never guess a pgid we did not supervise.
        pgid = _orphaned_group_id(proc)
        if pgid is None or _killpg(pgid, signal.SIGTERM) != _SENT:
            return False
    else:
        pgid = remember_process_group(proc)
        if not _send(proc, pgid, signal.SIGTERM):
            return False
    if wait:
        _escalate(proc, pgid, grace, kill_timeout)
        return True
    token = id(proc)
    with _pending_lock:
        _pending[token] = (proc, pgid)

    def _reaper() -> None:
        try:
            _escalate(proc, pgid, grace, kill_timeout)
        finally:
            with _pending_lock:
                if _pending.get(token, (None,))[0] is proc:
                    _pending.pop(token, None)

    threading.Thread(target=_reaper, daemon=True, name="concile-proc-reaper").start()
    return True


def reap_after_stream(proc: "subprocess.Popen[Any]", *, timeout: float = 10.0) -> Optional[int]:
    """Wait for a provider process after its stdout closed; never leave it running on timeout."""
    try:
        code = proc.wait(timeout=timeout)
        # The leader exited; background members of its group must not outlive the turn (F01).
        terminate_tree(proc, grace=2.0, wait=False)
        return code
    except subprocess.TimeoutExpired:
        terminate_tree(proc, grace=2.0, wait=True)
        return proc.poll()
