"""Subprocess lifecycle helpers: child environment, isolated process groups, tree termination.

Provider CLIs (`agy`, `claude`, `hermes`, `codex`, `pi`, `opencode`) spawn their own children
(tool commands, subagents, MCP servers). Killing only the direct child leaves orphaned
grandchildren that keep stdout pipes open (blocking our reader loops forever) and leak CPU/RAM.
Every provider process is therefore started in its own session/process group and terminated as
a whole tree.

Child environment (refactoring plan v1.1, §1 and Anhang A.4): host environment MINUS a denylist
(credential variables declared for *other* drivers, internal `CONCILE_*` variables except
`CONCILE_CHILD_SEAT`) PLUS a per-instance overlay. There is deliberately no strict allowlist:
agents run arbitrary tools that rely on the ordinary host environment. A driver's own credential
set also covers the variables its user-level CLI configuration names (`own_credential_env`).

Pure Python 3.9+ standard library.
"""

from __future__ import annotations

import atexit
import errno
import json
import os
import re
import signal
import stat
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, FrozenSet, Iterable, Iterator, List, Mapping, Optional, Sequence, Set, Tuple

try:  # Python 3.11+; older interpreters use the line-oriented fallback scan.
    import tomllib as _tomllib
except ImportError:  # pragma: no cover - depends on the interpreter
    _tomllib = None  # type: ignore[assignment]

from concile.i18n import t
from concile.log import get_logger
from concile.providers.drivers import credential_aliases, credential_table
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

# --------------------------------------------------------------------------- unsafe overlay names
#
# A per-instance env overlay may set ordinary variables (PATH, HOME, a CLI's own *_HOME, proxy settings, git
# identity), but never one whose purpose is to load code into an otherwise unchanged program or to run a program
# silently during routine, non-interactive work. `instances.validate_env_entries` refuses these names (reason
# `unsafe_env`); `child_seat_env` skips them again at apply time, so a legacy or hand-edited row cannot inject.
# `PATH` stays allowed: choosing which binaries a CLI finds is a legitimate per-instance setting. EDITOR/VISUAL/
# PAGER (and GIT_EDITOR/GIT_PAGER) stay allowed too: they only run in interactive steps. Names compare
# case-insensitively (fail closed).
UNSAFE_ENV_PREFIXES: Tuple[Tuple[str, str], ...] = (
    ("LD_", "glibc/ELF dynamic loader: LD_PRELOAD, LD_LIBRARY_PATH, LD_AUDIT load libraries into every process"),
    ("DYLD_", "macOS dyld: DYLD_INSERT_LIBRARIES, DYLD_LIBRARY_PATH, DYLD_FRAMEWORK_PATH load libraries"),
    ("GIT_CONFIG", "GIT_CONFIG_{COUNT,KEY_n,VALUE_n,PARAMETERS,GLOBAL,SYSTEM} inject git config (core.fsmonitor, "
                   "core.sshCommand, aliases run commands)"),
)
UNSAFE_ENV_NAMES: Mapping[str, str] = {
    "NODE_OPTIONS": "--require/--import preload JavaScript into every Node CLI (claude, gemini/agy, pi)",
    "NODE_PATH": "fallback module path: supplies modules (incl. optional ones) a Node CLI requires",
    "BASH_ENV": "sourced by every non-interactive bash, i.e. every shell command a seat runs",
    "ENV": "sourced by interactive POSIX sh/ksh/dash and bash in POSIX mode",
    "ZDOTDIR": "zsh reads .zshenv from it for every zsh, including `zsh -c`",
    "PROMPT_COMMAND": "run by bash before each prompt",
    "SHELLOPTS": "enables bash options at startup (xtrace runs PS4 expansions)",
    "PS4": "expanded (command substitution) for every traced bash command",
    "PYTHONSTARTUP": "executed by interactive Python",
    "PYTHONPATH": "prepends import paths: shadows modules of every Python program (hermes, tools)",
    "PYTHONHOME": "replaces the Python standard library",
    "PYTHONUSERBASE": "moves user site-packages, whose .pth files execute code at startup",
    "PERL5OPT": "command-line options (-M modules) for every perl",
    "PERL5LIB": "prepends perl module paths",
    "PERLLIB": "prepends perl module paths",
    "RUBYOPT": "command-line options (-r libraries) for every ruby",
    "RUBYLIB": "prepends ruby library paths",
    "JAVA_TOOL_OPTIONS": "JVM options incl. -javaagent for every JVM",
    "JDK_JAVA_OPTIONS": "JVM options incl. -javaagent for the java launcher",
    "_JAVA_OPTIONS": "JVM options incl. -javaagent for every JVM",
    "GIT_EXEC_PATH": "directory git runs its subcommands from",
    "GIT_SSH": "program git runs for every ssh transport",
    "GIT_SSH_COMMAND": "command git runs for every ssh transport (fetch/push/clone)",
    "GIT_ASKPASS": "program git runs for credentials without a terminal",
    "SSH_ASKPASS": "program ssh (and git) run for credentials without a terminal",
    "GIT_PROXY_COMMAND": "command git runs for git:// connections",
    "GIT_EXTERNAL_DIFF": "program every `git diff` runs",
    "GIT_TEMPLATE_DIR": "hooks copied into every repository git init/clone creates",
}


