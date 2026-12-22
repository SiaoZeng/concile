"""Room access vs. room creation (P0-3 follow-up) and the fail-closed stored access default.

Addressing a room by id is an access: an unknown id (never created, or deleted) is rejected with a
localized error and never creates the room, so nothing that arrives after `delete_room` can resurrect
it. An open without an id can bootstrap the first room globally or for a requested project.
"""

from __future__ import annotations

import sys
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import concile_server
from concile.dispatch_models import SendRequest
from concile.event_log import EventLog
from concile.event_log_rooms import RoomNotFoundError
from concile.i18n import t
from concile.orchestrator import ConcileOrchestrator


class Env:
    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("CONCILE_DATA_DIR", str(tmp_path / "data"))
        monkeypatch.setenv("CONCILE_LANG", "en")
        self.log = EventLog(db_path=tmp_path / "concile.db")
        self.orch = ConcileOrchestrator(event_log=self.log)
        self.srv = concile_server.ConcileServer(self.orch)

    def dispatch(self, **args):
        return self.srv._tool_app_dispatch(args)

    def room_ids(self):
        return {r["room_id"] for r in self.log.list_rooms(limit=200)}

    def close(self) -> None:
        self.orch.close()
        self.log.close()


@pytest.fixture
def env(tmp_path, monkeypatch):
    e = Env(tmp_path, monkeypatch)
    yield e
    e.close()


def _created_room(env: Env) -> str:
    reply = env.dispatch(action="create_room", title="Access", workspace="")
    assert not reply.get("is_error"), reply
    return reply["structured"]["room"]["room_id"]


def test_invalid_stored_default_access_mode_fails_closed(env):
    rid = env.log.create_room(title="Legacy", default_access_mode="full-access")["room_id"]
    with env.log._write() as conn:
        conn.execute("UPDATE rooms SET default_access_mode = 'yolo-unknown' WHERE room_id = ?", (rid,))
    assert env.log.get_room(rid)["default_access_mode"] == "read-only"
    assert next(r for r in env.log.list_rooms() if r["room_id"] == rid)["default_access_mode"] == "read-only"


@pytest.mark.parametrize("args", [
    {"action": "send", "prompt": "@codex are you there?"},
    {"action": "record_decision", "prompt": "Ship it"},
    {"action": "update_room", "title": "Renamed"},
    {"action": "update_seats", "seat_configs": [{"handle": "codex", "provider": "codex", "enabled": True}]},
    {"action": "set_access_all", "access_mode": "full-access"},
    {"action": "copy_room"},
    {"action": "stop_run"},
    {"action": "set_locale", "locale": "de"},
])
def test_dispatch_after_delete_does_not_resurrect_room(env, args):
    rid = _created_room(env)
    deleted = env.dispatch(action="delete_room", room_id=rid)
    assert not deleted.get("is_error"), deleted
    assert env.log.get_room(rid) is None

    request_id = uuid.uuid4().hex
    reply = env.dispatch(room_id=rid, client_request_id=request_id, **args)

    assert reply.get("is_error") is True, reply
    assert reply["text"] == t("room.not_found", "en", room=rid)
    assert env.log.get_room(rid) is None
    assert rid not in env.room_ids()
    # Refused before any state change: a known outcome, journaled as `failed` (not `outcome_unknown`).
    assert env.orch.ledger.get_request(request_id, scope_room_id=rid)["status"] == "failed"
    assert env.log.get_locale() != "de"


def test_dispatch_to_never_created_room_id_is_rejected(env):
    reply = env.dispatch(action="record_decision", room_id="room_ghost", prompt="Hello")
    assert reply.get("is_error") is True
    assert reply["text"] == t("room.not_found", "en", room="room_ghost")
    assert env.room_ids() == set()


def test_state_poll_and_open_reject_unknown_room_ids(env):
    rid = _created_room(env)
    assert env.srv._tool_app_state({"room_id": rid})["structured"]["room"]["room_id"] == rid
    env.dispatch(action="delete_room", room_id=rid)

    with pytest.raises(RoomNotFoundError) as poll_err:
        env.srv._tool_app_state({"room_id": rid})
    assert str(poll_err.value) == t("room.not_found", "en", room=rid)
    with pytest.raises(RoomNotFoundError):
        env.srv._tool_open({"room_id": rid})
    with pytest.raises(RoomNotFoundError):
        env.srv._tool_open({"room_id": "room_never", "workspace": str(Path.cwd())})
    assert rid not in env.room_ids() and "room_never" not in env.room_ids()


def test_localized_room_not_found(env):
    env.log.set_locale("de")
    reply = env.dispatch(action="copy_room", room_id="room_missing")
    assert reply["text"] == t("room.not_found", "de", room="room_missing")
    assert reply["text"] != t("room.not_found", "en", room="room_missing")


