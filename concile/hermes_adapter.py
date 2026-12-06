"""Standalone optional Hermes Agent adapter (`hermes chat --format stream-json`).

Pure Python 3.9+ stdlib — auto-discovers Hermes CLI and profiles in `~/.hermes`
with zero external runtime dependencies.
"""

from __future__ import annotations

import collections
import hashlib
import json
import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable, Deque, Dict, List, Optional, Tuple

from concile.i18n import current_locale, t
from concile.proc_utils import (
    child_seat_env,
    popen_group_kwargs,
    reap_after_stream,
    run_probe,
    terminate_tree,
    validate_resume_id,
)
from concile.redaction import (
    ProgressDeadline,
    SessionResumeError,
    TurnCancelledError,
    TurnExecutionError,
    TurnTimeoutError,
    is_session_not_found_error,
    redact_text,
    truncate_text,
    validate_cli_token,
)
from concile.log import RateLimiter, get_logger

logger = get_logger(__name__)
_LOG_LIMITER = RateLimiter(30.0)

_DRIVER = "hermes"  # credential-table driver for child_seat_env()/run_probe()

DeltaCallback = Callable[[str, str], None]
StatusCallback = Callable[[str], None]

HERMES_EFFORTS = ["none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"]
_PROFILE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_HERMES_PATH_MODEL_RE = re.compile(r"^/[A-Za-z0-9._/@:+-]{1,200}$")
_MAX_HERMES_CACHE_BYTES = 2 * 1024 * 1024


def _hermes_root() -> Path:
    env = (os.environ.get("HERMES_HOME") or "").strip()
    if env:
        return Path(env).expanduser().resolve()
    return (Path.home() / ".hermes").resolve()


def find_hermes_bin() -> Optional[str]:
    override = (os.environ.get("HERMES_CLI_BIN") or os.environ.get("CONCILE_HERMES_BIN") or "").strip()
    if override and Path(override).is_file():
        return override
    found = shutil.which("hermes")
    if found:
        return found
    for candidate in (
        Path.home() / ".local" / "bin" / "hermes",
        Path("/opt/homebrew/bin/hermes"),
        _hermes_root() / "hermes-agent" / ".hermes" / "bin" / "hermes",
    ):
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


_YAML_NULL_LITERALS = frozenset({"null", "~", "{}", "[]"})


def _strip_yaml_scalar(raw: str) -> str:
    s = raw.strip()
    if not s or s.startswith("#"):
        return ""
    if (s.startswith('"') and s.endswith('"') and len(s) >= 2) or (
        s.startswith("'") and s.endswith("'") and len(s) >= 2
    ):
        return s[1:-1].strip()
    # Strip trailing inline comment preceded by whitespace
    idx = s.find(" #")
    if idx != -1:
        s = s[:idx].strip()
    s = s.strip("'\"")
    if not s or s.startswith("#") or s.lower() in _YAML_NULL_LITERALS:
        return ""
    return s


def _split_yaml_kv(line: str) -> Optional[Tuple[str, str]]:
    """Split a YAML `key: value` line outside quotes where `:` is followed by whitespace or EOL."""
    in_quote = ""
    escaped = False
    n = len(line)
    for i, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if in_quote:
            if ch == "\\" and in_quote == '"':
                escaped = True
            elif ch == in_quote:
                in_quote = ""
            continue
        if ch in ("'", '"'):
            in_quote = ch
        elif ch == ":" and (i + 1 == n or line[i + 1] in (" ", "\t")):
            return line[:i], line[i + 1 :]
    return None


def _short_model_label(model_id: str) -> str:
    """Return a clean display label for a model ID without leaking local home directory paths."""
    raw = str(model_id or "").strip()
    if not raw:
        return ""
    if raw.startswith("/") or "\\" in raw:
        tail = raw.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
        return tail or raw
    return raw


def _validate_hermes_model_token(value: str) -> str:
    """Validate a Hermes `--model` value (standard CLI token OR safe absolute local model path)."""
    text = str(value or "").strip()
    if not text:
        return ""
    if text.startswith("/"):
        if ".." in text.split("/") or not _HERMES_PATH_MODEL_RE.fullmatch(text):
            raise ValueError("Invalid Hermes model path.")
        return text
    return validate_cli_token(text, "model")


def _is_valid_hermes_provider_id(pid: str) -> bool:
    try:
        return bool(validate_cli_token(pid, "provider"))
    except ValueError:
        logger.debug("invalid Hermes provider id", exc_info=True)
        return False


def _is_valid_hermes_model_id(mid: str) -> bool:
    try:
        return bool(_validate_hermes_model_token(mid))
    except ValueError:
        logger.debug("invalid Hermes model id", exc_info=True)
        return False


