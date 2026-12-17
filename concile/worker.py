"""Detached single-owner Concile worker over private UDS and D6 web-session auth.

Implements Spec v2 D1, D6, P0-B2, and S1 using pure Python 3.9+ standard library:
- One long-lived worker per canonical `data_dir`, serialized by `fcntl.flock` on
  `<data_dir>/run/worker.lock` (directory `0700`, socket/metadata `0600`, symlinks rejected).
- Strict `worker/handshake` verifying canonical `data_dir` and `WORKER_PROTOCOL_VERSION`
  without killing or replacing an incompatible live worker.
- Private UDS-only `auth/mint_capability` issuing short-lived single-use capabilities
  exchanged over loopback `POST /api/session/exchange` for a worker-boot-bound web session.
- `worker/status`, `worker/drain`, `worker/ensure_http`, and `worker/shutdown` owner controls.
"""

from __future__ import annotations

import errno
import fcntl
import hashlib
import hmac
import json
import os
import secrets
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Dict, Optional, Union

from concile.http_transport import SERVER_VERSION, make_http_server
from concile.log import LOG_MAX_BYTES, RateLimiter, critical_error_counts, get_logger, owner_log_file
from concile.redaction import redact_text

logger = get_logger(__name__)
_LOG_LIMITER = RateLimiter(30.0)

WORKER_PROTOCOL_VERSION = 2
DEFAULT_CAPABILITY_TTL_S = 90.0
DEFAULT_SESSION_TTL_S = 43_200.0
_MAX_RPC_LINE_BYTES = 16_000_000
_UNIX_PATH_SAFE_LIMIT = 100  # macOS `sun_path` max is 104 bytes including NUL

_REPO_ROOT = Path(__file__).resolve().parent.parent


def compute_code_fingerprint(root: Optional[Path] = None) -> str:
    """Cheap fingerprint of the Python runtime sources (names, sizes, mtimes).

    The detached worker records the fingerprint of the code it was started from. A proxy started
    after an upgrade (``git pull`` / plugin update) sees a different fingerprint and can replace an
    idle stale worker instead of silently serving new UI bundles against old backend code.
    """
    base = root or _REPO_ROOT
    digest = hashlib.sha256(SERVER_VERSION.encode("utf-8"))
    package = base / "concile"
    # Every runtime file of the package, subpackages (e.g. `concile/providers/`) and their data files
    # (e.g. `compat.json`) included; relative paths keep equally named files in subpackages apart.
    runtime = sorted(
        path for path in package.rglob("*")
        if path.suffix in (".py", ".json", ".svg") and "__pycache__" not in path.parts and path.is_file()
    )
    candidates = [base / "concile_server.py", *runtime]
    for path in candidates:
        try:
            st = path.stat()
        except OSError:
            logger.debug("code fingerprint: cannot stat a source file; skipping it", exc_info=True)
            continue
        rel = path.relative_to(base).as_posix()
        digest.update(f"{rel}:{st.st_size}:{st.st_mtime_ns};".encode("utf-8"))
    return digest.hexdigest()[:24]


# Fingerprint of the code THIS process was started from (captured once at import time).
CODE_FINGERPRINT = compute_code_fingerprint()


class WorkerError(RuntimeError):
    """Base error for Concile worker transport / lifecycle failures."""


class WorkerIncompatibleError(WorkerError):
    """Raised when a live worker's protocol version or canonical data_dir does not match."""


class WorkerAlreadyRunningError(WorkerError):
    """Raised when attempting to bypass or double-start a live worker for the same data_dir."""


class WorkerDrainingError(WorkerError):
    """Raised when a mutating dispatch is attempted while the worker is draining."""


def canonical_data_dir(data_dir: Union[str, Path]) -> Path:
    p = Path(data_dir).expanduser()
    try:
        return p.resolve()
    except OSError:
        return p.absolute()


def _check_not_symlink(path: Path, label: str) -> None:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return
    if stat.S_ISLNK(st.st_mode):
        raise WorkerError(f"Refusing symlink for {label}: {path}")


def _rotate_worker_log(log_path: Path, max_bytes: int = LOG_MAX_BYTES) -> None:
    """Move an oversized raw-stderr capture to ``<name>.1`` before a new worker appends to it.

    Callers hold ``run/startup.lock``, so no other spawner rotates concurrently. A still-exiting
    old worker keeps writing to its open descriptor, which now points at the ``.1`` file.
    """
    _check_not_symlink(log_path, "worker log")
    try:
        st = os.lstat(log_path)
    except FileNotFoundError:
        return
    if not stat.S_ISREG(st.st_mode) or st.st_size <= max_bytes:
        return
    backup = log_path.with_name(log_path.name + ".1")
    _check_not_symlink(backup, "worker log backup")
    try:
        os.replace(log_path, backup)
    except OSError:
        logger.warning("rotating %s failed; appending to the oversized file", log_path, exc_info=True)


def ensure_private_dir(path: Path) -> Path:
    """Create or verify a user-private `0700` directory, refusing symlinks and foreign owners."""
    _check_not_symlink(path, "private directory")
    path.mkdir(parents=True, exist_ok=True)
    _check_not_symlink(path, "private directory")
    st = os.lstat(path)
    if not stat.S_ISDIR(st.st_mode):
        raise WorkerError(f"Expected directory at {path}")
    if hasattr(os, "getuid") and st.st_uid != os.getuid():
        raise WorkerError(f"Refusing directory owned by another user: {path}")
    os.chmod(path, 0o700)
    return path