def test_explicit_create_paths_still_create_rooms(env):
    # First-run bootstrap: a poll without a room id on an empty database creates the first room.
    first = env.srv._tool_app_state({})["structured"]["room"]["room_id"]
    assert env.room_ids() == {first}
    # Opening / dispatching without a room id uses the most recent room instead of creating one.
    assert env.srv._tool_open({})["structured"]["room"]["room_id"] == first
    decision = env.dispatch(action="record_decision", prompt="Default room")
    assert not decision.get("is_error"), decision
    assert decision["structured"]["room"]["room_id"] == first
    assert env.room_ids() == {first}
    # `create_room` is the explicit create path.
    second = _created_room(env)
    assert env.room_ids() == {first, second}
    # Accessing an existing room works and keeps it.
    assert env.srv._tool_open({"room_id": second})["structured"]["room"]["room_id"] == second
    renamed = env.dispatch(action="update_room", room_id=second, title="Renamed")
    assert renamed["structured"]["room"]["title"] == "Renamed"


def test_ensure_room_must_exist_never_inserts(env):
    with pytest.raises(RoomNotFoundError):
        env.log.ensure_room(room_id="room_absent", title="Nope", must_exist=True)
    assert env.log.get_room("room_absent") is None
    rid = env.log.create_room(title="Present")["room_id"]
    assert env.log.ensure_room(room_id=rid, title="Updated", must_exist=True)["title"] == "Updated"


def test_unscoped_entrypoint_and_boot_poll_agree_despite_pins_and_archives(env):
    first, current, archived = [_created_room(env) for _ in range(3)]
    env.log.set_room_flags(first, pinned=True)
    env.log.set_room_flags(archived, archived=True)
    assert env.log.list_rooms()[0]["room_id"] == first
    for call in (env.srv._tool_open, env.srv._tool_app_state):
        assert call({})["structured"]["room"]["room_id"] == current
    assert env.srv._tool_open({"room_id": archived})["structured"]["room"]["room_id"] == archived


def test_open_by_project_selects_or_bootstraps_without_rebinding_other_rooms(env, tmp_path):
    a, b, c = [tmp_path / name for name in ("alpha", "beta", "gamma")]
    for path in (a, b, c):
        path.mkdir()

    def project(path):
        return env.srv._tool_open({"workspace": str(path)})["structured"]["room"]

    old = project(a)
    current = env.log.create_room(workspace_path=str(a))
    env.log.set_room_flags(old["room_id"], pinned=True)
    archive = env.log.create_room(workspace_path=str(a))
    env.log.set_room_flags(archive["room_id"], archived=True)
    other = project(b)
    rid = other["room_id"]
    env.log.add_room_dir(rid, str(a))
    env.log.upsert_seat_session(rid, "codex", external_thread_id="keep")
    before = env.log.get_room(rid)
    assert project(b / ".." / "alpha")["room_id"] == current["room_id"]
    fresh = project(c)
    assert fresh["workspace_path"] == str(c.resolve())
    assert project(c)["room_id"] == fresh["room_id"]
    assert len(env.room_ids()) == 5
    assert env.log.get_room(rid) == before
    assert env.log.get_seat_session(rid, "codex")["external_thread_id"] == "keep"


def test_invalid_project_never_clears_a_workspace_or_creates_a_room(env, tmp_path):
    room = env.orch.open_room(None, str(tmp_path))
    for rid in (None, room["room_id"]):
        for invalid in (str(tmp_path / "absent"), "."):
            with pytest.raises(ValueError, match="existing project directory"):
                env.orch.open_room(rid, invalid)
    assert env.room_ids() == {room["room_id"]}
    assert env.log.get_room(room["room_id"])["workspace_path"] == str(tmp_path.resolve())


def test_two_entrypoints_bootstrap_the_same_workspace_once(env, tmp_path, monkeypatch):
    # Both tabs see the same miss before either attempts to create the project room.
    barrier = threading.Barrier(2, timeout=5)
    original = env.log.latest_room

    def simultaneous_lookup(workspace):
        found = original(workspace)
        barrier.wait()
        return found

    monkeypatch.setattr(env.log, "latest_room", simultaneous_lookup)
    with ThreadPoolExecutor(max_workers=2) as pool:
        tabs = [pool.submit(env.orch.open_room, None, str(tmp_path)) for _ in range(2)]
        rooms = [tab.result(timeout=10) for tab in tabs]
    assert rooms[0] == rooms[1]
    assert env.room_ids() == {rooms[0]["room_id"]}


def test_send_message_to_unknown_room_is_a_localized_not_found(env):
    with pytest.raises(RoomNotFoundError) as err:
        env.orch.send_message(SendRequest(room_id="room_gone", prompt="@codex hi"))
    assert isinstance(err.value, ValueError)
    assert str(err.value) == t("room.not_found", "en", room="room_gone")
    assert env.log.get_room("room_gone") is None