def is_unsafe_env_name(name: str) -> bool:
    """Whether an overlay may not set `name` (loader/interpreter injection, see `UNSAFE_ENV_NAMES`)."""
    upper = str(name).upper()
    return upper in UNSAFE_ENV_NAMES or upper.startswith(tuple(prefix for prefix, _ in UNSAFE_ENV_PREFIXES))

# --------------------------------------------------------------------------- credential table
#
# Environment variable NAMES (never values) through which each driver's CLI authenticates against its
# model provider. The declarations live with the provider drivers (`ProviderDriver.credential_env` and
# the ACP flavors in `concile.providers.drivers`, plan task 3A); this module keeps its public API
# (`CREDENTIAL_ENV`, `canonical_driver`, `own_credential_env`, `denied_credential_env`,
# `child_seat_env`) and derives the table from them. Keys are credential families: `codex`, `claude`,
# `antigravity`, `pi`, `hermes`, `opencode`.

CREDENTIAL_ENV: Mapping[str, FrozenSet[str]] = credential_table()

# Provider/adapter ids that run one of the CLIs above (`acp`/`agy_acp` -> antigravity, `hermes_acp` -> hermes).
_DRIVER_ALIASES: Mapping[str, str] = credential_aliases()


def canonical_driver(driver: str) -> str:
    """Map a provider/adapter id (`agy_acp`, `hermes_acp`, ...) to its credential-table driver."""
    key = str(driver or "").strip().lower()
    return _DRIVER_ALIASES.get(key, key)


