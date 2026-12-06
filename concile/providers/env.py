"""Child environment of a provider instance (plan v1.1 Anhang A.4).

`instance_env()` builds on `proc_utils.child_seat_env`: host environment minus the credential variables
declared for other drivers (the instance's credential family keeps its own and the names its user config
references), minus internal `CONCILE_*` variables, plus the instance overlay, plus `CONCILE_CHILD_SEAT=1`.

Overlay entries are literal values or secret references:

* `env:NAME`                 -> `os.environ[NAME]` of the Concile process
* `keychain:SERVICE:ACCOUNT` -> `security find-generic-password -s SERVICE -a ACCOUNT -w` (macOS, 5 s)

A reference that cannot be resolved raises `SecretRefError`; the registry turns it into `Unavailable`.
Resolved values are never logged, never part of an exception message and never part of a `repr`.
"""

from __future__ import annotations

import os
import re
import subprocess
from typing import Callable, Dict, Mapping, Optional, Sequence, Tuple

from concile.log import get_logger
from concile.proc_utils import child_seat_env
from concile.providers.base import EnvEntry

logger = get_logger(__name__)

ENV_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")  # use with fullmatch
# Plan A.2: overlay entries whose NAME looks like a secret must use `ref`, never a literal `value`.
SECRET_NAME_RE = re.compile(r"(?i)(key|token|secret|password|passwd|credential)")
_KEYCHAIN_PART_RE = re.compile(r"[^\x00-\x1f:]{1,255}")  # use with fullmatch
SECURITY_BIN = "/usr/bin/security"
KEYCHAIN_TIMEOUT_S = 5.0

KeychainRunner = Callable[[Sequence[str], float], "subprocess.CompletedProcess[str]"]


class SecretRefError(ValueError):
    """A secret reference is malformed or cannot be resolved (message never contains a secret value)."""


def parse_ref(ref: str) -> Tuple[str, Tuple[str, ...]]:
    """Split `env:NAME` / `keychain:SERVICE:ACCOUNT` into (scheme, parts); raises `SecretRefError`."""
    if not isinstance(ref, str):
        raise SecretRefError("secret reference must be a string")
    scheme, sep, rest = ref.partition(":")
    if scheme == "env" and sep and ENV_NAME_RE.fullmatch(rest):
        return "env", (rest,)
    if scheme == "keychain" and sep:
        service, sep2, account = rest.partition(":")
        if sep2 and _KEYCHAIN_PART_RE.fullmatch(service) and _KEYCHAIN_PART_RE.fullmatch(account):
            return "keychain", (service, account)
    raise SecretRefError("secret reference must be `env:NAME` or `keychain:SERVICE:ACCOUNT`")


def _run_security(argv: Sequence[str], timeout: float) -> "subprocess.CompletedProcess[str]":
    return subprocess.run(
        list(argv),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )


def resolve_ref(
    ref: str,
    *,
    environ: Optional[Mapping[str, str]] = None,
    keychain_runner: Optional[KeychainRunner] = None,
) -> str:
    """The secret behind `ref`. Raises `SecretRefError` naming the reference, never the value."""
    scheme, parts = parse_ref(ref)
    if scheme == "env":
        lookup = os.environ if environ is None else environ
        value = lookup.get(parts[0])
        if not value:
            raise SecretRefError(f"environment variable `{parts[0]}` referenced by `{ref}` is not set")
        return value
    service, account = parts
    runner = keychain_runner or _run_security
    argv = [SECURITY_BIN, "find-generic-password", "-s", service, "-a", account, "-w"]
    try:
        proc = runner(argv, KEYCHAIN_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        raise SecretRefError(f"keychain lookup for `{ref}` timed out after {KEYCHAIN_TIMEOUT_S:.0f}s") from None
    except OSError as exc:
        raise SecretRefError(f"keychain lookup for `{ref}` could not run: {type(exc).__name__}") from None
    if proc.returncode != 0:
        raise SecretRefError(f"keychain item `{ref}` not found or not accessible (exit {proc.returncode})")
    value = (proc.stdout or "").rstrip("\r\n")
    if not value:
        raise SecretRefError(f"keychain item `{ref}` is empty")
    return value


def resolve_overlay(
    entries: Sequence[EnvEntry],
    *,
    environ: Optional[Mapping[str, str]] = None,
    keychain_runner: Optional[KeychainRunner] = None,
) -> Dict[str, str]:
    """Overlay `name -> value` of validated entries, resolving every reference; raises `SecretRefError`."""
    overlay: Dict[str, str] = {}
    for entry in entries:
        if entry.ref is not None:
            overlay[entry.name] = resolve_ref(entry.ref, environ=environ, keychain_runner=keychain_runner)
        else:
            overlay[entry.name] = entry.value or ""
    return overlay


def instance_env(
    credential_family: str,
    entries: Sequence[EnvEntry],
    *,
    environ: Optional[Mapping[str, str]] = None,
    keychain_runner: Optional[KeychainRunner] = None,
) -> Dict[str, str]:
    """Complete child environment of an instance (A.4). `credential_family` '' keeps no declared credential."""
    overlay = resolve_overlay(entries, environ=environ, keychain_runner=keychain_runner)
    return child_seat_env(credential_family, overlay)