def _short_socket_dir() -> Path:
    """Short user-private directory fallback when `<data_dir>/run/worker.sock` exceeds AF_UNIX limit."""
    uid = os.getuid() if hasattr(os, "getuid") else 0
    # Prefer `/private/tmp` on macOS (real dir, not symlink, ~28 bytes) over long `/var/folders/...`.
    if Path("/private/tmp").is_dir():
        base = Path("/private/tmp")
    elif Path("/tmp").is_dir() and not Path("/tmp").is_symlink():
        base = Path("/tmp")
    else:
        base = Path(tempfile.gettempdir()).resolve()
    return ensure_private_dir(base / f"concile-run-{uid}")


def resolve_socket_path(data_dir: Union[str, Path]) -> Path:
    canon = canonical_data_dir(data_dir)
    run_dir = ensure_private_dir(canon / "run")
    direct = run_dir / "worker.sock"
    if len(str(direct).encode("utf-8")) <= _UNIX_PATH_SAFE_LIMIT:
        return direct
    digest = hashlib.sha256(str(canon).encode("utf-8")).hexdigest()[:20]
    return _short_socket_dir() / f"w-{digest}.sock"


def worker_meta_path(data_dir: Union[str, Path]) -> Path:
    return canonical_data_dir(data_dir) / "run" / "worker.json"


def worker_lock_path(data_dir: Union[str, Path]) -> Path:
    return canonical_data_dir(data_dir) / "run" / "worker.lock"


def read_worker_meta(data_dir: Union[str, Path]) -> Optional[Dict[str, Any]]:
    meta_file = worker_meta_path(data_dir)
    try:
        _check_not_symlink(meta_file, "worker metadata")
        if not meta_file.is_file():
            return None
        raw = meta_file.read_text(encoding="utf-8", errors="replace")
        data = json.loads(raw)
        return data if isinstance(data, dict) else None
    except Exception:
        logger.debug("worker metadata unreadable or invalid; treating it as absent", exc_info=True)
        return None