# --------------------------------------------------------------------------- config-referenced credentials
#
# A CLI also authenticates through env variables that its USER configuration names (Codex custom
# model providers `env_key = "OPENROUTER_API_KEY"`, opencode `{env:VAR}`, ...). Such a name belongs
# to the driver's own credential set even when another driver declares it in `CREDENTIAL_ENV`,
# otherwise the seat would lose a key its own configuration needs. Only user-level (and managed)
# configuration is scanned: project-level files (`.codex/config.toml`, `.mcp.json`, `opencode.json`
# in the workspace, `.pi/mcp.json`) are repository content, and letting a cloned repository widen a
# seat's credential set would defeat the denylist. Config refs only widen the driver's OWN set;
# they never add names to other drivers' denylists. Only NAMES are extracted; values are never
# read into memory beyond the parse, logged, or returned. Sources (2026-12-06, installed versions):
#
# - codex 0.171.0 `$CODEX_HOME/config.toml` (default `~/.codex`): `model_providers.*.env_key`,
#   `*.env_http_headers` values, `mcp_servers.*.bearer_token_env_var`, `mcp_servers.*.env_vars`
#   (strings or `{name = ...}` tables), network header injection `secret_env_var`.
# - claude: `$CLAUDE_CONFIG_DIR/.claude.json` (default `~/.claude.json`) user/local-scope
#   `mcpServers` string values with `${VAR}` / `${VAR:-default}`; `settings.json` HTTP-hook
#   `allowedEnvVars`. The settings `env` block SETS variables, `apiKeyHelper` is a command and
#   `ANTHROPIC_BASE_URL` is read directly, so none of them names a credential variable.
# - opencode 2.3.2: `{env:VAR}` anywhere in `opencode.json(c)` / `config.json` of the global config
#   dir (`$XDG_CONFIG_HOME/opencode`, default `~/.config/opencode`), `$OPENCODE_CONFIG_DIR`,
#   `$OPENCODE_CONFIG`, inline `$OPENCODE_CONFIG_CONTENT` and the macOS managed dir; plus the
#   `provider.<id>.env` name lists.
# - pi 1.6.0 `$PI_CODING_AGENT_DIR` (default `~/.pi/agent`) `models.json` / `mcp.json`: `$VAR` and
#   `${VAR}` in string values (`$$` / `$!` are escapes).
# - hermes `$HERMES_HOME/config.yaml` (default `~/.hermes`), every profile config
#   (`$HERMES_HOME/profiles/<name>/config.yaml`, selected per seat with `-p <name>`) and the managed
#   overlay (`$HERMES_MANAGED_DIR` or `/etc/hermes`): `${VAR}` / `${env:VAR}` in string values and
#   the `key_env` / `api_key_env` keys.
# - antigravity (`agy`): no documented mechanism. Model access is account based (BYOK is managed
#   server side) and its plugin MCP configs explicitly do not expand OS environment variables.

_ENV_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_MAX_CONFIG_BYTES = 16 * 1024 * 1024
_OPENCODE_MANAGED_DIRS: Tuple[str, ...] = ("/Library/Application Support/opencode",)
_HERMES_MANAGED_DEFAULT = "/etc/hermes"
_HERMES_PROFILE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_MAX_HERMES_PROFILES = 64

Scanner = Callable[[str], Set[str]]
_config_ref_lock = threading.Lock()
_config_ref_cache: Dict[Tuple[str, str], Tuple[Tuple[int, int], FrozenSet[str]]] = {}


def _valid_names(names: Iterable[Any]) -> FrozenSet[str]:
    return frozenset(n.strip() for n in names if isinstance(n, str) and _ENV_NAME_RE.fullmatch(n.strip()))


def _scan_config_file(path: Path, scanner: Scanner) -> FrozenSet[str]:
    """Env names `scanner` finds in `path`; cached per (path, scanner) on (mtime_ns, size)."""
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return frozenset()
    except OSError as exc:
        logger.debug("Config %s not readable for env references: %s", path, type(exc).__name__)
        return frozenset()
    if not stat.S_ISREG(st.st_mode):
        return frozenset()
    key, sig = (str(path), scanner.__name__), (int(st.st_mtime_ns), int(st.st_size))
    with _config_ref_lock:
        hit = _config_ref_cache.get(key)
    if hit is not None and hit[0] == sig:
        return hit[1]
    names: FrozenSet[str] = frozenset()
    if st.st_size > _MAX_CONFIG_BYTES:
        logger.warning("Config %s exceeds %d bytes; not scanned for env references", path, _MAX_CONFIG_BYTES)
    else:
        try:
            names = _valid_names(scanner(path.read_text(encoding="utf-8", errors="replace")))
        except OSError as exc:
            logger.debug("Config %s not readable for env references: %s", path, type(exc).__name__)
            return frozenset()
        logger.debug("Config %s references %d env name(s)", path, len(names))
    with _config_ref_lock:
        _config_ref_cache[key] = (sig, names)
    return names