def _parse_hermes_config(config_path: Path) -> Dict[str, Any]:
    """Lightweight stdlib YAML extractor for Hermes `model:` and `providers:` sections.

    Intentionally ignores secrets (`api_key`, `key_env`, `base_url`, `api`) so credentials
    never enter the catalog.
    """
    out: Dict[str, Any] = {"default_model": "", "default_provider": "", "providers": []}
    if not config_path.is_file():
        return out
    try:
        lines = config_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return out

    section = ""
    model_child_indent: Optional[int] = None
    prov_indent: Optional[int] = None
    prov_child_indent: Optional[int] = None
    cur_prov: Optional[Dict[str, Any]] = None
    in_models_indent: Optional[int] = None
    models_is_list = False
    providers_by_id: Dict[str, Dict[str, Any]] = {}
    providers_order: List[str] = []

    for raw in lines:
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        expanded = raw.expandtabs(2)
        indent = len(expanded) - len(expanded.lstrip(" "))
        if indent == 0:
            cur_prov = None
            model_child_indent = None
            prov_indent = None
            prov_child_indent = None
            in_models_indent = None
            models_is_list = False
            kv = _split_yaml_kv(stripped)
            if kv is None:
                section = ""
                continue
            top_k = _strip_yaml_scalar(kv[0])
            top_v = _strip_yaml_scalar(kv[1])
            if top_k == "model":
                section = "model"
                if top_v:
                    out["default_model"] = top_v
            elif top_k == "providers":
                section = "providers"
            else:
                section = ""
            continue

        if section == "model":
            if model_child_indent is None:
                model_child_indent = indent
            if indent != model_child_indent:
                continue
            kv = _split_yaml_kv(stripped)
            if kv is None:
                continue
            k = _strip_yaml_scalar(kv[0])
            val = _strip_yaml_scalar(kv[1])
            if k == "default" and val:
                out["default_model"] = val
            elif k == "provider" and val:
                out["default_provider"] = val
            continue

        if section == "providers":
            if prov_indent is None:
                prov_indent = indent
            if indent == prov_indent:
                in_models_indent = None
                models_is_list = False
                prov_child_indent = None
                kv = _split_yaml_kv(stripped)
                if kv is None:
                    cur_prov = None
                    continue
                pid = _strip_yaml_scalar(kv[0])
                if not pid:
                    cur_prov = None
                    continue
                if pid not in providers_by_id:
                    providers_by_id[pid] = {"id": pid, "name": "", "default_model": "", "models": []}
                    providers_order.append(pid)
                cur_prov = providers_by_id[pid]
                continue

            if cur_prov is None:
                continue

            if in_models_indent is not None and (
                indent > in_models_indent or (indent == in_models_indent and stripped.startswith("- "))
            ):
                if stripped.startswith("- "):
                    models_is_list = True
                    item_body = stripped[2:].strip()
                    item_kv = _split_yaml_kv(item_body)
                    if item_kv is not None:
                        ik = _strip_yaml_scalar(item_kv[0])
                        iv = _strip_yaml_scalar(item_kv[1])
                        if ik in ("id", "model") and iv and iv not in cur_prov["models"]:
                            cur_prov["models"].append(iv)
                    else:
                        mid = _strip_yaml_scalar(item_body)
                        if mid and mid not in cur_prov["models"]:
                            cur_prov["models"].append(mid)
                elif models_is_list:
                    # Sub-properties of a list-of-dicts model item (e.g. `  id: foo` or `  context_length: 128000`)
                    item_kv = _split_yaml_kv(stripped)
                    if item_kv is not None:
                        ik = _strip_yaml_scalar(item_kv[0])
                        iv = _strip_yaml_scalar(item_kv[1])
                        if ik in ("id", "model") and iv and iv not in cur_prov["models"]:
                            cur_prov["models"].append(iv)
                else:
                    kv_m = _split_yaml_kv(stripped)
                    if kv_m is not None:
                        if cur_prov.get("_model_key_indent") is None:
                            cur_prov["_model_key_indent"] = indent
                        if indent == cur_prov["_model_key_indent"]:
                            mid = _strip_yaml_scalar(kv_m[0])
                            if mid and mid not in cur_prov["models"]:
                                cur_prov["models"].append(mid)
                continue
            else:
                in_models_indent = None
                models_is_list = False
                cur_prov.pop("_model_key_indent", None)

            if prov_child_indent is None:
                prov_child_indent = indent
            if indent != prov_child_indent:
                continue
            kv = _split_yaml_kv(stripped)
            if kv is None:
                continue
            k = _strip_yaml_scalar(kv[0])
            val = _strip_yaml_scalar(kv[1])
            if k == "name" and val:
                cur_prov["name"] = val
            elif k in ("default_model", "model") and val and not cur_prov["default_model"]:
                cur_prov["default_model"] = val
            elif k == "models":
                in_models_indent = indent
                models_is_list = False
                cur_prov.pop("_model_key_indent", None)
                raw_rest = kv[1].strip()
                if raw_rest.startswith("[") and raw_rest.endswith("]"):
                    for piece in raw_rest[1:-1].split(","):
                        mid = _strip_yaml_scalar(piece)
                        if mid and mid not in cur_prov["models"]:
                            cur_prov["models"].append(mid)
                    in_models_indent = None

    for pid in providers_order:
        p = providers_by_id[pid]
        p.pop("_model_key_indent", None)
        if p["default_model"] and p["default_model"] not in p["models"]:
            p["models"].insert(0, p["default_model"])
        out["providers"].append(p)
    return out