def _write_private_json(path: Path, payload: Dict[str, Any]) -> None:
    _check_not_symlink(path, "private json file")
    ensure_private_dir(path.parent)
    tmp_name = f".{path.name}.{os.getpid()}.{secrets.token_hex(6)}.tmp"
    tmp_path = path.parent / tmp_name
    encoded = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    fd = os.open(str(tmp_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        os.write(fd, encoded)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.chmod(tmp_path, 0o600)
    os.replace(tmp_path, path)
    os.chmod(path, 0o600)


def _sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


class WebSessionManager:
    """In-memory, worker-boot-bound capability & web-session manager (Spec v2 D6).

    - Capabilities are minted ONLY over the private UDS (`auth/mint_capability`), stored
      solely as SHA-256 hashes, single-use, and short-lived.
    - Sessions are bound to the current worker's `boot_id`; worker restart rotates `boot_id`
      and invalidates all prior cookies/tokens automatically.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._boot_id: str = secrets.token_urlsafe(16)
        self._web_proof_key = secrets.token_bytes(32)
        self._capabilities: Dict[str, Dict[str, Any]] = {}
        self._sessions: Dict[str, Dict[str, Any]] = {}

    @property
    def boot_id(self) -> str:
        with self._lock:
            return self._boot_id

    def rotate_boot_id(self) -> str:
        """Rotate boot boundary and invalidate all issued capabilities and web sessions."""
        with self._lock:
            self._boot_id = secrets.token_urlsafe(16)
            self._web_proof_key = secrets.token_bytes(32)
            self._capabilities.clear()
            self._sessions.clear()
            return self._boot_id

    def _prune_locked(self, now: float) -> None:
        expired_caps = [k for k, v in self._capabilities.items() if v["expires_at"] <= now or v["boot_id"] != self._boot_id]
        for k in expired_caps:
            self._capabilities.pop(k, None)
        expired_sess = [k for k, v in self._sessions.items() if v["expires_at"] <= now or v["boot_id"] != self._boot_id]
        for k in expired_sess:
            self._sessions.pop(k, None)

    def mint_capability(self, *, ttl_seconds: float = DEFAULT_CAPABILITY_TTL_S) -> Dict[str, Any]:
        try:
            ttl = float(ttl_seconds)
        except (TypeError, ValueError):
            ttl = DEFAULT_CAPABILITY_TTL_S
        ttl = max(5.0, min(ttl, 300.0))
        raw_cap = secrets.token_urlsafe(32)
        cap_hash = _sha256_hex(raw_cap)
        now = time.time()
        expires_at = now + ttl
        with self._lock:
            self._prune_locked(now)
            # Bound memory even under pathological minting loops.
            if len(self._capabilities) > 1024:
                oldest_key = min(self._capabilities, key=lambda k: self._capabilities[k]["expires_at"])
                self._capabilities.pop(oldest_key, None)
            self._capabilities[cap_hash] = {
                "boot_id": self._boot_id,
                "created_at": now,
                "expires_at": expires_at,
            }
            boot_id = self._boot_id
        return {
            "capability": raw_cap,
            "boot_id": boot_id,
            "expires_at": expires_at,
        }

    def exchange_capability(
        self,
        capability: str,
        *,
        ttl_seconds: float = DEFAULT_SESSION_TTL_S,
        existing_session: str = "",
    ) -> Optional[Dict[str, Any]]:
        if not isinstance(capability, str):
            return None
        cleaned = capability.strip()
        if len(cleaned) < 16 or len(cleaned) > 512:
            return None
        try:
            ttl = float(ttl_seconds)
        except (TypeError, ValueError):
            ttl = DEFAULT_SESSION_TTL_S
        ttl = max(60.0, min(ttl, 86_400.0))
        cap_hash = _sha256_hex(cleaned)
        now = time.time()
        with self._lock:
            self._prune_locked(now)
            rec = self._capabilities.pop(cap_hash, None)
            if rec is None:
                return None
            if rec["boot_id"] != self._boot_id or rec["expires_at"] <= now:
                return None
            # Reuse this browser's session when opening a second authenticated tab.
            sess_token = existing_session if _sha256_hex(existing_session) in self._sessions else secrets.token_urlsafe(32)
            sess_hash = _sha256_hex(sess_token)
            expires_at = now + ttl
            if len(self._sessions) > 1024:
                oldest_key = min(self._sessions, key=lambda k: self._sessions[k]["expires_at"])
                self._sessions.pop(oldest_key, None)
            self._sessions[sess_hash] = {
                "boot_id": self._boot_id,
                "created_at": now,
                "expires_at": expires_at,
            }
            proof_key = self._web_proof_key
            boot_id = self._boot_id
        return {
            "session_token": sess_token,
            "session_proof": hmac.new(proof_key, sess_token.encode(), "sha256").hexdigest(),
            "boot_id": boot_id,
            "expires_at": expires_at,
        }

    def validate_session(self, token: Optional[str], proof: str) -> bool:
        if not isinstance(token, str):
            return False
        cleaned = token.strip()
        if len(cleaned) < 16 or len(cleaned) > 512:
            return False
        tok_hash = _sha256_hex(cleaned)
        now = time.time()
        with self._lock:
            rec = self._sessions.get(tok_hash)
            if rec is None:
                return False
            if rec["boot_id"] != self._boot_id or rec["expires_at"] <= now:
                self._sessions.pop(tok_hash, None)
                return False
            expected = hmac.new(self._web_proof_key, cleaned.encode(), "sha256").hexdigest()
            return isinstance(proof, str) and proof.isascii() and hmac.compare_digest(expected, proof)


def _request_id_of(msg: Dict[str, Any]) -> Any:
    """Return the JSON-RPC id of a (possibly enveloped) worker request."""
    inner = (msg.get("params") or {}).get("request") if isinstance(msg.get("params"), dict) else None
    if msg.get("method") in ("worker/mcp", "worker/control") and isinstance(inner, dict) and "id" in inner:
        return inner.get("id")
    return msg.get("id")


def _recv_json_line(sock: socket.socket) -> Optional[bytes]:
    buf = bytearray()
    while len(buf) < _MAX_RPC_LINE_BYTES:
        chunk = sock.recv(65536)
        if not chunk:
            return bytes(buf) if buf else None
        nl = chunk.find(b"\n")
        if nl != -1:
            buf.extend(chunk[:nl])
            return bytes(buf)
        buf.extend(chunk)
    raise WorkerError("UDS JSON-RPC frame exceeded maximum size")


def acquire_owner_lock(data_dir: Path, owner_id: str) -> int:
    """The open descriptor owns this data directory until its caller closes it."""
    lock_file = ensure_private_dir(data_dir / "run") / "worker.lock"
    fd = os.open(lock_file, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise WorkerAlreadyRunningError(f"Another Concile worker already owns data_dir: {data_dir}") from exc
        os.fchmod(fd, 0o600)
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()}\n{owner_id}\n".encode())
        return fd
    except BaseException:
        os.close(fd)
        raise


_CONTROL_METHODS = ("auth/mint_capability", "worker/ensure_http", "worker/drain", "worker/undrain", "worker/shutdown")


class WorkerServer:
    """Single-owner Concile worker accepting private UDS JSON-RPC and optional loopback HTTP."""

    def __init__(
        self,
        data_dir: Union[str, Path],
        server: Any,
        *,
        owner_fd: Optional[int] = None,
        http_host: Optional[str] = None,
        http_port: Optional[int] = None,
    ) -> None:
        self.data_dir = canonical_data_dir(data_dir)
        self.server = server
        self.worker_id = f"wkr_{secrets.token_hex(8)}"
        self.protocol_version = WORKER_PROTOCOL_VERSION
        self.http_host = http_host
        self.http_port = http_port
        self._external_owner_fd = owner_fd
        self._lock_fd: Optional[int] = None
        self._sock: Optional[socket.socket] = None
        self._socket_path: Optional[Path] = None
        self._httpd: Any = None
        self._http_thread: Optional[threading.Thread] = None
        self._http_url: str = ""
        self._http_lock = threading.Lock()
        self._accept_thread: Optional[threading.Thread] = None
        self._conn_sem = threading.BoundedSemaphore(64)
        self._stop_event = threading.Event()
        self._started = False
        self._started_at = 0.0

    def _status_payload(self) -> Dict[str, Any]:
        from concile.scheduler import scheduler_timezone_status  # the worker has it loaded; keeps the proxy light

        sched = getattr(getattr(self.server, "orch", None), "scheduler", None)
        sched_running = bool(sched.is_running()) if (sched is not None and callable(getattr(sched, "is_running", None))) else False
        return {
            "ok": True,
            "pid": os.getpid(),
            "worker_id": self.worker_id,
            "protocol_version": self.protocol_version,
            "server_version": SERVER_VERSION,
            "code_fingerprint": CODE_FINGERPRINT,
            "data_dir": str(self.data_dir),
            "socket_path": str(self._socket_path) if self._socket_path else "",
            "boot_id": self.server.session_manager.boot_id,
            "started_at": self._started_at,
            "http_url": self._http_url,
            "draining": bool(self.server.is_draining()),
            "scheduler_running": sched_running,
            "scheduler_timezone": scheduler_timezone_status(),
            "critical_error_counts": critical_error_counts(),
            "session_pool": self.server.orch.session_pool_metrics(),
            "log_file": owner_log_file() or "",
            **self.server.orch.ledger.worker_activity(),
        }

    def _write_meta(self) -> None:
        meta = {
            "pid": os.getpid(),
            "worker_id": self.worker_id,
            "protocol_version": self.protocol_version,
            "data_dir": str(self.data_dir),
            "socket_path": str(self._socket_path) if self._socket_path else "",
            "boot_id": self.server.session_manager.boot_id,
            "started_at": self._started_at,
            "http_url": self._http_url,
        }
        _write_private_json(worker_meta_path(self.data_dir), meta)

    def ensure_http(self, *, host: str = "127.0.0.1", port: int = 8787) -> Dict[str, Any]:
        """Start the loopback HTTP bridge inside this worker if not already running."""
        with self._http_lock:
            if self._httpd is not None:
                return {"ok": True, "http_url": self._http_url, "already_running": True}
            httpd = make_http_server(self.server, host=host, port=int(port))
            bound_port = int(httpd.server_address[1])
            self._httpd = httpd
            url_host = f"[{host}]" if ":" in host and not host.startswith("[") else host
            self._http_url = f"http://{url_host}:{bound_port}/"
            self._http_thread = threading.Thread(
                target=httpd.serve_forever,
                kwargs={"poll_interval": 0.25},
                daemon=True,
                name="concile-worker-http",
            )
            self._http_thread.start()
            self.server.warm_catalog()
            if self._started:
                self._write_meta()
            return {"ok": True, "http_url": self._http_url, "already_running": False}

    def start(self) -> Dict[str, Any]:
        if self._started:
            return self._status_payload()
        if self._external_owner_fd is None:
            self._lock_fd = acquire_owner_lock(self.data_dir, self.worker_id)
        try:
            sock_path = resolve_socket_path(self.data_dir)
            _check_not_symlink(sock_path, "worker socket")
            if sock_path.exists():
                sock_path.unlink()
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            # Restrict default umask window before bind; chmod enforces 0600 explicitly too.
            old_umask = os.umask(0o177)
            try:
                sock.bind(str(sock_path))
            finally:
                os.umask(old_umask)
            os.chmod(sock_path, 0o600)
            sock.listen(64)
            sock.settimeout(0.35)
            self._sock = sock
            self._socket_path = sock_path
            self._started_at = time.time()
            self._stop_event.clear()

            self.server.orch.recover_before_dispatch()
            self.server.orch.scheduler.start()
            if self.http_host and self.http_port is not None:
                self.ensure_http(host=self.http_host, port=int(self.http_port))

            self._started = True
            self._write_meta()
            return self._status_payload()
        except Exception:
            self.stop()
            raise

    def start_background(self) -> Dict[str, Any]:
        meta = self.start()
        def _bg() -> None:
            try:
                self._accept_loop()
            finally:
                self.stop()
        self._accept_thread = threading.Thread(
            target=_bg,
            daemon=True,
            name="concile-worker-uds",
        )
        self._accept_thread.start()
        return meta

    def serve_forever(self) -> int:
        self.start()
        try:
            self._accept_loop()
        except KeyboardInterrupt:
            pass
        finally:
            self.stop()
        return 0

    def _accept_loop(self) -> None:
        while not self._stop_event.is_set():
            sock = self._sock
            if sock is None:
                break
            try:
                conn, _ = sock.accept()
            except socket.timeout:
                continue
            except OSError:
                logger.debug("worker socket closed; accept loop stops", exc_info=True)
                break
            if not self._conn_sem.acquire(timeout=5.0):
                try:
                    conn.close()
                except OSError:
                    if _LOG_LIMITER.allow("could not close a rejected worker connection"):
                        logger.debug("could not close a rejected worker connection", exc_info=True)
                continue
            try:
                t = threading.Thread(target=self._handle_conn, args=(conn,), daemon=True)
                t.start()
            except BaseException:
                self._conn_sem.release()
                try:
                    conn.close()
                except OSError:
                    if _LOG_LIMITER.allow("could not close a worker connection after a failed handler start"):
                        logger.debug("could not close a worker connection after a failed handler start", exc_info=True)
                raise

    def _handle_worker_rpc(self, msg: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        method = str(msg.get("method") or "")
        if method in ("worker/mcp", "worker/control"):
            params = msg.get("params") or {}
            if (not isinstance(params, dict) or params.get("data_dir") != str(self.data_dir)
                    or params.get("protocol_version") != self.protocol_version):
                return {"jsonrpc": "2.0", "id": msg.get("id"), "error": {
                    "code": -32011, "message": "Incompatible worker protocol or data directory."}}
            request = params.get("request")
            if not isinstance(request, dict):
                return {"jsonrpc": "2.0", "id": msg.get("id"), "error": {
                    "code": -32602, "message": "Expected an MCP request."}}
            if method == "worker/mcp":
                return self.server.handle_rpc(request)
            method = request.get("method")
            if method not in _CONTROL_METHODS:
                return {"jsonrpc": "2.0", "id": msg.get("id"),
                        "error": {"code": -32601, "message": "Unknown worker control."}}
            msg = request
        elif method in _CONTROL_METHODS:
            return {"jsonrpc": "2.0", "id": msg.get("id"),
                    "error": {"code": -32011, "message": "Worker control requires a compatible envelope."}}
        if "id" not in msg:
            # Forward notifications to MCP handler (no reply expected).
            if not method.startswith(("worker/", "auth/")):
                self.server.handle_rpc(msg)
            return None
        msg_id = msg.get("id")
        params = msg.get("params") or {}
        if not isinstance(params, dict):
            params = {}

        if method == "worker/handshake":
            exp_dir = params.get("data_dir")
            if exp_dir:
                canon_exp = canonical_data_dir(str(exp_dir))
                if canon_exp != self.data_dir:
                    return {
                        "jsonrpc": "2.0",
                        "id": msg_id,
                        "error": {
                            "code": -32010,
                            "message": f"Incompatible worker data_dir: expected {canon_exp}, worker owns {self.data_dir}",
                        },
                    }
            if "protocol_version" in params and params["protocol_version"] is not None:
                try:
                    req_proto = int(params["protocol_version"])
                except (TypeError, ValueError):
                    req_proto = -1
                if req_proto != self.protocol_version:
                    return {
                        "jsonrpc": "2.0",
                        "id": msg_id,
                        "error": {
                            "code": -32011,
                            "message": (
                                f"Incompatible worker protocol_version: client requested {req_proto}, "
                                f"running worker speaks {self.protocol_version}"
                            ),
                        },
                    }
            return {"jsonrpc": "2.0", "id": msg_id, "result": self._status_payload()}

        if method == "worker/status":
            return {"jsonrpc": "2.0", "id": msg_id, "result": self._status_payload()}

        if method in ("worker/drain", "worker/shutdown"):
            self.server.set_draining(True)
            sched = getattr(getattr(self.server, "orch", None), "scheduler", None)
            if sched is not None and callable(getattr(sched, "stop", None)):
                try:
                    sched.stop(timeout=2.0)
                except Exception:
                    logger.warning("scheduler stop during drain failed", exc_info=True)
            if method == "worker/shutdown":
                status: Dict[str, Any] = {}

                def ready_to_stop():
                    status.update(self._status_payload())
                    return not (status["scheduler_running"] or status["active_run_count"] or status["active_goal_count"])

                status["stopping"] = self.server.orch.scheduler.admission.finish_drain(ready_to_stop)
                if status["stopping"]:
                    threading.Timer(0.02, self._stop_event.set).start()
            else:
                status = self._status_payload()
            return {"jsonrpc": "2.0", "id": msg_id, "result": status}

        if method == "worker/undrain":
            # Reverse a drain that did not end in shutdown (e.g. an upgrade attempt that raced
            # a new run): accept mutations again and restart the durable scheduler.
            self.server.set_draining(False)
            orch = getattr(self.server, "orch", None)
            sched = getattr(orch, "scheduler", None)
            if sched is not None and not sched.is_running():
                try:
                    sched.start()
                except Exception:
                    logger.warning("scheduler restart after undrain failed", exc_info=True)
            return {"jsonrpc": "2.0", "id": msg_id, "result": self._status_payload()}

        if method == "worker/ensure_http":
            host = str(params.get("host") or "127.0.0.1")
            try:
                raw_port = params.get("port")
                port = 8787 if (raw_port is None or raw_port == "") else int(raw_port)
                res = self.ensure_http(host=host, port=port)
                return {"jsonrpc": "2.0", "id": msg_id, "result": res}
            except Exception as exc:
                logger.debug("worker/ensure_http failed; returning the error to the caller", exc_info=True)
                return {
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "error": {"code": -32020, "message": redact_text(str(exc))},
                }

        if method == "auth/mint_capability":
            ttl = params.get("ttl_seconds", DEFAULT_CAPABILITY_TTL_S)
            minted = self.server.session_manager.mint_capability(ttl_seconds=ttl)
            return {"jsonrpc": "2.0", "id": msg_id, "result": minted}

        return {"jsonrpc": "2.0", "id": msg_id, "error": {
            "code": -32601, "message": "MCP requests require a compatible worker envelope."}}

    def _handle_conn(self, conn: socket.socket) -> None:
        msg_id: Any = None
        try:
            conn.settimeout(120.0)
            raw = _recv_json_line(conn)
            if not raw:
                return
            try:
                msg = json.loads(raw.decode("utf-8", errors="replace"))
            except json.JSONDecodeError as exc:
                err = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"Parse error: {exc}"}}
                conn.sendall((json.dumps(err, separators=(",", ":")) + "\n").encode("utf-8"))
                return
            if not isinstance(msg, dict):
                err = {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}}
                conn.sendall((json.dumps(err, separators=(",", ":")) + "\n").encode("utf-8"))
                return
            msg_id = _request_id_of(msg)
            reply = self._handle_worker_rpc(msg)
            if reply is not None:
                encoded = (json.dumps(reply, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
                conn.sendall(encoded)
        except Exception as exc:
            logger.warning("worker request failed", exc_info=True)
            try:
                # Always answer with the caller's request id: `id: null` is reserved for parse errors
                # and would leave the host's original request pending forever.
                err = {"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32603, "message": redact_text(str(exc))}}
                conn.sendall((json.dumps(err, separators=(",", ":")) + "\n").encode("utf-8"))
            except OSError:
                logger.debug("could not send the internal-error reply to a worker client", exc_info=True)
        finally:
            try:
                conn.close()
            except OSError:
                logger.debug("could not close a worker connection", exc_info=True)
            self._conn_sem.release()

    def stop(self) -> None:
        self._stop_event.set()
        sched = getattr(getattr(self.server, "orch", None), "scheduler", None)
        if sched is not None and callable(getattr(sched, "stop", None)):
            try:
                sched.stop(timeout=2.0)
            except Exception:
                logger.warning("scheduler stop during worker shutdown failed", exc_info=True)
        sock = self._sock
        self._sock = None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                logger.debug("could not close the worker listening socket", exc_info=True)
        if self._accept_thread is not None and self._accept_thread is not threading.current_thread():
            self._accept_thread.join(timeout=2.0)
            self._accept_thread = None
        with self._http_lock:
            httpd = self._httpd
            self._httpd = None
            if httpd is not None:
                try:
                    httpd.shutdown()
                except Exception:
                    logger.debug("HTTP server shutdown failed", exc_info=True)
                try:
                    httpd.server_close()
                except Exception:
                    logger.debug("HTTP server close failed", exc_info=True)
            if self._http_thread is not None and self._http_thread is not threading.current_thread():
                self._http_thread.join(timeout=2.0)
                self._http_thread = None

        # Only unlink metadata/socket if we still own them.
        meta = read_worker_meta(self.data_dir)
        if meta and meta.get("worker_id") == self.worker_id:
            try:
                worker_meta_path(self.data_dir).unlink(missing_ok=True)
            except OSError:
                logger.debug("could not remove the worker metadata file", exc_info=True)
        if self._socket_path is not None:
            try:
                if not meta or meta.get("worker_id") == self.worker_id:
                    self._socket_path.unlink(missing_ok=True)
            except OSError:
                logger.debug("could not remove the worker socket file", exc_info=True)
            self._socket_path = None

        if self._lock_fd is not None:
            fd = self._lock_fd
            self._lock_fd = None
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                logger.debug("could not unlock the worker owner lock", exc_info=True)
            try:
                os.close(fd)
            except OSError:
                logger.debug("could not close the worker owner lock descriptor", exc_info=True)
        self._started = False


class WorkerClient:
    """Private UDS JSON-RPC client for talking to a canonical `data_dir`'s Concile worker."""

    def __init__(
        self,
        data_dir: Union[str, Path],
        *,
        socket_path: Optional[Union[str, Path]] = None,
    ) -> None:
        self.data_dir = canonical_data_dir(data_dir)
        self._explicit_socket_path = Path(socket_path) if socket_path else None
        self._cached_socket: Optional[Path] = None
        self._cached_meta_mtime: int = -1

    def _target_socket(self) -> Path:
        if self._explicit_socket_path is not None:
            _check_not_symlink(self._explicit_socket_path, "worker socket")
            return self._explicit_socket_path
        meta_path = worker_meta_path(self.data_dir)
        try:
            mtime = os.lstat(meta_path).st_mtime_ns
        except OSError:
            mtime = -1
        if self._cached_socket is not None and mtime != -1 and mtime == self._cached_meta_mtime and self._cached_socket.exists():
            return self._cached_socket
        meta = read_worker_meta(self.data_dir)
        if meta and isinstance(meta.get("socket_path"), str) and meta["socket_path"].strip():
            cand = Path(meta["socket_path"].strip())
            _check_not_symlink(cand, "worker socket")
            if cand.exists():
                self._cached_socket = cand
                self._cached_meta_mtime = mtime
                return cand
        self._cached_socket = None
        self._cached_meta_mtime = -1
        return resolve_socket_path(self.data_dir)

    def forward_rpc(self, msg: Dict[str, Any], *, timeout: float = 120.0) -> Optional[Dict[str, Any]]:
        method = str(msg.get("method") or "")
        if method not in ("worker/handshake", "worker/status"):
            envelope = "worker/control" if method.startswith(("worker/", "auth/")) else "worker/mcp"
            msg = {
                "jsonrpc": "2.0", **({"id": msg["id"]} if "id" in msg else {}),
                "method": envelope, "params": {
                    "data_dir": str(self.data_dir), "protocol_version": WORKER_PROTOCOL_VERSION, "request": msg,
                },
            }
        sock_path = self._target_socket()
        _check_not_symlink(sock_path, "worker socket")
        if not sock_path.exists():
            raise WorkerError(f"Concile worker socket not found: {sock_path}")
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(timeout)
        try:
            sock.connect(str(sock_path))
            encoded = (json.dumps(msg, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
            sock.sendall(encoded)
            if "id" not in msg:
                return None
            raw = _recv_json_line(sock)
            if not raw:
                raise WorkerError("Concile worker closed UDS connection without a reply")
            reply = json.loads(raw.decode("utf-8", errors="replace"))
            if not isinstance(reply, dict):
                raise WorkerError("Invalid JSON-RPC reply from Concile worker")
            return reply
        except (OSError, json.JSONDecodeError) as exc:
            raise WorkerError(f"Failed to communicate with Concile worker UDS {sock_path}: {exc}") from exc
        finally:
            try:
                sock.close()
            except OSError:
                logger.debug("could not close the worker forward socket", exc_info=True)

    def call(
        self,
        method: str,
        params: Optional[Dict[str, Any]] = None,
        *,
        timeout: float = 60.0,
    ) -> Any:
        reply = self.forward_rpc(
            {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
            timeout=timeout,
        )
        if reply is None:
            return None
        if "error" in reply and isinstance(reply["error"], dict):
            code = int(reply["error"].get("code") or -32000)
            msg = str(reply["error"].get("message") or "Worker RPC error")
            if code in (-32010, -32011):
                raise WorkerIncompatibleError(msg)
            raise WorkerError(msg)
        return reply.get("result")

    def handshake(
        self,
        *,
        expected_data_dir: Optional[Union[str, Path]] = None,
        expected_protocol_version: int = WORKER_PROTOCOL_VERSION,
        timeout: float = 5.0,
    ) -> Dict[str, Any]:
        target_dir = canonical_data_dir(expected_data_dir or self.data_dir)
        res = self.call(
            "worker/handshake",
            {
                "data_dir": str(target_dir),
                "protocol_version": int(expected_protocol_version),
            },
            timeout=timeout,
        )
        if not isinstance(res, dict):
            raise WorkerIncompatibleError("Worker returned malformed handshake payload")
        got_dir = canonical_data_dir(str(res.get("data_dir") or ""))
        if got_dir != target_dir:
            raise WorkerIncompatibleError(f"Worker data_dir mismatch: expected {target_dir}, got {got_dir}")
        got_proto = res.get("protocol_version")
        if got_proto != int(expected_protocol_version):
            raise WorkerIncompatibleError(
                f"Worker protocol_version mismatch: expected {expected_protocol_version}, got {got_proto}"
            )
        return res


def assert_no_live_worker(data_dir: Union[str, Path]) -> None:
    """Refuse `--standalone` execution if a live Concile worker already owns `data_dir`."""
    canon = canonical_data_dir(data_dir)
    lock_file = worker_lock_path(canon)
    if lock_file.exists():
        _check_not_symlink(lock_file, "worker lock")
        fd = os.open(str(lock_file), os.O_RDWR)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                if exc.errno in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
                    raise WorkerAlreadyRunningError(
                        f"Cannot start `--standalone`: a live Concile worker already owns {canon}. "
                        f"Use `worker/drain` or connect through the worker instead."
                    ) from exc
                raise
            finally:
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                except OSError:
                    logger.debug("could not unlock the probe owner lock", exc_info=True)
        finally:
            os.close(fd)

    # Also verify UDS is not actively responding (handles in-process WorkerServer tests).
    meta = read_worker_meta(canon)
    if meta:
        try:
            status = WorkerClient(canon).call("worker/status", {}, timeout=1.0)
            if isinstance(status, dict) and status.get("ok"):
                raise WorkerAlreadyRunningError(
                    f"Cannot start `--standalone`: live Concile worker (pid={status.get('pid')}) already serves {canon}."
                )
        except WorkerAlreadyRunningError:
            raise
        except Exception:
            logger.debug("live-worker status probe failed; treating the worker as not live", exc_info=True)


def _tail_file(path: Path, limit: int = 600) -> str:
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - limit))
            return redact_text(fh.read().decode("utf-8", errors="replace").strip())
    except OSError:
        logger.debug("could not read the worker log tail", exc_info=True)
        return ""


def _replace_stale_worker(
    canon: Path,
    status: Dict[str, Any],
    *,
    local_fingerprint: Optional[str] = None,
    wait_seconds: float = 5.0,
) -> bool:
    """Shut down an *idle* worker that runs older code than this process. Returns True if stopped.

    Busy workers (active runs or goals) are never interrupted: they keep serving and are replaced
    on a later connect. A shutdown that races a new run is reverted with ``worker/undrain``.
    """
    expected = local_fingerprint or compute_code_fingerprint()
    running = str(status.get("code_fingerprint") or "")
    stale = str(status.get("server_version") or "") != SERVER_VERSION or (running and running != expected)
    if not stale:
        return False
    if status.get("active_run_count") or status.get("active_goal_count"):
        logger.warning("Concile worker runs older code (%s) but is busy; keeping it for now", running or "?")
        return False
    client = WorkerClient(canon)
    try:
        res = client.call("worker/shutdown", {}, timeout=5.0)
    except WorkerError:
        logger.warning("stale worker shutdown request failed", exc_info=True)
        return False
    if not (isinstance(res, dict) and res.get("stopping")):
        try:
            client.call("worker/undrain", {}, timeout=5.0)
        except WorkerError:
            logger.warning("stale worker undrain failed", exc_info=True)
        return False
    deadline = time.monotonic() + wait_seconds
    while time.monotonic() < deadline:
        try:
            WorkerClient(canon).call("worker/status", {}, timeout=0.5)
        except WorkerError:
            logger.info("replaced stale Concile worker (fingerprint %s)", running or "?")
            return True
        time.sleep(0.05)
    logger.warning("stale Concile worker did not exit within %.1fs", wait_seconds)
    return False


def _reap_worker(proc: subprocess.Popen) -> None:
    """The proxy may outlive many workers. Wait only for the exact child that we started."""
    try:
        code = proc.wait()
        logger.info("Concile worker pid=%d exited code=%d", proc.pid, code)
    except OSError:
        logger.warning("could not collect worker pid=%d", proc.pid, exc_info=True)


def ensure_worker_running(
    data_dir: Union[str, Path],
    *,
    start_timeout: float = 10.0,
    http_host: Optional[str] = None,
    http_port: Optional[int] = None,
    python_bin: Optional[str] = None,
) -> Dict[str, Any]:
    """Connect to the single canonical worker for `data_dir`, spawning it detached if absent.

    - Concurrent calls serialize on `<data_dir>/run/startup.lock` so exactly one worker starts.
    - If a live worker responds with an incompatible `protocol_version` or `data_dir`,
      raises `WorkerIncompatibleError` immediately WITHOUT killing or replacing the live worker.
    """
    canon = canonical_data_dir(data_dir)
    run_dir = ensure_private_dir(canon / "run")

    def _try_handshake() -> Optional[Dict[str, Any]]:
        try:
            return WorkerClient(canon).handshake(
                expected_data_dir=canon,
                expected_protocol_version=WORKER_PROTOCOL_VERSION,
                timeout=2.0,
            )
        except WorkerIncompatibleError:
            raise
        except Exception:
            logger.debug("worker handshake failed", exc_info=True)
            return None

    # Fast path without acquiring startup lock.
    existing = _try_handshake()
    if existing is not None and _replace_stale_worker(canon, existing):
        existing = None
    if existing is not None:
        if http_host and http_port is not None and not existing.get("http_url"):
            WorkerClient(canon).call("worker/ensure_http", {"host": http_host, "port": int(http_port)}, timeout=5.0)
            existing = _try_handshake() or existing
        return existing

    startup_lock = run_dir / "startup.lock"
    _check_not_symlink(startup_lock, "startup lock")
    lock_fd = os.open(str(startup_lock), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        os.chmod(startup_lock, 0o600)

        # Re-check after winning startup lock in case a peer just finished spawning the worker.
        existing = _try_handshake()
        if existing is not None:
            if http_host and http_port is not None and not existing.get("http_url"):
                WorkerClient(canon).call("worker/ensure_http", {"host": http_host, "port": int(http_port)}, timeout=5.0)
                existing = _try_handshake() or existing
            return existing

        server_script = _REPO_ROOT / "concile_server.py"
        if not server_script.is_file():
            raise WorkerError(f"Concile server script not found: {server_script}")

        cmd = [
            python_bin or sys.executable,
            str(server_script),
            "--worker",
            "--data-dir",
            str(canon),
        ]
        if http_host and http_port is not None:
            cmd.extend(["--http", "--host", str(http_host), "--port", str(int(http_port))])

        log_path = run_dir / "worker.log"
        _rotate_worker_log(log_path)
        env = dict(os.environ)
        env.setdefault("PYTHONUNBUFFERED", "1")
        env["CONCILE_DATA_DIR"] = str(canon)

        with open(log_path, "ab") as log_fh:
            os.chmod(log_path, 0o600)
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=log_fh,
                stderr=log_fh,
                cwd=str(_REPO_ROOT),
                env=env,
                start_new_session=True,
                close_fds=True,
            )

        # start_new_session isolates signals but leaves this process responsible for wait().
        # Popen serializes wait/poll. A daemon waiter also lets the host exit before the worker.
        threading.Thread(target=_reap_worker, args=(proc,), name="concile-worker-wait", daemon=True).start()
        deadline = time.monotonic() + max(1.0, float(start_timeout))
        delay = 0.04
        while time.monotonic() < deadline:
            meta = _try_handshake()
            if meta is not None:
                return meta
            code = proc.poll()
            if code is not None:
                # Another process may have won the lock right before us.
                meta = _try_handshake()
                if meta is not None:
                    return meta
                tail = _tail_file(log_path)
                raise WorkerError(f"Concile worker exited early (code={code}): {tail}")
            time.sleep(delay)
            delay = min(0.25, delay * 1.4)

        tail = _tail_file(log_path)
        raise WorkerError(f"Timed out waiting for Concile worker on {canon} ({tail})")
    finally:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        except OSError:
            logger.debug("could not unlock the worker spawn lock", exc_info=True)
        os.close(lock_fd)