def _walk_strings(node: Any) -> Iterator[str]:
    if isinstance(node, str):
        yield node
    elif isinstance(node, dict):
        for value in node.values():
            yield from _walk_strings(value)
    elif isinstance(node, list):
        for value in node:
            yield from _walk_strings(value)


def _drop_hash_comment_lines(text: str) -> str:
    return "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("#"))


_JSONC_COMMENT_RE = re.compile(r'"(?:\\.|[^"\\])*"|//[^\n]*|/\*.*?\*/', re.DOTALL)
_JSONC_TRAILING_COMMA_RE = re.compile(r'"(?:\\.|[^"\\])*"|,(?=\s*[}\]])')


def _keep_strings(match: "re.Match[str]") -> str:
    return match.group(0) if match.group(0).startswith('"') else ""


def _load_jsonc(text: str) -> Any:
    """Parse JSON with `//` / `/* */` comments and trailing commas (opencode, pi); None if invalid."""
    cleaned = _JSONC_TRAILING_COMMA_RE.sub(_keep_strings, _JSONC_COMMENT_RE.sub(_keep_strings, text))
    try:
        return json.loads(cleaned)
    except ValueError:
        logger.debug("Config is not valid JSON(C); structured env references skipped")
        return None


# codex (TOML) --------------------------------------------------------------------------------

_CODEX_SCALAR_KEYS = frozenset({"env_key", "bearer_token_env_var", "secret_env_var"})
_CODEX_SCALAR_RE = re.compile(
    r"""(?<![\w-])["']?(env_key|bearer_token_env_var|secret_env_var)["']?\s*=\s*(["'])([^"'\n]*)\2""")
_CODEX_HEADERS_INLINE_RE = re.compile(r"""(?<![\w-])["']?env_http_headers["']?\s*=\s*\{([^}]*)\}""")
_CODEX_ENV_VARS_RE = re.compile(r"""(?<![\w-])["']?env_vars["']?\s*=\s*\[(.*?)\]""", re.DOTALL)
_TOML_VALUE_RE = re.compile(r"""=\s*(["'])([^"'\n]*)\1""")
_TOML_STRING_RE = re.compile(r"""(source\s*=\s*)?(["'])([^"'\n]*)\2""")
_TOML_HEADER_RE = re.compile(r"^\s*\[\[?\s*(.+?)\s*\]\]?\s*(?:#.*)?$")


def codex_config_path(env: Optional[Mapping[str, str]] = None) -> Path:
    """`$CODEX_HOME/config.toml`, default `~/.codex/config.toml` (shared with the codex adapter)."""
    lookup = os.environ if env is None else env
    codex_home = (lookup.get("CODEX_HOME") or "").strip()
    return (Path(codex_home).expanduser() if codex_home else _home(lookup) / ".codex") / "config.toml"


def _codex_walk(node: Any, out: Set[str]) -> None:
    if isinstance(node, dict):
        for key, value in node.items():
            if key in _CODEX_SCALAR_KEYS and isinstance(value, str):
                out.add(value)
            elif key == "env_http_headers" and isinstance(value, dict):
                out.update(v for v in value.values() if isinstance(v, str))
            elif key == "env_vars" and isinstance(value, list):
                for entry in value:
                    if isinstance(entry, str):
                        out.add(entry)
                    elif isinstance(entry, dict) and isinstance(entry.get("name"), str):
                        out.add(entry["name"])
            else:
                _codex_walk(value, out)
    elif isinstance(node, list):
        for value in node:
            _codex_walk(value, out)


