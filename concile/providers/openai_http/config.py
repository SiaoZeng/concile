"""Instance config of the OpenAI-compatible HTTP driver: validation and the base-URL security policy.

Schema (`provider_instances.config_json`):

* `base_url` (required): `http(s)://host[:port][/path]` of the OpenAI-compatible API root, e.g.
  `http://127.0.0.1:8013/v1`; requests go to `<base_url>/models` and `<base_url>/chat/completions`. No
  user info (credentials belong in `api_key_ref`), query or fragment.
* `api_key_ref` (optional): a secret REFERENCE (`env:NAME` or `keychain:SERVICE:ACCOUNT`), never a literal key.
  It is resolved when the instance is bound and sent only as `Authorization: Bearer ...` at request time.
* `default_model` (optional): model id when the seat names none (else the first listed model).
* `headers` (optional): extra NON-secret request headers; authentication-like names are refused.
* `allow_insecure_http` (default false): plain `http` is accepted for loopback hosts only, because on any
  other host the prompt (room transcript, workspace excerpts) and the bearer key would cross the network in
  clear text. A LAN endpoint without TLS needs this explicit opt-in.
* `connect_timeout_s` (default 10): TCP/TLS connect timeout and the read timeout of the model listing.

Imports no other provider module at load time: `providers.drivers` imports this module while `proc_utils`
(which `providers.env` needs) is still initializing.
"""

from __future__ import annotations

import ipaddress
import math
import re
from typing import Any, Dict, Mapping, Tuple
from urllib.parse import urlsplit, urlunsplit

from concile.redaction import redact_text

DRIVER_KIND = "openai_http"
# Declarative config schema (`drivers.ConfigField` keyword arguments; plain data because `providers.drivers`
# imports this module): the single source of `CONFIG_KEYS` and of the instance editor form.
CONFIG_SCHEMA: Tuple[Mapping[str, Any], ...] = (
    {"name": "base_url", "kind": "url", "required": True, "label_key": "instance.field.base_url",
     "help_key": "instance.help.base_url"},
    {"name": "api_key_ref", "kind": "ref", "label_key": "instance.field.api_key", "help_key": "instance.help.api_key_ref"},
    {"name": "default_model", "kind": "text", "label_key": "instance.field.default_model",
     "help_key": "instance.help.default_model"},
    {"name": "headers", "kind": "headers", "label_key": "instance.field.headers", "help_key": "instance.help.headers"},
    {"name": "allow_insecure_http", "kind": "bool", "label_key": "instance.field.allow_insecure_http",
     "help_key": "instance.help.allow_insecure_http"},
    {"name": "connect_timeout_s", "kind": "int", "label_key": "instance.field.connect_timeout_s",
     "help_key": "instance.help.connect_timeout_s"},
)
CONFIG_KEYS: Tuple[str, ...] = tuple(str(field["name"]) for field in CONFIG_SCHEMA)
DEFAULT_CONNECT_TIMEOUT_S = 10.0
MIN_CONNECT_TIMEOUT_S = 1.0
MAX_CONNECT_TIMEOUT_S = 120.0
MAX_URL_CHARS = 2048
MAX_MODEL_CHARS = 200
MAX_HEADERS = 16
MAX_HEADER_VALUE_CHARS = 1024

_HEADER_NAME_RE = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]{1,64}")  # RFC 9110 token, use with fullmatch
# Header names that would carry credentials or session state: refused, secrets go through `api_key_ref`.
_SECRET_HEADER_RE = re.compile(r"(?i)(auth|cookie|key|token|secret|password|passwd|credential|session|signature)")
# Headers the driver sets itself, or hop-by-hop / framing headers a config must not override.
_RESERVED_HEADERS = frozenset({"accept", "connection", "content-length", "content-type", "host", "keep-alive",
                               "proxy-connection", "te", "trailer", "transfer-encoding", "upgrade", "user-agent"})
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")


def default_config() -> Dict[str, Any]:
    return {"base_url": "", "api_key_ref": "", "default_model": "", "headers": {}, "allow_insecure_http": False,
            "connect_timeout_s": DEFAULT_CONNECT_TIMEOUT_S}


def is_loopback_host(host: str) -> bool:
    """`localhost` or a loopback IP literal (127.0.0.0/8, ::1). Names other than `localhost` never count."""
    name = str(host or "").strip().lower().rstrip(".")
    if name == "localhost":
        return True
    try:
        return ipaddress.ip_address(name).is_loopback
    except ValueError:
        return False