def _parse_default_model_from_config(config_path: Path) -> str:
    """Lightweight stdlib YAML extractor for `model.default` in a Hermes config.yaml."""
    return str(_parse_hermes_config(config_path).get("default_model") or "")


def _load_provider_models_cache(cache_path: Path) -> List[Tuple[str, List[str]]]:
    """Read Hermes' `provider_models_cache.json` (`{provider: {models: [...]}}`)."""
    if not cache_path.is_file():
        return []
    try:
        with cache_path.open("rb") as fh:
            raw = fh.read(_MAX_HERMES_CACHE_BYTES + 1)
        if len(raw) > _MAX_HERMES_CACHE_BYTES:
            return []
        data = json.loads(raw.decode("utf-8", errors="replace"))
    except (OSError, ValueError):
        return []
    if not isinstance(data, dict):
        return []
    out: List[Tuple[str, List[str]]] = []
    for prov_id, entry in data.items():
        pid = str(prov_id or "").strip()
        if not pid or not isinstance(entry, dict):
            continue
        raw_models = entry.get("models")
        if not isinstance(raw_models, list):
            continue
        clean_models: List[str] = []
        seen: set[str] = set()
        for item in raw_models:
            mid = item.get("id") if isinstance(item, dict) else item
            if isinstance(mid, str):
                mid_s = mid.strip()
                if mid_s and mid_s not in seen:
                    seen.add(mid_s)
                    clean_models.append(mid_s)
        if clean_models:
            out.append((pid, clean_models))
    return out


def resolve_hermes_access_policy(access_mode: str) -> Dict[str, Any]:
    """Return configured vs. effective access policy for Hermes (`hermes chat`).

    Hermes `--safe-mode` is a troubleshooting flag (disables config/AGENTS.md/memory/plugins/MCP),
    NEVER a read-only sandbox, and the built-in `file` toolset bundles read+write together.
    Without a verified write-proof filter or approval bridge, `read-only` and `workspace-edit`
    are honestly reported as `unavailable` / blocked (P0-A3 / D3).
    """
    norm = (access_mode or "read-only").strip().lower()
    if norm in ("full-access", "turbo", "danger-full-access"):
        return {
            "configured_access_mode": norm,
            "effective_access_mode": "full-access",
            "enforceable": True,
            "blocked": False,
            "enforcement": "hermes_yolo",
            "blocks_file_writes": False,
            "blocks_shell": False,
            "blocks_mcp_mutations": False,
            "reason_key": "",
        }
    if norm == "read-only":
        return {
            "configured_access_mode": "read-only",
            "effective_access_mode": "unavailable",
            "enforceable": False,
            "blocked": True,
            "enforcement": "none",
            "blocks_file_writes": False,
            "blocks_shell": False,
            "blocks_mcp_mutations": False,
            "reason_key": "policy.hermes_read_only_unavailable",
        }
    return {
        "configured_access_mode": "workspace-edit",
        "effective_access_mode": "unavailable",
        "enforceable": False,
        "blocked": True,
        "enforcement": "none",
        "blocks_file_writes": False,
        "blocks_shell": False,
        "blocks_mcp_mutations": False,
        "reason_key": "policy.hermes_workspace_edit_unavailable",
    }


