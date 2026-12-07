"""`providers.pool.SessionPool` (plan v1.1 task 3J, pattern M13): one owner of every warm provider process."""

from __future__ import annotations

import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from concile.event_log import EventLog
from concile.orchestrator import ConcileOrchestrator
from concile.pi_adapter import PiAdapter, PiRpcClient
from concile.proc_utils import popen_group_kwargs
from concile.providers.pool import (
    DEFAULT_GROUP_MAX,
    PoolBinding,
    PoolConfig,
    SessionBusyError,
    SessionPool,
    SessionPoolClosed,
    SessionPoolExhausted,
)


class _Res:
    """A pooled stand-in resource that records its close."""

    def __init__(self, name: str) -> None:
        self.name = name
        self.closed = threading.Event()
        self.alive = True

    def close(self) -> None:
        self.closed.set()


def _scope(pool: SessionPool, group: str = "g", **kw: Any) -> Any:
    binding = PoolBinding()
    binding.bind(pool)
    return binding.scope(group, close=_Res.close, alive=lambda r: r.alive, **kw)


def _pool(**kw: Any) -> SessionPool:
    cfg = dict(max_sessions=64, idle_ttl_s=0.0, group_max={"g": 16, "h": 16})
    cfg.update(kw)
    return SessionPool(PoolConfig(**cfg))


def _use(scope: Any, key: str, fingerprint: str = "") -> _Res:
    lease = scope.acquire(key, lambda: _Res(key), fingerprint=fingerprint)
    res = lease.resource
    lease.release()
    return res


def test_lru_cap_per_scope_evicts_least_recently_used_idle_session():
    pool = _pool(group_max={"g": 2})
    scope = _scope(pool)
    a, b = _use(scope, "a"), _use(scope, "b")
    assert _use(scope, "a") is a  # reuse refreshes recency: `b` is now the LRU session
    c = _use(scope, "c")
    assert b.closed.is_set() and not a.closed.is_set() and not c.closed.is_set()
    assert scope.peek("b") is None and scope.peek("a") is a
    metrics = pool.metrics()
    assert metrics["evictions"]["lru"] == 1 and metrics["sessions"] == 2 and metrics["reused"] == 1


def test_global_budget_spans_groups_and_refuses_when_everything_is_leased():
    pool = _pool(max_sessions=2)
    g, h = _scope(pool, "g"), _scope(pool, "h")
    a = _use(g, "a")
    b = _use(h, "b")
    c = _use(g, "c")  # budget full: the LRU idle session of ANY group goes
    assert a.closed.is_set() and not b.closed.is_set() and not c.closed.is_set()
    assert pool.metrics()["evictions"]["budget"] == 1
    held = [g.acquire("c", lambda: _Res("c")), h.acquire("b", lambda: _Res("b"))]
    with pytest.raises(SessionPoolExhausted):
        h.acquire("d", lambda: _Res("d"))
    with pytest.raises(SessionPoolExhausted):
        g.ephemeral(lambda: _Res("e"))
    for lease in held:
        lease.release()
    assert pool.metrics()["in_use"] == 0


def test_session_in_use_is_never_evicted_by_cap_budget_or_ttl():
    pool = _pool(max_sessions=2, group_max={"g": 1}, idle_ttl_s=0.05)
    scope = _scope(pool)
    held = scope.acquire("busy", lambda: _Res("busy"))
    other = _use(scope, "other")  # over the cap of 1: only the idle one may go
    assert other.closed.is_set() and not held.resource.closed.is_set()
    time.sleep(0.3)  # far beyond the TTL while leased
    assert not held.resource.closed.is_set() and scope.peek("busy") is held.resource
    held.release()
    assert held.resource.closed.wait(2.0)  # idle now: the reaper closes it after the TTL
    assert pool.metrics()["evictions"]["ttl"] == 1