def _codex_regex_scan(text: str) -> Set[str]:
    """Python < 3.11 (no `tomllib`): line-oriented scan of the same keys (over-inclusion only keeps a name)."""
    text = _drop_hash_comment_lines(text)
    out = {m.group(3) for m in _CODEX_SCALAR_RE.finditer(text)}
    for block in _CODEX_HEADERS_INLINE_RE.finditer(text):
        out.update(m.group(2) for m in _TOML_VALUE_RE.finditer(block.group(1)))
    for block in _CODEX_ENV_VARS_RE.finditer(text):
        out.update(m.group(3) for m in _TOML_STRING_RE.finditer(block.group(1)) if not m.group(1))
    in_headers_table = False
    for line in text.splitlines():
        header = _TOML_HEADER_RE.match(line)
        if header:
            in_headers_table = header.group(1).replace('"', "").replace("'", "").split(".")[-1].strip() == \
                "env_http_headers"
        elif in_headers_table:
            out.update(m.group(2) for m in _TOML_VALUE_RE.finditer(line))
    return out


def _codex_refs(text: str) -> Set[str]:
    if _tomllib is not None:
        try:
            out: Set[str] = set()
            _codex_walk(_tomllib.loads(text), out)
            return out
        except ValueError:
            logger.debug("Codex config.toml TOML parse failed; falling back to regex scan")
    return _codex_regex_scan(text)


# claude (JSON) -------------------------------------------------------------------------------

_CLAUDE_MCP_VAR_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-[^}]*)?\}")


def _claude_mcp_refs(text: str) -> Set[str]:
    try:
        data = json.loads(text)
    except ValueError:
        logger.debug("Claude .claude.json is not valid JSON; MCP env references skipped")
        return set()
    if not isinstance(data, dict):
        return set()
    servers = [data.get("mcpServers")]
    projects = data.get("projects")
    if isinstance(projects, dict):
        servers.extend(p.get("mcpServers") for p in projects.values() if isinstance(p, dict))
    return {m.group(1) for s in _walk_strings([x for x in servers if isinstance(x, dict)])
            for m in _CLAUDE_MCP_VAR_RE.finditer(s)}


def _collect_key_lists(node: Any, key: str, out: Set[str]) -> None:
    if isinstance(node, dict):
        for k, value in node.items():
            if k == key and isinstance(value, list):
                out.update(v for v in value if isinstance(v, str))
            else:
                _collect_key_lists(value, key, out)
    elif isinstance(node, list):
        for value in node:
            _collect_key_lists(value, key, out)


def _claude_settings_refs(text: str) -> Set[str]:
    try:
        data = json.loads(text)
    except ValueError:
        logger.debug("Claude settings.json is not valid JSON; hook env references skipped")
        return set()
    out: Set[str] = set()
    _collect_key_lists(data, "allowedEnvVars", out)
    return out


# opencode (JSONC) ----------------------------------------------------------------------------

_OPENCODE_ENV_RE = re.compile(r"\{env:([^}]+)\}")


def _opencode_refs(text: str) -> Set[str]:
    out = {m.group(1).strip() for m in _OPENCODE_ENV_RE.finditer(text)}
    data = _load_jsonc(text)
    providers = data.get("provider") if isinstance(data, dict) else None
    if isinstance(providers, dict):
        for spec in providers.values():
            names = spec.get("env") if isinstance(spec, dict) else None
            if isinstance(names, list):
                out.update(n for n in names if isinstance(n, str))
    return out


# pi (JSONC) ----------------------------------------------------------------------------------

_PI_VAR_RE = re.compile(r"\$\$|\$!|\$\{([A-Za-z_][A-Za-z0-9_]*)\}|\$([A-Za-z_][A-Za-z0-9_]*)")


def _pi_refs(text: str) -> Set[str]:
    data = _load_jsonc(text)
    out: Set[str] = set()
    for value in _walk_strings(data):
        out.update(m.group(1) or m.group(2) for m in _PI_VAR_RE.finditer(value) if m.group(1) or m.group(2))
    return out


# hermes (YAML, no stdlib parser) --------------------------------------------------------------

_HERMES_VAR_RE = re.compile(r"\$\{\s*(?:env:)?\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}")
_HERMES_KEY_ENV_RE = re.compile(
    r"""^\s*(?:-\s+)?(?:key_env|api_key_env)\s*:\s*(["']?)([A-Za-z_][A-Za-z0-9_]*)\1\s*(?:#.*)?$""", re.MULTILINE)