def validate_base_url(raw: Any, *, allow_insecure_http: bool) -> str:
    """The normalized base URL (no trailing slash); raises ValueError naming the rule, never echoing secrets."""
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError(f"{DRIVER_KIND}: base_url is required (e.g. http://127.0.0.1:8013/v1)")
    url = raw.strip()
    if len(url) > MAX_URL_CHARS or _CONTROL_RE.search(url) or any(ch.isspace() for ch in url):
        raise ValueError(f"{DRIVER_KIND}: base_url must be a single URL of at most {MAX_URL_CHARS} characters")
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https"):
        raise ValueError(f"{DRIVER_KIND}: base_url must use http or https")
    if "@" in parts.netloc:
        raise ValueError(f"{DRIVER_KIND}: base_url must not contain credentials; use an `api_key_ref` reference")
    host = parts.hostname
    if not host:
        raise ValueError(f"{DRIVER_KIND}: base_url needs a host")
    try:
        port = parts.port  # ValueError outside 0-65535 or not a number
    except ValueError:
        port = 0
    if port == 0:
        raise ValueError(f"{DRIVER_KIND}: base_url has an invalid port")
    if parts.query or parts.fragment:
        raise ValueError(f"{DRIVER_KIND}: base_url must not have a query or fragment")
    if scheme == "http" and not is_loopback_host(host) and not allow_insecure_http:
        raise ValueError(f"{DRIVER_KIND}: plain http is only allowed for loopback hosts (localhost, 127.0.0.1, ::1); "
                         "use https or set allow_insecure_http explicitly")
    return urlunsplit((scheme, parts.netloc, parts.path.rstrip("/"), "", ""))


def _validate_api_key_ref(raw: Any) -> str:
    if raw in (None, ""):
        return ""
    # Lazy: `providers.env` imports `proc_utils`, which imports `providers.drivers`, which imports this module.
    from concile.providers.env import SecretRefError, parse_ref

    try:
        parse_ref(raw)
    except SecretRefError:
        raise ValueError(f"{DRIVER_KIND}: api_key_ref must be a secret reference (env:NAME or keychain:SERVICE:ACCOUNT); "
                         "literal keys are never stored") from None
    return str(raw)


def _validate_headers(raw: Any) -> Dict[str, str]:
    if raw in (None, ""):
        return {}
    if not isinstance(raw, Mapping) or len(raw) > MAX_HEADERS:
        raise ValueError(f"{DRIVER_KIND}: headers must be an object of at most {MAX_HEADERS} entries")
    out: Dict[str, str] = {}
    seen = set()
    for name, value in raw.items():
        if not isinstance(name, str) or not _HEADER_NAME_RE.fullmatch(name):
            raise ValueError(f"{DRIVER_KIND}: header names must be HTTP tokens of at most 64 characters")
        lowered = name.lower()
        if lowered in seen:
            raise ValueError(f"{DRIVER_KIND}: header `{name}` is defined twice")
        seen.add(lowered)
        if lowered in _RESERVED_HEADERS:
            raise ValueError(f"{DRIVER_KIND}: header `{name}` is set by Concile and cannot be configured")
        if _SECRET_HEADER_RE.search(name):
            raise ValueError(f"{DRIVER_KIND}: header `{name}` looks like a credential; use the `api_key_ref` reference")
        if not isinstance(value, str) or len(value) > MAX_HEADER_VALUE_CHARS or _CONTROL_RE.search(value):
            raise ValueError(f"{DRIVER_KIND}: header `{name}` needs a single-line string value of at most "
                             f"{MAX_HEADER_VALUE_CHARS} characters")
        if redact_text(value) != value:
            raise ValueError(f"{DRIVER_KIND}: header `{name}` looks like it carries a secret; use the `api_key_ref` reference")
        out[name] = value
    return dict(sorted(out.items()))


def _validate_timeout(raw: Any) -> float:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not math.isfinite(raw):
        raise ValueError(f"{DRIVER_KIND}: connect_timeout_s must be a number")
    value = float(raw)
    if not MIN_CONNECT_TIMEOUT_S <= value <= MAX_CONNECT_TIMEOUT_S:
        raise ValueError(f"{DRIVER_KIND}: connect_timeout_s must be between {MIN_CONNECT_TIMEOUT_S:.0f} "
                         f"and {MAX_CONNECT_TIMEOUT_S:.0f} seconds")
    return value


def validate_config(config: Mapping[str, Any]) -> Dict[str, Any]:
    """The complete normalized config (defaults filled in); raises ValueError with a curated message."""
    if not isinstance(config, Mapping):
        raise ValueError(f"{DRIVER_KIND}: config must be a JSON object")
    unknown = sorted(str(k) for k in config if k not in CONFIG_KEYS)
    if unknown:
        raise ValueError(f"{DRIVER_KIND}: unknown config keys {unknown}")
    merged = {**default_config(), **dict(config)}
    insecure = merged["allow_insecure_http"]
    if not isinstance(insecure, bool):
        raise ValueError(f"{DRIVER_KIND}: allow_insecure_http must be a boolean")
    model = merged["default_model"]
    if model is None:
        model = ""
    if not isinstance(model, str) or len(model) > MAX_MODEL_CHARS or _CONTROL_RE.search(model):
        raise ValueError(f"{DRIVER_KIND}: default_model must be a single-line string of at most {MAX_MODEL_CHARS} "
                         "characters")
    return {
        "base_url": validate_base_url(merged["base_url"], allow_insecure_http=insecure),
        "api_key_ref": _validate_api_key_ref(merged["api_key_ref"]),
        "default_model": model.strip(),
        "headers": _validate_headers(merged["headers"]),
        "allow_insecure_http": insecure,
        "connect_timeout_s": _validate_timeout(merged["connect_timeout_s"]),
    }