def test_busy_hook_keeps_an_unleased_working_session_from_ttl_lru_and_budget_eviction():
    """A session that works without a lease (an ACP post-settle continuation) counts as in use: the reaper
    restarts its idle deadline instead of closing it, and LRU / budget pick other idle sessions or refuse."""
    pool = _pool(max_sessions=2, group_max={"g": 1, "h": 16}, idle_ttl_s=0.05)
    working: set = set()
    binding = PoolBinding()
    binding.bind(pool)
    scope = binding.scope("g", close=_Res.close, alive=lambda r: r.alive, busy=lambda r: r.name in working)
    worker = _use(scope, "worker")
    working.add("worker")
    other = _use(scope, "other")  # over the scope cap of 1: the busy one is skipped, the idle new one goes (lru)
    assert other.closed.is_set() and not worker.closed.is_set()
    h = _scope(pool, "h")
    idle = _use(h, "idle")
    with pytest.raises(SessionPoolExhausted):  # budget of 2: one busy, one leased -> nothing may be evicted
        held = h.acquire("idle", lambda: _Res("idle"))
        try:
            h.acquire("new", lambda: _Res("new"))
        finally:
            held.release()
    time.sleep(0.3)  # many TTLs while busy and unleased
    assert not worker.closed.is_set() and scope.peek("worker") is worker
    assert idle.closed.is_set()  # the reaper kept running and closed the idle session of the other scope
    working.discard("worker")
    assert worker.closed.wait(2.0)  # done working: idled out after the TTL
    assert pool.metrics()["evictions"] == {**pool.metrics()["evictions"], "ttl": 2, "lru": 1, "budget": 0}


def test_ttl_reaper_closes_idle_sessions_and_exits_without_polling(monkeypatch):
    pool = _pool(idle_ttl_s=0.4)
    scope = _scope(pool)
    assert pool.metrics()["reaper_running"] is False  # nothing idle: no thread at all
    reaper_waits: List[Optional[float]] = []
    orig_wait = threading.Condition.wait

    def _traced(cond: Any, timeout: Optional[float] = None) -> bool:
        if threading.current_thread().name == "concile-session-reaper":
            reaper_waits.append(timeout)
        return orig_wait(cond, timeout)

    monkeypatch.setattr(threading.Condition, "wait", _traced)
    res = _use(scope, "a")
    assert pool.metrics()["reaper_running"] is True
    time.sleep(0.2)
    assert not res.closed.is_set()
    assert len(reaper_waits) == 1 and 0.0 < reaper_waits[0] <= 0.4  # one wait until the deadline, no polling
    assert res.closed.wait(2.0)
    deadline = time.monotonic() + 2.0
    while pool.metrics()["reaper_running"] and time.monotonic() < deadline:
        time.sleep(0.01)
    assert pool.metrics()["reaper_running"] is False  # nothing idle left: the reaper exited
    assert len(reaper_waits) == 1
    assert pool.metrics()["evictions"]["ttl"] == 1 and scope.peek("a") is None


def test_reaper_keeps_a_session_leased_again_after_its_deadline_was_computed():
    pool = _pool(idle_ttl_s=0.3)
    scope = _scope(pool)
    res = _use(scope, "a")
    time.sleep(0.2)
    lease = scope.acquire("a", lambda: _Res("a2"))  # leased again before the deadline
    assert lease.resource is res
    time.sleep(0.3)  # the reaper wakes at the old deadline and must keep it
    assert not res.closed.is_set()
    lease.release()
    assert res.closed.wait(2.0)


def test_config_change_creates_a_new_session_and_retires_the_stale_one():
    pool = _pool()
    scope = _scope(pool)
    old = _use(scope, "seat", fingerprint="model=a")
    lease = scope.acquire("seat", lambda: _Res("new"), fingerprint="model=b")
    assert lease.fresh and lease.resource is not old and old.closed.is_set()
    # A leased stale session is retired: closed once its lease ends, never handed out again.
    other = scope.acquire("seat", lambda: _Res("newer"), fingerprint="model=c")
    assert not lease.resource.closed.is_set() and other.resource.name == "newer"
    lease.release()
    assert lease.resource.closed.is_set() and scope.peek("seat") is other.resource
    other.release()
    assert pool.metrics()["evictions"]["config"] == 2


