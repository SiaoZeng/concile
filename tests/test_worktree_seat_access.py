"""A Git checkout changes the working directory, independently of the seat's access policy."""

from contextlib import closing
from pathlib import Path

import pytest

from test_concile_characterization import Harness, _seat
from test_concile_worktrees import _init_repo


@pytest.mark.parametrize("access,plan,expected", [
    ("full-access", False, "full-access"),
    ("turbo", False, "turbo"),
    ("workspace-edit", False, "workspace-edit"),
    ("read-only", False, "read-only"),
    ("turbo", True, "read-only"),
])
def test_worktree_preserves_seat_policy_and_projects_bound_directory(tmp_path, monkeypatch, access, plan, expected):
    seat = dict(_seat("codex", "codex", "", access), plan_mode=plan)
    with closing(Harness(tmp_path, monkeypatch, seats=[seat])) as h:
        _init_repo(Path(h.workspace))
        scopes = h.orch.scopes
        before = scopes.compute_seat_policy_hash(h.room_id, "codex")
        h.finish(h.send_async("/worktree enable"))
        room = h.log.get_room(h.room_id)
        cwd = h.log.worktree_binding(h.room_id, "codex")
        assert Path(cwd).is_dir() and cwd != h.workspace
        assert scopes.seat_execution_scope(room, room["seat_configs"][0]) == (cwd, expected)
        assert scopes.compute_seat_policy_hash(h.room_id, "codex") not in ("", before)
        policy = h.orch.get_snapshot(h.room_id)["effective_seat_policies"]["codex"]
        assert policy["configured_access_mode"] == access
        assert policy["effective_access_mode"] == expected
        assert not policy.get("access_mode_locked")
        h.finish(h.send_async("Check this checkout"))
        call, = h.providers["codex"].calls
        assert call["access_mode"] == expected
        assert f"Workspace: {cwd}" in call["prompt"].splitlines()
        assert "assigned Git worktree" in call["prompt"]
        assert h.log.get_room(h.room_id)["workspace_path"] == h.workspace


def test_non_git_primary_writer_retains_exclusive_writes(tmp_path, monkeypatch):
    with closing(Harness(tmp_path, monkeypatch)) as h:
        scopes = h.orch.scopes
        scopes.activate_isolation(h.log.get_room(h.room_id), ["codex", "pi"], provision=False, primary_writer="codex")
        room = h.log.get_room(h.room_id)
        assert [scopes.seat_execution_scope(room, cfg) for cfg in room["seat_configs"]] == [
            (h.workspace, "full-access"), (h.workspace, "read-only")]
        policies = h.orch.get_snapshot(h.room_id)["effective_seat_policies"]
        assert not policies["codex"].get("access_mode_locked")
        assert policies["pi"]["access_mode_locked"]


def test_unbound_worktree_cannot_be_repaired_by_raising_access(tmp_path, monkeypatch):
    with closing(Harness(tmp_path, monkeypatch)) as h:
        h.log.set_room_worktree_enabled(h.room_id, True)
        policy = h.orch.get_snapshot(h.room_id)["effective_seat_policies"]["codex"]
        assert policy["blocked"] and policy["access_mode_locked"]
        assert policy["effective_access_mode"] == "unavailable"


@pytest.mark.parametrize("mode", ["off", "group"])
def test_shared_editors_coordinate_without_a_primary_writer(tmp_path, monkeypatch, mode):
    gates = ["codex:before_return", "pi:before_return"]
    with closing(Harness(tmp_path, monkeypatch, gates=gates, auto_mode=mode)) as h:
        box = h.send_async("Implement the change together")
        try:
            for gate in gates:
                h.gates.wait_reached(gate)
        finally:
            h.gates.release_all()
        h.finish(box)
        for name in ("codex", "pi"):
            call, = h.providers[name].calls
            assert call["access_mode"] == "full-access"
            assert f"Workspace: {h.workspace}" in call["prompt"].splitlines()
            assert "agree on file ownership" in call["prompt"]