def _hermes_refs(text: str) -> Set[str]:
    text = _drop_hash_comment_lines(text)
    out = {m.group(1) for m in _HERMES_VAR_RE.finditer(text)}
    out.update(m.group(2) for m in _HERMES_KEY_ENV_RE.finditer(text))
    return out


# per-driver config locations -------------------------------------------------------------------


def _home(env: Mapping[str, str]) -> Path:
    home = (env.get("HOME") or "").strip()
    return Path(home) if home else Path.home()


def _env_dir(env: Mapping[str, str], name: str, default: Path) -> Path:
    value = (env.get(name) or "").strip()
    return Path(value).expanduser() if value else default


def _codex_sources(env: Mapping[str, str]) -> List[Tuple[Path, Scanner]]:
    return [(codex_config_path(env), _codex_refs)]


def _claude_sources(env: Mapping[str, str]) -> List[Tuple[Path, Scanner]]:
    config_dir = (env.get("CLAUDE_CONFIG_DIR") or "").strip()
    state = Path(config_dir).expanduser() / ".claude.json" if config_dir else _home(env) / ".claude.json"
    settings = _env_dir(env, "CLAUDE_CONFIG_DIR", _home(env) / ".claude") / "settings.json"
    return [(state, _claude_mcp_refs), (settings, _claude_settings_refs)]


def _opencode_sources(env: Mapping[str, str]) -> List[Tuple[Path, Scanner]]:
    dirs = [_env_dir(env, "XDG_CONFIG_HOME", _home(env) / ".config") / "opencode"]
    if (env.get("OPENCODE_CONFIG_DIR") or "").strip():
        dirs.append(_env_dir(env, "OPENCODE_CONFIG_DIR", dirs[0]))
    dirs.extend(Path(d) for d in _OPENCODE_MANAGED_DIRS)
    files = [d / name for d in dirs for name in ("opencode.json", "opencode.jsonc", "config.json")]
    if (env.get("OPENCODE_CONFIG") or "").strip():
        files.append(Path(str(env["OPENCODE_CONFIG"]).strip()).expanduser())
    return [(f, _opencode_refs) for f in files]


def _pi_sources(env: Mapping[str, str]) -> List[Tuple[Path, Scanner]]:
    agent_dir = _env_dir(env, "PI_CODING_AGENT_DIR", _home(env) / ".pi" / "agent")
    return [(agent_dir / "models.json", _pi_refs), (agent_dir / "mcp.json", _pi_refs)]


def _hermes_profile_dirs(home: Path) -> List[Path]:
    """`$HERMES_HOME/profiles/<name>` directories (same name rule as the hermes adapter), sorted."""
    try:
        entries = sorted(os.scandir(home / "profiles"), key=lambda e: e.name)
    except FileNotFoundError:
        return []
    except OSError as exc:
        logger.debug("Hermes profiles dir not listable for env references: %s", type(exc).__name__)
        return []
    dirs = [Path(e.path) for e in entries if _HERMES_PROFILE_NAME_RE.fullmatch(e.name) and e.is_dir()]
    return dirs[:_MAX_HERMES_PROFILES]


def _hermes_sources(env: Mapping[str, str]) -> List[Tuple[Path, Scanner]]:
    home = _env_dir(env, "HERMES_HOME", _home(env) / ".hermes")
    managed = _env_dir(env, "HERMES_MANAGED_DIR", Path(_HERMES_MANAGED_DEFAULT))
    dirs = [home, *_hermes_profile_dirs(home), managed]
    return [(d / "config.yaml", _hermes_refs) for d in dirs]


