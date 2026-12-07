"""One `SessionPool` for every warm provider process (plan v1.1 task 3J, pattern M13; P2-4, P3.3, delta T-11).

Before 3J five warm pools followed five rule sets: Antigravity stream-json processes (LRU 16, TTL 600 s), Antigravity
`agy acp` seat clients (FIFO 16, no TTL), Pi RPC processes (LRU 16, TTL 600 s), and the ACP adapters' seat clients
(FIFO 32 per instance, no TTL), with no budget across them. This module is their single owner:

* **Keys.** A session is keyed by `(scope, session key, fingerprint)`. A `PoolScope` is one adapter's view of one
  group (`GROUP_*`); every adapter (= one provider instance) gets its own scopes, so a rebound instance (config
  change, new adapter) never reuses a process of the old one. The fingerprint carries the session's launch
  configuration (workspace, model, access mode, MCP profile): leasing a key with another fingerprint closes the
  stale idle process (eviction `config`), or retires a leased one once its lease ends.
* **Refcount.** `in_use` is changed atomically under the pool lock; a leased session is never evicted (TTL, LRU or
  budget). Only `close_all` (shutdown) and an adapter's own `close()` close leased sessions.
* **Busy hook.** A scope may pass `busy(resource)`: a session that works without a lease (an ACP post-settle
  continuation still streaming after its turn released the lease) counts as in use for the TTL reaper, LRU and
  budget eviction, exactly like a leased one; the reaper restarts its idle deadline instead of closing it. The hook
  is a cheap state read under the pool lock (it must never take a lock under which its owner calls the pool).
  Explicit retirements (`config`, `dead`, `discard`) and closes (`close_all`, adapter `close()`) do not consult it.
* **Caps.** Per scope (instance and group) at most `PoolConfig.group_max[group]` keyed sessions are kept; the least
  recently used idle one is evicted beyond it (`lru`). Across all groups and instances at most
  `PoolConfig.max_sessions` sessions live at once: a new session first evicts the least recently used idle session
  anywhere (`budget`); when every session is leased (or busy) the new one is refused (`SessionPoolExhausted`).
* **TTL reaper (M13).** One daemon thread, started on demand, waits on the pool condition until the earliest idle
  deadline and exits as soon as no idle session is left: no polling and no wakeups while idle. Expiry is re-checked
  under the lock, and a victim leaves the index in the same critical section, so a session leased again after the
  reaper computed its deadline is never closed (the refcount plays the role of t3code's idle generation).
* **Shutdown (Anhang C.5 step 6).** `close_all(timeout)` closes every session in parallel, each bounded by
  `timeout` (default 5 s); a session whose close is still running then is escalated: its process group gets
  SIGKILL through `proc_utils.terminate_tree`. The adopted adapters are closed afterwards in parallel with the same
  bound (their adapter-lifetime runtimes, e.g. the Codex app-server).
* **Adapter ownership.** `adopt(adapter)` binds the adapter's sessions to this pool (`bind_session_pool`) and makes
  the pool close it (`retire`, `close_all`). A standalone adapter (tests, scripts) works on a private pool.

Codex is deliberately not a pool *session*: its app-server is one long-lived process per instance and MCP profile
that multiplexes the threads of every seat. It has no session key, idling it out would fail every seat's live
threads, and its lifetime is the adapter's, which the pool owns (`adopt` / `retire` / `close_all`). The same holds
for an ACP adapter's shared keyless client.

Configuration (environment, read when a pool is created; invalid values are logged and replaced by the default):

| Variable                       | Default | Meaning                                                    |
|--------------------------------|---------|------------------------------------------------------------|
| `CONCILE_POOL_MAX_SESSIONS`    | 64      | global budget of live pooled sessions (all groups)         |
| `CONCILE_POOL_IDLE_TTL_S`      | 600     | idle seconds before the reaper closes a session (0 = off)  |
| `CONCILE_POOL_MAX_AGY`         | 16      | Antigravity stream-json warm processes per instance        |
| `CONCILE_POOL_MAX_AGY_ACP`     | 16      | Antigravity `agy acp` seat clients per instance            |
| `CONCILE_POOL_MAX_PI`          | 16      | Pi RPC processes per instance                              |
| `CONCILE_POOL_MAX_ACP`         | 32      | ACP seat clients per instance (opencode, hermes_acp, ...)  |

The per-instance defaults are the pre-3J pool sizes; the global budget and the TTL for the ACP groups are new.
"""