class HermesAdapter:
    """Drives optional local Hermes Agent profiles with `--in`, `--reasoning`, and live NDJSON streaming."""

    supports_warm_followup: bool = False
    supports_mid_turn_steering: bool = False
    supports_progress_timeout: bool = True

    def __init__(self, hermes_bin: Optional[str] = None) -> None:
        self._hermes_bin = hermes_bin
        self._procs_lock = threading.Lock()
        self._active_procs: Dict[str, subprocess.Popen[str]] = {}
        self._cancelled_keys: set[str] = set()
        self._probed_caps: Optional[Dict[str, Any]] = None
        self._catalog_lock = threading.Lock()
        self._cached_sig: str = ""
        self._cached_models: Optional[List[Dict[str, Any]]] = None

    def list_native_schedules(self, *, room_id: str, seat_handle: str, profile: str = "") -> List[Dict[str, Any]]:
        """Read Hermes' per-profile schedule inventory without exposing prompts or delivery settings."""
        root = _hermes_root()
        if profile and profile not in ("default", "hermes"):
            if not _PROFILE_NAME_RE.fullmatch(profile):
                raise ValueError("Invalid Hermes schedule profile.")
            root = root / "profiles" / profile
        try:
            with (root / "cron" / "jobs.json").open("rb") as stream:
                raw = stream.read(4 * 1024 * 1024 + 1)
        except FileNotFoundError:
            return []
        if len(raw) > 4 * 1024 * 1024:
            raise ValueError("Hermes schedule inventory exceeds the scan limit.")
        payload = json.loads(raw.decode("utf-8-sig"))
        jobs = payload.get("jobs") if isinstance(payload, dict) else payload
        if isinstance(jobs, dict):
            jobs = list(jobs.values())
        if not isinstance(jobs, list):
            raise ValueError("Invalid Hermes schedule inventory.")
        rows = []
        for job in jobs:
            if not isinstance(job, dict):
                raise ValueError("Invalid Hermes schedule record.")
            if not job.get("enabled", True) or job.get("state") in ("paused", "completed"):
                continue
            timing = job.get("schedule")
            if not isinstance(timing, dict):
                raise ValueError("Unrecognized Hermes schedule timing.")
            due = job.get("next_run_at") or timing.get("run_at")
            expr = timing.get("expr") or timing.get("run_at") or timing.get("display")
            if not expr:
                raise ValueError("Unrecognized Hermes schedule timing.")
            rows.append({"room_id": room_id, "seat_handle": seat_handle, "execution_owner": "provider:hermes",
                         "expr": expr, "next_run_at": due})
        return rows

    def probe_capabilities(self, *, force_refresh: bool = False) -> Dict[str, Any]:
        """Verify local Hermes CLI stream-json / ACP / goal capabilities before unlocking native controls (P1-C4)."""
        if self._probed_caps is not None and not force_refresh:
            return dict(self._probed_caps)
        cli = self._hermes_bin or find_hermes_bin()
        caps: Dict[str, Any] = {
            "provider": "hermes",
            "available": bool(cli),
            "supports_stream_json": False,
            "supports_acp": False,
            "supports_native_goal": False,
            "supports_warm_followup": False,
            "supports_mid_turn_steering": False,
        }
        if cli:
            p_chat = run_probe([cli, "chat", "--help"], driver=_DRIVER, timeout=6, runner=subprocess.run)
            if p_chat is not None:
                out_chat = (p_chat.stdout or "") + (p_chat.stderr or "")
                caps["supports_stream_json"] = "stream-json" in out_chat
            p_acp = run_probe([cli, "acp", "--check"], driver=_DRIVER, timeout=6, runner=subprocess.run)
            caps["supports_acp"] = p_acp is not None and p_acp.returncode == 0
        self._probed_caps = dict(caps)
        return caps

    def resolve_access_policy(self, access_mode: str) -> Dict[str, Any]:
        return resolve_hermes_access_policy(access_mode)

    def is_available(self) -> bool:
        return bool(self._hermes_bin or find_hermes_bin())

    def health(self) -> Dict[str, Any]:
        cli = self._hermes_bin or find_hermes_bin()
        return {"available": bool(cli), "binary": cli}

    def catalog_signature(self) -> str:
        """Fast mtime+size signature over Hermes configs and provider model caches (< 1 ms)."""
        root = _hermes_root()
        parts: List[str] = [str(root)]
        files: List[Tuple[str, Path]] = [
            ("config.yaml", root / "config.yaml"),
            ("provider_models_cache.json", root / "provider_models_cache.json"),
        ]
        profiles_dir = root / "profiles"
        if profiles_dir.is_dir():
            try:
                for entry in sorted(profiles_dir.iterdir()):
                    if entry.is_dir() and _PROFILE_NAME_RE.fullmatch(entry.name):
                        parts.append(f"p/{entry.name}")
                        files.append((f"p/{entry.name}/config.yaml", entry / "config.yaml"))
                        files.append((f"p/{entry.name}/cache.json", entry / "provider_models_cache.json"))
            except OSError:
                logger.debug("could not list Hermes profiles for the catalog signature", exc_info=True)
        for rel, path in files:
            try:
                st = path.stat()
                parts.append(f"{rel}:{st.st_mtime_ns}:{st.st_size}")
            except OSError:
                logger.debug("could not stat a Hermes profile file for the catalog signature", exc_info=True)
        return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:16]

    def list_seats(self) -> List[Dict[str, Any]]:
        root = _hermes_root()
        if not root.is_dir() and not self.is_available():
            return []
        root_cfg = _parse_hermes_config(root / "config.yaml")
        seats: List[Dict[str, Any]] = [
            {
                "handle": "hermes",
                "kind": "hermes_profile",
                "target": "default",
                "model": root_cfg["default_model"],
                "provider": root_cfg["default_provider"],
                "available": self.is_available(),
            }
        ]
        profiles_dir = root / "profiles"
        if profiles_dir.is_dir():
            try:
                for entry in sorted(profiles_dir.iterdir()):
                    if entry.is_dir() and _PROFILE_NAME_RE.fullmatch(entry.name):
                        p_cfg = _parse_hermes_config(entry / "config.yaml")
                        seats.append(
                            {
                                "handle": entry.name,
                                "kind": "hermes_profile",
                                "target": entry.name,
                                "model": p_cfg["default_model"],
                                "provider": p_cfg["default_provider"],
                                "available": self.is_available(),
                            }
                        )
            except OSError:
                logger.debug("could not list Hermes profiles for seats", exc_info=True)
        return seats

    def list_models(self, *, force_refresh: bool = False) -> List[Dict[str, Any]]:
        sig = self.catalog_signature()
        with self._catalog_lock:
            if not force_refresh and self._cached_models is not None and self._cached_sig == sig:
                return [dict(m, efforts=list(m["efforts"])) for m in self._cached_models]

        root = _hermes_root()
        models: List[Dict[str, Any]] = []
        seen_keys: set[Tuple[str, str, str]] = set()

        # 1. Profile defaults (root + ~/.hermes/profiles/*)
        profile_configs: List[Tuple[str, Path, Dict[str, Any]]] = []
        if root.is_dir() or self.is_available():
            root_cfg = _parse_hermes_config(root / "config.yaml")
            profile_configs.append(("default", root, root_cfg))
            profiles_dir = root / "profiles"
            if profiles_dir.is_dir():
                try:
                    for entry in sorted(profiles_dir.iterdir()):
                        if entry.is_dir() and _PROFILE_NAME_RE.fullmatch(entry.name):
                            profile_configs.append((entry.name, entry, _parse_hermes_config(entry / "config.yaml")))
                except OSError:
                    logger.debug("could not list Hermes profiles for models", exc_info=True)

        for prof_name, _prof_dir, cfg in profile_configs:
            res_model = str(cfg.get("default_model") or "")
            res_prov = str(cfg.get("default_provider") or "")
            short_res = _short_model_label(res_model)
            key = (prof_name, "", "")
            if key in seen_keys:
                continue
            seen_keys.add(key)
            prof_label = "default" if prof_name == "default" else prof_name
            display = f"{prof_label} ({short_res})" if short_res else prof_label
            entry: Dict[str, Any] = {
                "id": "",
                "profile": prof_name,
                "hermesProvider": "",
                "group": "Profiles",
                "groupKind": "profile",
                "displayName": display,
                "defaultEffort": "medium",
                "efforts": list(HERMES_EFFORTS),
            }
            if res_model:
                entry["resolvedModel"] = short_res
            if res_prov:
                entry["resolvedProvider"] = res_prov
            models.append(entry)

        # 2. User-defined `providers:` in config.yaml and profiles/*/config.yaml
        for prof_name, _prof_dir, cfg in profile_configs:
            for prov in cfg.get("providers") or []:
                pid = str(prov.get("id") or "").strip()
                if not pid or not _is_valid_hermes_provider_id(pid):
                    continue
                pname = str(prov.get("name") or pid).strip()
                group_lbl = pname if prof_name == "default" else f"{pname} ({prof_name})"
                for mid in prov.get("models") or []:
                    mid_s = str(mid or "").strip()
                    if not mid_s or not _is_valid_hermes_model_id(mid_s):
                        continue
                    key = (prof_name, pid, mid_s)
                    if key in seen_keys:
                        continue
                    seen_keys.add(key)
                    models.append(
                        {
                            "id": mid_s,
                            "profile": prof_name,
                            "hermesProvider": pid,
                            "group": group_lbl,
                            "groupKind": "custom",
                            "displayName": _short_model_label(mid_s),
                            "defaultEffort": "medium",
                            "efforts": list(HERMES_EFFORTS),
                        }
                    )

        # 3. Live-cached built-in/OAuth providers in `provider_models_cache.json`
        for prof_name, prof_dir, _cfg in profile_configs:
            for pid, cached_models in _load_provider_models_cache(prof_dir / "provider_models_cache.json"):
                if not _is_valid_hermes_provider_id(pid):
                    continue
                group_lbl = pid if prof_name == "default" else f"{pid} ({prof_name})"
                for mid_s in cached_models:
                    if not _is_valid_hermes_model_id(mid_s):
                        continue
                    key = (prof_name, pid, mid_s)
                    if key in seen_keys:
                        continue
                    seen_keys.add(key)
                    models.append(
                        {
                            "id": mid_s,
                            "profile": prof_name,
                            "hermesProvider": pid,
                            "group": group_lbl,
                            "groupKind": "cached",
                            "displayName": _short_model_label(mid_s),
                            "defaultEffort": "medium",
                            "efforts": list(HERMES_EFFORTS),
                        }
                    )

        result = models or [
            {
                "id": "",
                "profile": "default",
                "hermesProvider": "",
                "group": "Profiles",
                "groupKind": "profile",
                "displayName": "Hermes Default",
                "defaultEffort": "medium",
                "efforts": list(HERMES_EFFORTS),
            }
        ]
        with self._catalog_lock:
            self._cached_sig = sig
            self._cached_models = [dict(m, efforts=list(m["efforts"])) for m in result]
        return result

    def cancel(self, key: str) -> bool:
        with self._procs_lock:
            proc = self._active_procs.get(key)
            if proc is None or proc.poll() is not None:
                return False
            self._cancelled_keys.add(key)
        return terminate_tree(proc, grace=1.5)

    def close(self) -> None:
        """Terminate every in-flight provider process tree (server shutdown)."""
        with self._procs_lock:
            procs = list(self._active_procs.items())
            for key, _proc in procs:
                self._cancelled_keys.add(key)
        # Synchronous escalation: a daemon reaper thread would die with the interpreter at shutdown.
        for _key, proc in procs:
            terminate_tree(proc, grace=1.5, wait=True)

    def run_turn(
        self,
        prompt: str,
        *,
        run_key: str = "",
        workspace_path: str = "",
        profile: Optional[str] = None,
        hermes_provider: Optional[str] = None,
        model: Optional[str] = None,
        effort: Optional[str] = None,
        access_mode: str = "read-only",
        session_id: Optional[str] = None,
        timeout: int = 1800,
        idle_timeout: int = 600,
        max_timeout: Optional[int] = None,
        on_delta: Optional[DeltaCallback] = None,
        on_thinking: Optional[DeltaCallback] = None,
        on_status: Optional[StatusCallback] = None,
        on_session_bound: Optional[Callable[[str, str], None]] = None,
        on_context_delivered: Optional[Callable[[], None]] = None,
    ) -> Dict[str, Any]:
        turn_locale = current_locale()
        cli = self._hermes_bin or find_hermes_bin()
        if not cli:
            raise RuntimeError(t("hermes.not_found", turn_locale))

        session_id = validate_resume_id(session_id, "Hermes", locale=turn_locale) or None
        clean_profile = None if (not profile or profile in ("default", "hermes")) else validate_cli_token(profile, "profile")
        clean_provider = validate_cli_token(hermes_provider, "provider") if (hermes_provider or "").strip() else None
        clean_model = _validate_hermes_model_token(model) if (model or "").strip() else None
        clean_effort = (effort or "").strip().lower()
        if clean_effort not in HERMES_EFFORTS:
            clean_effort = ""
        clean_prompt = redact_text(prompt)

        mode_norm = (access_mode or "read-only").strip().lower()
        policy = self.resolve_access_policy(mode_norm)
        if policy.get("blocked"):
            raise PermissionError(t(policy.get("reason_key") or "policy.hermes_read_only_unavailable", turn_locale))
        ws = workspace_path if workspace_path and Path(workspace_path).is_dir() else ""
        eff_timeout = max(1, int(timeout))
        eff_idle = 0 if (idle_timeout is not None and int(idle_timeout) <= 0) else max(1, min(int(idle_timeout), eff_timeout))

        cmd: List[str] = [cli]
        if clean_profile:
            cmd.extend(["-p", clean_profile])
        cmd.extend(["chat", "--query-file", "-", "-Q", "--format", "stream-json"])
        if ws:
            cmd.extend(["--in", ws])
        if clean_provider:
            cmd.extend(["--provider", clean_provider])
        if clean_model:
            cmd.append(f"--model={clean_model}")
        if clean_effort:
            cmd.extend(["--reasoning", clean_effort])
        if session_id:
            cmd.append(f"--resume={session_id}")
        # Only explicit full-access reaches here; `--safe-mode` is troubleshooting only, never read-only.
        cmd.append("--yolo")

        proc = subprocess.Popen(
            cmd,
            cwd=ws or None,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            env=child_seat_env(_DRIVER),
            **popen_group_kwargs(),
        )
        if run_key:
            with self._procs_lock:
                self._cancelled_keys.discard(run_key)
                self._active_procs[run_key] = proc

        stderr_chunks: Deque[str] = collections.deque(maxlen=80)
        start_ts = time.monotonic()
        pd = ProgressDeadline(eff_timeout, eff_idle, max_timeout, now=start_ts)
        last_activity = [start_ts]
        timeout_reason = [""]
        stop_watchdog = threading.Event()

        def _drain_stderr() -> None:
            if proc.stderr is None:
                return
            try:
                for ln in proc.stderr:
                    last_activity[0] = time.monotonic()
                    stderr_chunks.append(ln)
            except Exception:
                logger.debug("Hermes stderr drain stopped on error", exc_info=True)

        def _watchdog() -> None:
            while not stop_watchdog.wait(0.5):
                if proc.poll() is not None:
                    return
                now = time.monotonic()
                t_kind, t_lim, ext_info = pd.check(now, last_activity[0])
                if ext_info is not None and on_status is not None:
                    try:
                        on_status(ProgressDeadline.format_extension("Hermes", ext_info))
                    except Exception:
                        if _LOG_LIMITER.allow("Hermes deadline status callback failed"):
                            logger.debug("Hermes deadline status callback failed", exc_info=True)
                if t_kind == "total":
                    timeout_reason[0] = t("hermes.timeout_total", turn_locale, timeout=t_lim)
                    terminate_tree(proc)
                    return
                if t_kind == "idle":
                    timeout_reason[0] = t("hermes.timeout_idle", turn_locale, idle=t_lim)
                    terminate_tree(proc)
                    return

        err_thread = threading.Thread(target=_drain_stderr, daemon=True)
        err_thread.start()
        wd_thread = threading.Thread(target=_watchdog, daemon=True, name="concile-hermes-watchdog")
        wd_thread.start()

        text_parts: List[str] = []
        thought_parts: List[str] = []
        final_text = ""
        execution_started = False
        delivered_emitted = False

        def _mark_delivered() -> None:
            nonlocal execution_started, delivered_emitted
            execution_started = True
            if not delivered_emitted:
                delivered_emitted = True
                if on_context_delivered is not None:
                    on_context_delivered()
        result_error = ""
        result_status = ""
        detected_sid = session_id or ""
        bound_sid = ""
        detected_model = clean_model or (clean_profile or "hermes")
        last_delta_cb = 0.0
        last_think_cb = 0.0

        try:
            assert proc.stdin is not None
            try:
                proc.stdin.write(clean_prompt)
                proc.stdin.close()
            except (BrokenPipeError, OSError):
                # CLI exited early (bad flag, auth error): fall through and surface its stderr.
                logger.debug("could not write the prompt to Hermes stdin", exc_info=True)

            assert proc.stdout is not None
            for raw_line in proc.stdout:
                last_activity[0] = time.monotonic()
                if timeout_reason[0]:
                    break
                line = raw_line.strip()
                if not line:
                    continue
                if not line.startswith("{"):
                    if line.startswith("Session:"):
                        cand = line.split(":", 1)[1].strip()
                        if cand:
                            detected_sid = cand
                            if detected_sid != bound_sid:
                                bound_sid = detected_sid
                                if on_session_bound is not None:
                                    on_session_bound(detected_sid, "hermes_stream_json")
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    if _LOG_LIMITER.allow("Hermes emitted a non-JSON line; skipping it"):
                        logger.debug("Hermes emitted a non-JSON line; skipping it", exc_info=True)
                    continue
                if not isinstance(obj, dict):
                    continue

                mtype = str(obj.get("type") or "")
                if obj.get("session_id"):
                    detected_sid = str(obj["session_id"]).strip()
                    if detected_sid and detected_sid != bound_sid:
                        bound_sid = detected_sid
                        if on_session_bound is not None:
                            on_session_bound(detected_sid, "hermes_stream_json")
                if obj.get("model"):
                    detected_model = str(obj["model"])

                if mtype == "text":
                    _mark_delivered()
                    chunk = str(obj.get("text") or "")
                    if chunk:
                        text_parts.append(chunk)
                        now = time.monotonic()
                        if on_delta is not None and (now - last_delta_cb >= 0.15):
                            last_delta_cb = now
                            try:
                                on_delta("".join(text_parts), chunk)
                            except Exception:
                                if _LOG_LIMITER.allow("Hermes on_delta callback failed"):
                                    logger.debug("Hermes on_delta callback failed", exc_info=True)
                elif mtype in ("thinking", "reasoning"):
                    _mark_delivered()
                    chunk = str(obj.get("text") or obj.get("thinking") or "")
                    if chunk:
                        thought_parts.append(chunk)
                        now = time.monotonic()
                        if on_thinking is not None and (now - last_think_cb >= 0.2):
                            last_think_cb = now
                            try:
                                on_thinking("".join(thought_parts), chunk)
                            except Exception:
                                if _LOG_LIMITER.allow("Hermes on_thinking callback failed"):
                                    logger.debug("Hermes on_thinking callback failed", exc_info=True)
                elif "tool" in mtype:
                    _mark_delivered()
                    if on_status is not None:
                        tname = str(obj.get("name") or obj.get("tool") or mtype)
                        try:
                            on_status(f"Hermes: {tname}")
                        except Exception:
                            if _LOG_LIMITER.allow("Hermes tool status callback failed"):
                                logger.debug("Hermes tool status callback failed", exc_info=True)
                elif mtype == "error":
                    result_error = str(obj.get("error") or obj.get("message") or obj.get("text") or "Hermes error")
                    result_status = "error"
                elif mtype == "result":
                    r_stat = str(obj.get("status") or "").strip().lower()
                    if r_stat:
                        result_status = r_stat
                    if obj.get("is_error") or obj.get("error") or r_stat in ("error", "failed", "interrupted", "cancelled"):
                        result_error = str(obj.get("error") or obj.get("message") or r_stat or "Hermes result error")
                    if isinstance(obj.get("text"), str) and obj["text"].strip():
                        final_text = obj["text"].strip()

            reap_after_stream(proc, timeout=10)
        finally:
            stop_watchdog.set()
            # Also reaps leftover process-group members after the leader exited (F01).
            terminate_tree(proc, grace=2.0)
            was_cancelled = False
            if run_key:
                with self._procs_lock:
                    if self._active_procs.get(run_key) is proc:
                        self._active_procs.pop(run_key, None)
                    was_cancelled = run_key in self._cancelled_keys
                    self._cancelled_keys.discard(run_key)
            err_thread.join(timeout=1.0)
            wd_thread.join(timeout=1.0)

        combined_text = (final_text or "".join(text_parts)).strip()
        combined_thinking = "".join(thought_parts).strip()
        redacted_partial = truncate_text(redact_text(combined_text), 120_000) if combined_text else ""
        redacted_thinking = truncate_text(redact_text(combined_thinking), 16_000) if combined_thinking else ""
        if on_delta is not None and combined_text:
            try:
                on_delta(combined_text, "")
            except Exception:
                if _LOG_LIMITER.allow("Hermes final on_delta callback failed"):
                    logger.debug("Hermes final on_delta callback failed", exc_info=True)
        if on_thinking is not None and combined_thinking:
            try:
                on_thinking(combined_thinking, "")
            except Exception:
                if _LOG_LIMITER.allow("Hermes final on_thinking callback failed"):
                    logger.debug("Hermes final on_thinking callback failed", exc_info=True)

        if was_cancelled:
            raise TurnCancelledError(
                t("hermes.cancelled", turn_locale),
                partial_text=redacted_partial,
                partial_thinking=redacted_thinking,
                thread_id=detected_sid,
            )
        if timeout_reason[0]:
            raise TurnTimeoutError(
                timeout_reason[0],
                partial_text=redacted_partial,
                partial_thinking=redacted_thinking,
                thread_id=detected_sid,
            )

        if proc.returncode != 0 or result_error:
            err_str = redact_text((result_error or "".join(stderr_chunks)).strip())[:800]
            if (
                session_id
                and not execution_started
                and not redacted_partial
                and not redacted_thinking
                and is_session_not_found_error(err_str, expected_session_id=session_id)
            ):
                raise SessionResumeError(t("error.session_not_found", turn_locale, provider="Hermes", id=session_id, detail=err_str))
            term_status = "interrupted" if result_status in ("interrupted", "cancelled") else "error"
            msg = (
                f"hermes CLI exited {proc.returncode}: {err_str or 'no output'}"
                if proc.returncode != 0
                else f"hermes CLI error: {err_str}"
            )
            raise TurnExecutionError(
                msg,
                partial_text=redacted_partial,
                partial_thinking=redacted_thinking,
                thread_id=detected_sid,
                terminal_status=term_status,
                exit_code=proc.returncode,
            )

        return {
            "transport": "hermes_stream_json",
            "thread_id": detected_sid,
            "session_id": detected_sid,
            "model": detected_model,
            "effort": clean_effort,
            "thinking": redacted_thinking,
            "response": redacted_partial,
        }