def test_dead_idle_session_is_replaced_and_exclusive_lease_refuses_a_second_holder():
    pool = _pool()
    scope = _scope(pool)
    res = _use(scope, "a")
    res.alive = False
    fresh = scope.acquire("a", lambda: _Res("a2"), exclusive=True)
    assert fresh.resource.name == "a2" and res.closed.is_set()
    assert pool.metrics()["evictions"]["dead"] == 1
    with pytest.raises(SessionBusyError):
        scope.acquire("a", lambda: _Res("a3"), exclusive=True)
    fresh.release()


def test_ephemeral_lease_is_closed_on_release_unless_bound_to_a_session():
    pool = _pool()
    scope = _scope(pool)
    with scope.ephemeral(lambda: _Res("probe")) as lease:
        probe = lease.resource
    assert probe.closed.is_set() and pool.metrics()["sessions"] == 0
    lease = scope.ephemeral(lambda: _Res("bound"), fingerprint="fp")
    lease.bind("sid-1")  # the provider reported its session id
    lease.release()
    again = scope.acquire("sid-1", lambda: _Res("other"), fingerprint="fp")
    assert again.resource.name == "bound" and not again.fresh
    again.discard()
    again.release()
    assert again.resource.closed.is_set() and scope.peek("sid-1") is None


def test_concurrent_acquire_release_keeps_refcounts_and_never_duplicates_sessions():
    pool = _pool(max_sessions=64)
    scope = _scope(pool)
    created: List[str] = []
    holders: Dict[str, int] = {}
    lock = threading.Lock()
    errors: List[BaseException] = []

    def factory(key: str) -> _Res:
        created.append(key)
        return _Res(key)

    def worker(n: int) -> None:
        try:
            for i in range(300):
                key = f"k{(n + i) % 4}"
                try:
                    lease = scope.acquire(key, lambda k=key: factory(k), exclusive=True)
                except SessionBusyError:
                    continue
                with lock:
                    holders[key] = holders.get(key, 0) + 1
                    assert holders[key] == 1, "two exclusive holders of one session"
                with lock:
                    holders[key] -= 1
                lease.release()
        except BaseException as exc:  # noqa: BLE001 - surfaced through `errors` below
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(12)]
    for th in threads:
        th.start()
    for th in threads:
        th.join(30)
    assert not errors
    metrics = pool.metrics()
    assert sorted(created) == ["k0", "k1", "k2", "k3"]  # every key created once, then reused
    assert metrics["in_use"] == 0 and metrics["sessions"] == 4


def test_close_all_kills_a_child_that_ignores_sigterm_after_the_timeout(tmp_path: Path):
    child = subprocess.Popen(
        [sys.executable, "-c",
         "import signal, sys, time\n"
         "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
         "print('ready', flush=True)\n"
         "time.sleep(60)\n"],
        stdout=subprocess.PIPE, text=True, **popen_group_kwargs())
    try:
        assert child.stdout is not None and child.stdout.readline().strip() == "ready"

        def polite_close(proc: "subprocess.Popen[str]") -> None:
            proc.send_signal(signal.SIGTERM)
            proc.wait()  # never returns on its own: the child ignores SIGTERM

        pool = _pool()
        binding = PoolBinding()
        binding.bind(pool)
        scope = binding.scope("g", close=polite_close, process=lambda proc: proc)
        quiet = _scope(pool, "h")
        scope.acquire("stubborn", lambda: child).release()
        other = _use(quiet, "quiet")
        t0 = time.monotonic()
        summary = pool.close_all(timeout=0.5)
        elapsed = time.monotonic() - t0
        assert summary["sessions"] == 2 and summary["escalated"] == 1
        assert other.closed.is_set()
        assert child.wait(timeout=5.0) == -signal.SIGKILL
        assert elapsed < 5.0, elapsed
        with pytest.raises(SessionPoolClosed):
            scope.acquire("late", lambda: child)
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()
        if child.stdout is not None:
            child.stdout.close()