from __future__ import annotations

import itertools
import os
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Generic, Iterable, List, Mapping, Optional, Set, Tuple, TypeVar

from concile.i18n import t
from concile.log import get_logger
from concile.proc_utils import terminate_tree

logger = get_logger(__name__)

T = TypeVar("T")

GROUP_AGY = "agy"  # Antigravity stream-json warm follow-up processes
GROUP_AGY_ACP = "agy_acp"  # Antigravity native `agy acp` clients (seat clients and ephemeral/sidecar turns)
GROUP_PI = "pi"  # Pi `pi --mode rpc` processes
GROUP_ACP = "acp"  # ACP adapter seat clients

DEFAULT_GROUP_MAX: Mapping[str, int] = {GROUP_AGY: 16, GROUP_AGY_ACP: 16, GROUP_PI: 16, GROUP_ACP: 32}
DEFAULT_MAX_SESSIONS = 64
DEFAULT_IDLE_TTL_S = 600.0
DEFAULT_CLOSE_TIMEOUT_S = 5.0

ENV_MAX_SESSIONS = "CONCILE_POOL_MAX_SESSIONS"
ENV_IDLE_TTL_S = "CONCILE_POOL_IDLE_TTL_S"
ENV_GROUP_MAX_PREFIX = "CONCILE_POOL_MAX_"  # + upper-case group, e.g. `CONCILE_POOL_MAX_AGY_ACP`

EVICTION_REASONS = ("ttl", "lru", "budget", "config", "dead", "discarded")

_ESCALATION_KILL_TIMEOUT_S = 1.0
_scope_tokens = itertools.count(1)


class SessionPoolClosed(RuntimeError):
    """A session was requested from a pool after `close_all` (shutdown)."""


class SessionBusyError(RuntimeError):
    """An exclusive lease was requested for a session key that is leased right now."""


class SessionPoolExhausted(RuntimeError):
    """The global budget is reached and every pooled session is leased."""


