"""Room access vs. room creation (P0-3 follow-up) and the fail-closed stored access default.

Addressing a room by id is an access: an unknown id (never created, or deleted) is rejected with a
localized error and never creates the room, so nothing that arrives after `delete_room` can resurrect
it. Rooms are created only by `create_room` and by the first-run bootstrap that runs without a room id.
"""

from __future__ import annotations

import sys
import uuid
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import concile_server  # noqa: E402
from concile.event_log import EventLog  # noqa: E402
from concile.event_log_rooms import RoomNotFoundError  # noqa: E402
from concile.i18n import t  # noqa: E402
from concile.orchestrator import ConcileOrchestrator  # noqa: E402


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


def test_send_message_to_unknown_room_is_a_localized_not_found(env):
    with pytest.raises(RoomNotFoundError) as err:
        env.orch.send_message(room_id="room_gone", prompt="@codex hi")
    assert isinstance(err.value, ValueError)
    assert str(err.value) == t("room.not_found", "en", room="room_gone")
    assert env.log.get_room("room_gone") is None