def test_close_all_closes_adopted_adapters_and_adapter_close_closes_its_sessions():
    pool = _pool()
    closed: List[str] = []

    class _Adapter:
        def __init__(self) -> None:
            self.binding = PoolBinding()
            self.scope = self.binding.scope("g", close=_Res.close)

        def bind_session_pool(self, p: SessionPool) -> None:
            self.binding.bind(p)

        def close(self) -> None:
            closed.append("adapter")
            self.binding.close()

    adapter = _Adapter()
    private = _use(adapter.scope, "before")  # on the adapter's private pool
    pool.adopt(adapter)
    assert private.closed.is_set()  # sessions of the private pool do not survive the move
    held = adapter.scope.acquire("seat", lambda: _Res("seat"))
    assert pool.owns(adapter) and pool.metrics()["sessions"] == 1
    summary = pool.close_all()
    assert held.resource.closed.is_set() and closed == ["adapter"]
    assert summary == {"sessions": 1, "escalated": 0, "adapters": 1, "adapters_late": 0}
    held.release()  # a lease that outlived shutdown ends without a second close


def test_pool_config_from_env_defaults_overrides_and_invalid_values():
    default = PoolConfig.from_env({})
    assert default.max_sessions == 64 and default.idle_ttl_s == 600.0
    assert dict(default.group_max) == dict(DEFAULT_GROUP_MAX) == {"agy": 16, "agy_acp": 16, "pi": 16, "acp": 32}
    cfg = PoolConfig.from_env({"CONCILE_POOL_MAX_SESSIONS": "8", "CONCILE_POOL_IDLE_TTL_S": "0",
                               "CONCILE_POOL_MAX_AGY_ACP": "3", "CONCILE_POOL_MAX_PI": "zero"})
    assert cfg.max_sessions == 8 and cfg.idle_ttl_s == 0.0
    assert cfg.max_for("agy_acp") == 3 and cfg.max_for("pi") == 16  # invalid value -> default
    assert PoolConfig.from_env({"CONCILE_POOL_MAX_SESSIONS": "0"}).max_sessions == 64


def test_pi_warm_process_lives_in_the_adopting_pool(tmp_path: Path):
    """Pi adapters lease their RPC clients from the pool that adopted them (reuse, metrics, close)."""
    pool = _pool(group_max={"pi": 16})
    adapter = PiAdapter(pi_bin="/bin/true")
    pool.adopt(adapter)
    lease = adapter._warm.acquire("sid", lambda: PiRpcClient(pi_bin="/bin/true"), fingerprint="fp")
    assert pool.metrics()["groups"]["pi"]["sessions"] == 1
    lease.release()  # never started: not alive, dropped as dead
    assert pool.metrics()["groups"]["pi"]["sessions"] == 0 and pool.metrics()["evictions"]["dead"] == 1
    adapter.close()


def test_orchestrator_pool_owns_every_instance_adapter_and_closes_through_close_all(tmp_path: Path):
    log = EventLog(tmp_path / "concile.db")
    orch = ConcileOrchestrator(event_log=log)
    try:
        adapters = orch.instances.all_adapters()
        assert adapters and all(orch.session_pool.owns(a) for a in adapters)
        assert orch.session_pool_metrics()["adapters"] == len(adapters)
        assert orch.session_pool is orch.agy._pool_binding.pool  # bound, not a private pool
        retired: List[Any] = []
        victim = adapters[-1]
        real_close = victim.close
        victim.close = lambda: (retired.append(victim), real_close())  # type: ignore[method-assign]
        orch.instances._close_adapter(victim)  # what `reload_provider_instances` does for a replaced instance
        assert retired == [victim] and not orch.session_pool.owns(victim)
    finally:
        orch.close()
        log.close()
    metrics = orch.session_pool_metrics()
    assert metrics["closed"] is True and metrics["adapters"] == 0 and metrics["sessions"] == 0