_CONFIG_SOURCES: Mapping[str, Callable[[Mapping[str, str]], List[Tuple[Path, Scanner]]]] = {
    "codex": _codex_sources,
    "claude": _claude_sources,
    "opencode": _opencode_sources,
    "pi": _pi_sources,
    "hermes": _hermes_sources,
    # "antigravity": no config mechanism references env names (see above).
}


def config_referenced_env(driver: str, env: Optional[Mapping[str, str]] = None) -> FrozenSet[str]:
    """Env variable names the user-level configuration of `driver`'s CLI reads credentials from.

    `env` (default `os.environ`) locates the config files, so an instance overlay that moves e.g.
    `CODEX_HOME` is honoured. Unreadable or malformed files contribute nothing.
    """
    lookup = os.environ if env is None else env
    canon = canonical_driver(driver)
    sources = _CONFIG_SOURCES.get(canon)
    if sources is None:
        return frozenset()
    names: Set[str] = set()
    for path, scanner in sources(lookup):
        names.update(_scan_config_file(path, scanner))
    if canon == "opencode" and (lookup.get("OPENCODE_CONFIG_CONTENT") or "").strip():
        names.update(_valid_names(_opencode_refs(str(lookup["OPENCODE_CONFIG_CONTENT"]))))
    return frozenset(names)


def own_credential_env(driver: str, env: Optional[Mapping[str, str]] = None) -> FrozenSet[str]:
    """The driver's own credential names: static `CREDENTIAL_ENV` entry plus its config references."""
    canon = canonical_driver(driver)
    return CREDENTIAL_ENV.get(canon, frozenset()) | config_referenced_env(canon, env)


def denied_credential_env(driver: str, env: Optional[Mapping[str, str]] = None) -> FrozenSet[str]:
    """Credential variable names a child of `driver` must not inherit.

    Union of every driver's `CREDENTIAL_ENV` declaration minus the driver's OWN credential set
    (`own_credential_env`, i.e. including names its user configuration references). A name shared
    by two drivers, e.g. OPENAI_API_KEY for codex and pi, stays visible to both. An unknown driver
    owns nothing and therefore loses every declared credential.
    """
    others: Set[str] = set()
    for names in CREDENTIAL_ENV.values():
        others.update(names)
    return frozenset(others - own_credential_env(driver, env))


def child_seat_env(driver: str, overlay: Optional[Mapping[str, str]] = None) -> Dict[str, str]:
    """Build the environment for a child process of provider `driver` (Anhang A.4).

    1. Start from `os.environ`.
    2. Drop credential variables declared for OTHER drivers (`denied_credential_env`); config files
       are located through the host env with the overlay applied.
    3. Drop every internal `CONCILE_*` variable except `CONCILE_CHILD_SEAT`.
    4. Apply the per-instance `overlay`, except names on the unsafe-env denylist (`is_unsafe_env_name`; skipped
       and logged by name, the host's own value stays): validation refuses them, this is defense in depth.
    5. Force `CONCILE_CHILD_SEAT=1` (prevents recursive MCP loops; an overlay cannot clear it).
    """
    if not isinstance(driver, str):
        raise TypeError(f"child_seat_env(): driver must be a provider id string, got {type(driver).__name__}")
    overlay = dict(overlay or {})
    for name, value in overlay.items():
        if not isinstance(name, str) or not isinstance(value, str):
            raise TypeError(f"child_seat_env(): overlay entries must be str -> str (bad entry {name!r})")
    refused = sorted(name for name in overlay if is_unsafe_env_name(name))
    if refused:
        logger.warning("Ignored env overlay entries of a %s child that would inject code: %s",
                       driver[:32], ", ".join(name[:64] for name in refused))
        for name in refused:
            del overlay[name]
    env = dict(os.environ)
    for name in denied_credential_env(driver, {**env, **overlay} if overlay else env):
        env.pop(name, None)
    for name in [n for n in env if n.startswith(_INTERNAL_PREFIX) and n != CHILD_SEAT_VAR]:
        del env[name]
    env.update(overlay)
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
        logger.debug("process has no integer pid", exc_info=True)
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