def _env_number(environ: Mapping[str, str], name: str, default: float, *, minimum: float, integer: bool) -> float:
    raw = str(environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = float(int(raw)) if integer else float(raw)
    except ValueError:
        logger.warning("Ignoring %s=%r: not a%s number; using %s", name, raw, "n integer" if integer else "", default)
        return default
    if value < minimum:
        logger.warning("Ignoring %s=%r: must be >= %s; using %s", name, raw, minimum, default)
        return default
    return value


@dataclass(frozen=True)
class PoolConfig:
    """Pool capacities (P3.3); `from_env` reads the `CONCILE_POOL_*` variables of the module docstring."""

    max_sessions: int = DEFAULT_MAX_SESSIONS
    idle_ttl_s: float = DEFAULT_IDLE_TTL_S
    group_max: Mapping[str, int] = field(default_factory=lambda: dict(DEFAULT_GROUP_MAX))

    def max_for(self, group: str) -> int:
        return int(self.group_max.get(group, self.max_sessions))

    @classmethod
    def from_env(cls, environ: Optional[Mapping[str, str]] = None) -> "PoolConfig":
        env = os.environ if environ is None else environ
        groups = {
            group: int(_env_number(env, ENV_GROUP_MAX_PREFIX + group.upper(), cap, minimum=1, integer=True))
            for group, cap in DEFAULT_GROUP_MAX.items()
        }
        return cls(
            max_sessions=int(_env_number(env, ENV_MAX_SESSIONS, DEFAULT_MAX_SESSIONS, minimum=1, integer=True)),
            idle_ttl_s=_env_number(env, ENV_IDLE_TTL_S, DEFAULT_IDLE_TTL_S, minimum=0.0, integer=False),
            group_max=groups,
        )


class _Entry:
    """One pooled session. `session is None`: ephemeral (closed when its lease ends)."""

    __slots__ = ("scope", "session", "fingerprint", "resource", "in_use", "last_used", "doomed", "closed")

    def __init__(self, scope: "PoolScope[Any]", session: Optional[str], fingerprint: str, resource: Any,
                 now: float) -> None:
        self.scope = scope
        self.session = session
        self.fingerprint = fingerprint
        self.resource = resource
        self.in_use = 1
        self.last_used = now
        self.doomed = False  # detached from its key: closed as soon as its last lease ends
        self.closed = False  # left the pool (closed or being closed)


def _run_close(what: str, fn: Callable[[], Any]) -> None:
    try:
        fn()
    except Exception:
        logger.warning("Closing %s failed", what, exc_info=True)


def close_in_parallel(items: Iterable[Tuple[str, Callable[[], Any], Any]], timeout: float) -> int:
    """Run every `(what, close_fn, process)` close concurrently, each bounded by `timeout` seconds.

    A close still running after `timeout` is escalated when its `process` (a `subprocess.Popen` captured before the
    close started) is known: the whole process group gets SIGTERM and then SIGKILL (`terminate_tree`, grace 0).
    Returns how many closes did not finish in time.
    """
    started: List[Tuple[threading.Thread, str, Any]] = []
    for what, fn, proc in items:
        thread = threading.Thread(target=_run_close, args=(what, fn), daemon=True, name="concile-pool-close")
        thread.start()
        started.append((thread, what, proc))
    deadline = time.monotonic() + max(0.0, float(timeout))
    late = 0
    for thread, what, proc in started:
        thread.join(max(0.0, deadline - time.monotonic()))
        if not thread.is_alive():
            continue
        late += 1
        if proc is None:
            logger.warning("Closing %s did not finish within %.1fs; leaving it to its own close", what, timeout)
            continue
        logger.warning("Closing %s did not finish within %.1fs; killing its process group", what, timeout)
        terminate_tree(proc, grace=0.0, wait=True, kill_timeout=_ESCALATION_KILL_TIMEOUT_S)
    return late


class Lease(Generic[T]):
    """One use of a pooled session; `release()` (or the context manager) ends it exactly once."""

    __slots__ = ("_pool", "_entry", "fresh", "_released")

    def __init__(self, pool: "SessionPool", entry: _Entry, *, fresh: bool) -> None:
        self._pool = pool
        self._entry = entry
        self.fresh = fresh  # True when this lease created the session
        self._released = False

    @property
    def resource(self) -> T:
        return self._entry.resource

    @property
    def session(self) -> Optional[str]:
        return self._entry.session

    def bind(self, session: str) -> None:
        """Key the leased session as `session` (e.g. once the provider reported its session id)."""
        self._pool._bind(self._entry, str(session))

    def discard(self) -> None:
        """Retire the session: nobody can lease it any more, and it is closed when its last lease ends."""
        self._pool._discard_entry(self._entry)

    def release(self) -> None:
        if self._released:
            return
        self._released = True
        self._pool._release(self._entry)

    def __enter__(self) -> "Lease[T]":
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.release()


class PoolScope(Generic[T]):
    """One adapter's sessions of one group, with the group's close / process / liveness functions."""

    def __init__(self, binding: "PoolBinding", group: str, *, close: Callable[[T], Any],
                 process: Optional[Callable[[T], Any]] = None, alive: Optional[Callable[[T], bool]] = None,
                 busy: Optional[Callable[[T], bool]] = None, label: str = "") -> None:
        self.binding = binding
        self.group = group
        self.token = next(_scope_tokens)
        self.label = label or group
        self._close = close
        self._process = process
        self._alive = alive
        self._busy = busy

    @property
    def pool(self) -> "SessionPool":
        return self.binding.pool

    # ------------------------------------------------------------------ resource hooks (never under the pool lock
    # for `close`; `alive` and `busy` are cheap state reads and run under it)
    def is_alive(self, resource: T) -> bool:
        return True if self._alive is None else bool(self._alive(resource))

    def is_busy(self, resource: T) -> bool:
        """Whether the unleased `resource` is still working (never evicted by TTL, LRU or budget then)."""
        return False if self._busy is None else bool(self._busy(resource))

    def process_of(self, resource: T) -> Any:
        if self._process is None:
            return None
        try:
            return self._process(resource)
        except Exception:
            logger.debug("could not read the process of a pooled %s session", self.label, exc_info=True)
            return None

    def close_resource(self, resource: T) -> None:
        self._close(resource)

    # ------------------------------------------------------------------ adapter API
    def acquire(self, session: str, factory: Callable[[], T], *, fingerprint: str = "",
                exclusive: bool = False) -> Lease[T]:
        """Lease the session `session` with `fingerprint`, creating it with `factory()` when needed.

        `factory` runs under the pool lock and must not block (it builds the client; processes start lazily).
        `exclusive=True` raises `SessionBusyError` while the session is leased.
        """
        return self.pool._acquire(self, str(session), str(fingerprint), factory, exclusive=exclusive)

    def ephemeral(self, factory: Callable[[], T], *, fingerprint: str = "") -> Lease[T]:
        """Lease a new unkeyed session (budgeted, closed by `close_all`); closed when the lease ends unless the
        lease keys it first (`Lease.bind`), with `fingerprint` as its launch configuration."""
        return self.pool._acquire(self, None, str(fingerprint), factory, exclusive=True)

    def peek(self, session: str) -> Optional[T]:
        """The current resource of `session` (leased or idle), without leasing it."""
        return self.pool._peek(self, str(session))

    def resources(self, *, keyed_only: bool = False) -> List[T]:
        return [res for _session, res, _in_use in self.pool._items(self, keyed_only=keyed_only)]

    def items(self) -> List[Tuple[Optional[str], T, int]]:
        """`(session key or None, resource, in_use)` of every session of this scope."""
        return self.pool._items(self, keyed_only=False)

    def touch(self, session: str) -> None:
        """Mark activity on `session` (e.g. post-settle output): its idle deadline restarts."""
        self.pool._touch(self, str(session))

    def discard(self, session: str) -> None:
        """Close `session` now when idle; a leased one is retired and closed when its lease ends."""
        self.pool._discard_key(self, str(session))


class PoolBinding:
    """An adapter's handle on its pool: a private pool until an owner adopts the adapter (`bind`)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._pool: Optional[SessionPool] = None
        self._scopes: List[PoolScope[Any]] = []

    @property
    def pool(self) -> "SessionPool":
        with self._lock:
            if self._pool is None:
                self._pool = SessionPool()
            return self._pool

    def scope(self, group: str, *, close: Callable[[Any], Any], process: Optional[Callable[[Any], Any]] = None,
              alive: Optional[Callable[[Any], bool]] = None, busy: Optional[Callable[[Any], bool]] = None,
              label: str = "") -> PoolScope[Any]:
        scope: PoolScope[Any] = PoolScope(self, group, close=close, process=process, alive=alive, busy=busy,
                                          label=label)
        with self._lock:
            self._scopes.append(scope)
        return scope

    def bind(self, pool: "SessionPool") -> None:
        """Move this adapter's sessions to `pool`; sessions still open in the previous pool are closed."""
        with self._lock:
            previous, self._pool = self._pool, pool
            scopes = list(self._scopes)
        if previous is not None and previous is not pool:
            previous._close_scopes(scopes, DEFAULT_CLOSE_TIMEOUT_S)

    def close(self, timeout: float = DEFAULT_CLOSE_TIMEOUT_S) -> None:
        """Close every session of this adapter (leased ones included), in parallel and bounded by `timeout`."""
        with self._lock:
            pool, scopes = self._pool, list(self._scopes)
        if pool is not None:
            pool._close_scopes(scopes, timeout)


class SessionPool:
    """See the module docstring. Thread-safe; closes run outside the pool lock."""

    def __init__(self, config: Optional[PoolConfig] = None) -> None:
        self.config = config or PoolConfig.from_env()
        self._cond = threading.Condition(threading.Lock())
        self._entries: Set[_Entry] = set()
        self._index: Dict[Tuple[int, str], _Entry] = {}
        self._adapters: List[Any] = []
        self._closed = False
        self._reaper: Optional[threading.Thread] = None
        self._evictions: Dict[str, int] = dict.fromkeys(EVICTION_REASONS, 0)
        self._created = 0
        self._reused = 0

    # ------------------------------------------------------------------ adapters
    def adopt(self, adapter: Any) -> None:
        """Own `adapter`: bind its sessions to this pool and close it in `retire` / `close_all`."""
        with self._cond:
            closed = self._closed
            if not closed and not any(a is adapter for a in self._adapters):
                self._adapters.append(adapter)
        if closed:
            logger.warning("Session pool already closed; closing the adapter %s instead of adopting it",
                           type(adapter).__name__)
            self._close_adapter(adapter)
            return
        bind = getattr(adapter, "bind_session_pool", None)
        if callable(bind):
            bind(self)

    def retire(self, adapter: Any) -> None:
        """Stop owning `adapter` and close it (its sessions, then its own runtimes)."""
        with self._cond:
            self._adapters = [a for a in self._adapters if a is not adapter]
        self._close_adapter(adapter)

    def owns(self, adapter: Any) -> bool:
        with self._cond:
            return any(a is adapter for a in self._adapters)

    @staticmethod
    def _close_adapter(adapter: Any) -> None:
        close = getattr(adapter, "close", None)
        if callable(close):
            _run_close(f"adapter {type(adapter).__name__}", close)

    # ------------------------------------------------------------------ lease internals
    def _check_open_locked(self) -> None:
        if self._closed:
            raise SessionPoolClosed(t("dispatch.app.draining", None))

    def _remove_locked(self, entry: _Entry, reason: str, victims: List[_Entry]) -> None:
        """Take an entry out of the pool (to be closed by the caller outside the lock)."""
        self._entries.discard(entry)
        if entry.session is not None and self._index.get((entry.scope.token, entry.session)) is entry:
            self._index.pop((entry.scope.token, entry.session), None)
        entry.closed = True
        if reason:
            self._evictions[reason] += 1
        victims.append(entry)

    def _detach_locked(self, entry: _Entry, reason: str, victims: List[_Entry]) -> None:
        """Unkey `entry`: closed now when idle, else retired (closed when its last lease ends)."""
        if entry.in_use == 0:
            self._remove_locked(entry, reason, victims)
            return
        if entry.session is not None and self._index.get((entry.scope.token, entry.session)) is entry:
            self._index.pop((entry.scope.token, entry.session), None)
        if not entry.doomed:
            entry.doomed = True
            self._evictions[reason] += 1

    @staticmethod
    def _idle_locked(entry: _Entry) -> bool:
        """A keyed session nobody leases and that is not retired: subject to the TTL (busy ones restart it)."""
        return entry.in_use == 0 and not entry.doomed and entry.session is not None

    def _lru_idle_locked(self, scope: Optional[PoolScope[Any]] = None) -> List[_Entry]:
        """Evictable sessions (idle and not busy), least recently used first."""
        idle = [e for e in self._entries
                if self._idle_locked(e) and (scope is None or e.scope is scope) and not e.scope.is_busy(e.resource)]
        idle.sort(key=lambda e: e.last_used)
        return idle

    def _enforce_caps_locked(self, scope: PoolScope[Any], victims: List[_Entry]) -> None:
        """Evict least recently used idle sessions beyond the scope cap and the global budget."""
        keyed = sum(1 for e in self._entries if e.scope is scope and e.session is not None and not e.doomed)
        excess = keyed - self.config.max_for(scope.group)
        for entry in self._lru_idle_locked(scope)[:max(0, excess)]:
            self._remove_locked(entry, "lru", victims)
        excess = len(self._entries) - self.config.max_sessions
        for entry in self._lru_idle_locked()[:max(0, excess)]:
            self._remove_locked(entry, "budget", victims)

    def _make_room_locked(self, victims: List[_Entry]) -> bool:
        """Free one slot of the global budget for a new session; False when every session is leased or busy."""
        excess = len(self._entries) + 1 - self.config.max_sessions
        for entry in self._lru_idle_locked()[:max(0, excess)]:
            self._remove_locked(entry, "budget", victims)
        return len(self._entries) < self.config.max_sessions

    def _acquire(self, scope: PoolScope[Any], session: Optional[str], fingerprint: str,
                 factory: Callable[[], Any], *, exclusive: bool) -> Lease[Any]:
        victims: List[_Entry] = []
        lease: Optional[Lease[Any]] = None
        try:
            with self._cond:
                self._check_open_locked()
                entry = self._index.get((scope.token, session)) if session is not None else None
                if entry is not None:
                    if entry.in_use and exclusive:
                        raise SessionBusyError(t("provider.turn_already_active", None, provider=scope.label))
                    stale = ""
                    if entry.fingerprint != fingerprint:
                        stale = "config"
                    elif entry.in_use == 0 and not scope.is_alive(entry.resource):
                        stale = "dead"
                    if not stale:
                        entry.in_use += 1
                        entry.last_used = time.monotonic()
                        self._reused += 1
                        return Lease(self, entry, fresh=False)
                    self._detach_locked(entry, stale, victims)
                if not self._make_room_locked(victims):
                    raise SessionPoolExhausted(t("provider.transports_busy", None, provider=scope.label))
                entry = _Entry(scope, session, fingerprint, factory(), time.monotonic())
                self._entries.add(entry)
                if session is not None:
                    self._index[(scope.token, session)] = entry
                self._created += 1
                self._enforce_caps_locked(scope, victims)
                lease = Lease(self, entry, fresh=True)
        finally:
            self._close_victims(victims)
        return lease

    def _bind(self, entry: _Entry, session: str) -> None:
        victims: List[_Entry] = []
        with self._cond:
            if entry.closed or entry.doomed or entry.session == session:
                return
            key = (entry.scope.token, session)
            other = self._index.get(key)
            if other is not None and other is not entry:
                self._detach_locked(other, "discarded", victims)
            if entry.session is not None and self._index.get((entry.scope.token, entry.session)) is entry:
                self._index.pop((entry.scope.token, entry.session), None)
            entry.session = session
            self._index[key] = entry
            self._enforce_caps_locked(entry.scope, victims)
        self._close_victims(victims)

    def _discard_entry(self, entry: _Entry) -> None:
        victims: List[_Entry] = []
        with self._cond:
            if not entry.closed:
                self._detach_locked(entry, "discarded", victims)
        self._close_victims(victims)

    def _release(self, entry: _Entry) -> None:
        victims: List[_Entry] = []
        with self._cond:
            if entry.closed:  # closed under the lease (adapter close / shutdown)
                return
            entry.in_use -= 1
            if entry.in_use > 0:
                return
            entry.last_used = time.monotonic()
            if entry.doomed or entry.session is None:
                self._remove_locked(entry, "", victims)
            elif not entry.scope.is_alive(entry.resource):
                self._remove_locked(entry, "dead", victims)
            else:
                self._enforce_caps_locked(entry.scope, victims)
                if not entry.closed:
                    self._ensure_reaper_locked()
        self._close_victims(victims)

    def _peek(self, scope: PoolScope[Any], session: str) -> Any:
        with self._cond:
            entry = self._index.get((scope.token, session))
            return entry.resource if entry is not None else None

    def _items(self, scope: PoolScope[Any], *, keyed_only: bool) -> List[Tuple[Optional[str], Any, int]]:
        with self._cond:
            return [(e.session, e.resource, e.in_use) for e in self._entries
                    if e.scope is scope and not (keyed_only and (e.session is None or e.doomed))]

    def _touch(self, scope: PoolScope[Any], session: str) -> None:
        with self._cond:
            entry = self._index.get((scope.token, session))
            if entry is not None:
                entry.last_used = time.monotonic()

    def _discard_key(self, scope: PoolScope[Any], session: str) -> None:
        victims: List[_Entry] = []
        with self._cond:
            entry = self._index.get((scope.token, session))
            if entry is not None:
                self._detach_locked(entry, "discarded", victims)
        self._close_victims(victims)

    @staticmethod
    def _close_victims(victims: List[_Entry]) -> None:
        for entry in victims:
            _run_close(f"pooled {entry.scope.label} session", lambda e=entry: e.scope.close_resource(e.resource))

    def _close_scopes(self, scopes: List[PoolScope[Any]], timeout: float) -> int:
        """Close every session of `scopes` (leased ones too) in parallel; returns how many were escalated."""
        tokens = {s.token for s in scopes}
        victims: List[_Entry] = []
        with self._cond:
            for entry in [e for e in self._entries if e.scope.token in tokens]:
                self._remove_locked(entry, "", victims)
        return self._close_entries_bounded(victims, timeout)

    @staticmethod
    def _close_entries_bounded(entries: List[_Entry], timeout: float) -> int:
        items = [(f"pooled {e.scope.label} session", (lambda e=e: e.scope.close_resource(e.resource)),
                  e.scope.process_of(e.resource)) for e in entries]
        return close_in_parallel(items, timeout) if items else 0

    # ------------------------------------------------------------------ TTL reaper
    def _ensure_reaper_locked(self) -> None:
        if self._closed or self.config.idle_ttl_s <= 0 or self._reaper is not None:
            return
        reaper = threading.Thread(target=self._reap_loop, daemon=True, name="concile-session-reaper")
        self._reaper = reaper
        reaper.start()

    def _next_expiry_locked(self) -> Optional[float]:
        idle = [e.last_used for e in self._entries if self._idle_locked(e)]
        return min(idle) + self.config.idle_ttl_s if idle else None

    def _reap_loop(self) -> None:
        me = threading.current_thread()
        while True:
            victims: List[_Entry] = []
            with self._cond:
                while True:
                    if self._reaper is not me:
                        return
                    due = None if self._closed else self._next_expiry_locked()
                    if due is None:
                        self._reaper = None  # restarted on demand by the next idle session
                        return
                    remaining = due - time.monotonic()
                    if remaining <= 0:
                        break
                    self._cond.wait(remaining)
                now = time.monotonic()
                cutoff = now - self.config.idle_ttl_s
                for entry in [e for e in self._entries if self._idle_locked(e) and e.last_used <= cutoff]:
                    if entry.scope.is_busy(entry.resource):
                        entry.last_used = now  # still working without a lease: its idle time starts afterwards
                    else:
                        self._remove_locked(entry, "ttl", victims)
            self._close_victims(victims)

    # ------------------------------------------------------------------ shutdown and metrics
    def close_all(self, timeout: float = DEFAULT_CLOSE_TIMEOUT_S) -> Dict[str, int]:
        """Shutdown (C.5 step 6): close every session, then every adopted adapter, in parallel and bounded.

        Idempotent; later `acquire` calls raise `SessionPoolClosed`.
        """
        victims: List[_Entry] = []
        with self._cond:
            self._closed = True
            for entry in list(self._entries):
                self._remove_locked(entry, "", victims)
            adapters, self._adapters = self._adapters, []
            self._cond.notify_all()
        escalated = self._close_entries_bounded(victims, timeout)
        late_adapters = close_in_parallel(
            [(f"adapter {type(a).__name__}", a.close, None) for a in adapters if callable(getattr(a, "close", None))],
            timeout,
        )
        return {"sessions": len(victims), "escalated": escalated, "adapters": len(adapters),
                "adapters_late": late_adapters}

    def metrics(self) -> Dict[str, Any]:
        """Sizes and counters for `worker/status` (`session_pool`)."""
        with self._cond:
            groups: Dict[str, Dict[str, int]] = {}
            for group, cap in self.config.group_max.items():
                groups[group] = {"sessions": 0, "in_use": 0, "max_per_instance": int(cap)}
            for entry in self._entries:
                row = groups.setdefault(entry.scope.group, {"sessions": 0, "in_use": 0,
                                                            "max_per_instance": self.config.max_for(entry.scope.group)})
                row["sessions"] += 1
                row["in_use"] += 1 if entry.in_use else 0
            in_use = sum(1 for e in self._entries if e.in_use)
            return {
                "max_sessions": self.config.max_sessions,
                "idle_ttl_s": self.config.idle_ttl_s,
                "sessions": len(self._entries),
                "in_use": in_use,
                "idle": len(self._entries) - in_use,
                "groups": groups,
                "evictions": dict(self._evictions),
                "created": self._created,
                "reused": self._reused,
                "adapters": len(self._adapters),
                "reaper_running": self._reaper is not None,
                "closed": self._closed,
            }
