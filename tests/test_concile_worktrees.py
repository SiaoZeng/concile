"""Unit tests for per-seat Git worktree isolation, verified patching, and safe pruning (Slice E.1)."""

from __future__ import annotations

import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from concile.worktree_manager import (  # noqa: E402
    WorktreeDirtyError,
    WorktreeDisabledError,
    WorktreeDriftError,
    WorktreeManager,
    WorktreeSecurityError,
)


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_repo(repo_dir: Path) -> str:
    repo_dir.mkdir(parents=True, exist_ok=True)
    _git(repo_dir, "init")
    _git(repo_dir, "config", "user.name", "Concile Tester")
    _git(repo_dir, "config", "user.email", "tester@concile.local")
    (repo_dir / "app.py").write_text("def greet():\n    return 'hello'\n", encoding="utf-8")
    (repo_dir / "README.md").write_text("# Demo Repo\n", encoding="utf-8")
    _git(repo_dir, "add", ".")
    _git(repo_dir, "commit", "-m", "initial commit")
    return _git(repo_dir, "rev-parse", "HEAD")


def test_two_writers_edit_same_file_in_isolated_worktrees_without_cross_mutation(tmp_path):
    repo = tmp_path / "repo"
    base_commit = _init_repo(repo)
    data_dir = tmp_path / "data"
    mgr = WorktreeManager(data_dir)

    plan = mgr.plan_writer_isolation(repo, ["codex", "claude"], room_id="room_iso")
    assert plan["mode"] == "git_worktree"
    assert plan["provisioned"] is True
    assert plan["base_commit"] == base_commit

    wt_codex = Path(plan["worktrees"]["codex"]["worktree_path"])
    wt_claude = Path(plan["worktrees"]["claude"]["worktree_path"])
    assert wt_codex != wt_claude
    assert plan["worktrees"]["codex"]["base_commit"] == base_commit
    assert plan["worktrees"]["claude"]["base_commit"] == base_commit
    assert plan["worktrees"]["codex"]["current_head"] == base_commit
    assert plan["worktrees"]["claude"]["current_head"] == base_commit

    # Newly created worktrees stay 100% clean (sibling metadata stored outside git working tree)
    assert plan["worktrees"]["codex"]["clean"] is True
    assert plan["worktrees"]["claude"]["clean"] is True
    assert _git(wt_codex, "status", "--porcelain") == ""
    assert _git(wt_claude, "status", "--porcelain") == ""

    # Directories enforce 0700 permissions
    for d in (data_dir / "worktrees", data_dir / "worktrees" / "room_iso", wt_codex, wt_claude):
        assert stat.S_IMODE(os.stat(d).st_mode) == 0o700

    # Both seats edit the EXACT SAME file (`app.py`) simultaneously without cross-mutation
    (wt_codex / "app.py").write_text("def greet():\n    return 'codex'\n", encoding="utf-8")
    (wt_claude / "app.py").write_text("def greet():\n    return 'claude'\n", encoding="utf-8")

    # Canonical repo and peer worktree remain untouched
    assert "hello" in (repo / "app.py").read_text(encoding="utf-8")
    assert "codex" in (wt_codex / "app.py").read_text(encoding="utf-8")
    assert "claude" in (wt_claude / "app.py").read_text(encoding="utf-8")

    insp_codex = mgr.inspect_worktree("room_iso", "codex")
    insp_claude = mgr.inspect_worktree("room_iso", "claude")
    assert insp_codex["base_commit"] == base_commit
    assert insp_claude["base_commit"] == base_commit
    assert insp_codex["clean"] is False
    assert insp_claude["clean"] is False
    assert insp_codex["changed_files"] == ["app.py"]
    assert insp_claude["changed_files"] == ["app.py"]
    assert "codex" in insp_codex["diff_text"]
    assert "claude" not in insp_codex["diff_text"]
    assert "claude" in insp_claude["diff_text"]
    assert "codex" not in insp_claude["diff_text"]


def test_review_inspect_redaction_and_test_status_recording(tmp_path):
    repo = tmp_path / "repo"
    base_commit = _init_repo(repo)
    mgr = WorktreeManager(tmp_path / "data")

    wt = mgr.provision_worktree("room_rev", "codex", repo)
    wt_path = Path(wt["worktree_path"])
    # Include a secret-like token in diff to confirm egress redaction
    fake_key = "sk-" + "abcdefghijklm" + "nopqrstuvwxyz123456"
    (wt_path / "app.py").write_text(
        f"API_KEY='{fake_key}'\ndef greet():\n    return 'reviewed'\n",
        encoding="utf-8",
    )
    (wt_path / "extra helper.txt").write_text("new untracked content\n", encoding="utf-8")

    ts = mgr.record_test_status(
        "room_rev",
        "codex",
        passed=True,
        command="pytest -q tests/test_app.py",
        summary="3 passed in 0.12s",
        exit_code=0,
    )
    assert ts["passed"] is True
    assert ts["base_commit"] == base_commit
    assert ts["patch_sha256"]

    insp = mgr.inspect_worktree("room_rev", "codex")
    assert insp["base_commit"] == base_commit
    assert insp["current_head"] == base_commit
    assert "app.py" in insp["changed_files"]
    assert "extra helper.txt" in insp["changed_files"]
    assert fake_key not in insp["diff_text"]
    assert "<REDACTED>" in insp["diff_text"]
    assert insp["test_status"]["passed"] is True
    assert insp["test_status"]["command"] == "pytest -q tests/test_app.py"
    assert insp["diff_stat"] != ""


def test_valid_patch_apply_succeeds_and_preserves_unrelated_user_edits(tmp_path):
    repo = tmp_path / "repo"
    base_commit = _init_repo(repo)
    mgr = WorktreeManager(tmp_path / "data")

    wt = mgr.provision_worktree("room_apply", "codex", repo)
    wt_path = Path(wt["worktree_path"])
    (wt_path / "app.py").write_text("def greet():\n    return 'patched'\n", encoding="utf-8")
    (wt_path / "new_module.py").write_text("VALUE = 42\n", encoding="utf-8")

    # User has uncommitted edits on an UNRELATED file in canonical repo
    (repo / "README.md").write_text("# Demo Repo\nUser local notes\n", encoding="utf-8")

    preview = mgr.preview_patch("room_apply", "codex")
    assert preview["base_commit"] == base_commit
    assert preview["head_drifted"] is False
    assert preview["can_apply"] is True
    assert preview["apply_check_ok"] is True
    assert sorted(preview["changed_files"]) == ["app.py", "new_module.py"]

    res = mgr.apply_patch(
        "room_apply",
        "codex",
        expected_base_commit=preview["base_commit"],
        expected_patch_sha256=preview["patch_sha256"],
    )
    assert res["applied"] is True
    assert (repo / "app.py").read_text(encoding="utf-8") == "def greet():\n    return 'patched'\n"
    assert (repo / "new_module.py").read_text(encoding="utf-8") == "VALUE = 42\n"
    # User's unrelated uncommitted edit MUST remain completely intact
    assert "User local notes" in (repo / "README.md").read_text(encoding="utf-8")


def test_patch_drift_detection_refuses_stale_apply_without_mutating_files(tmp_path):
    repo = tmp_path / "repo"
    base_commit = _init_repo(repo)
    mgr = WorktreeManager(tmp_path / "data")

    wt = mgr.provision_worktree("room_drift", "codex", repo)
    wt_path = Path(wt["worktree_path"])
    (wt_path / "app.py").write_text("def greet():\n    return 'v2'\n", encoding="utf-8")

    preview = mgr.preview_patch("room_drift", "codex")
    assert preview["can_apply"] is True

    # Case 1: Wrong expected_patch_sha256 rejected without mutating canonical repo
    with pytest.raises(WorktreeDriftError):
        mgr.apply_patch(
            "room_drift",
            "codex",
            expected_base_commit=base_commit,
            expected_patch_sha256="0" * 64,
        )
    assert "hello" in (repo / "app.py").read_text(encoding="utf-8")

    # Case 2: User modifies the SAME touched file in canonical repo -> drift rejected cleanly
    (repo / "app.py").write_text("def greet():\n    return 'user-local-edit'\n", encoding="utf-8")
    with pytest.raises(WorktreeDriftError):
        mgr.apply_patch(
            "room_drift",
            "codex",
            expected_base_commit=base_commit,
            expected_patch_sha256=preview["patch_sha256"],
        )
    assert (repo / "app.py").read_text(encoding="utf-8") == "def greet():\n    return 'user-local-edit'\n"

    # Case 3: Canonical repo advances HEAD -> stale base commit rejected cleanly
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-m", "advance canonical head")
    preview_after_head = mgr.preview_patch("room_drift", "codex")
    assert preview_after_head["head_drifted"] is True
    assert preview_after_head["can_apply"] is False

    with pytest.raises(WorktreeDriftError):
        mgr.apply_patch(
            "room_drift",
            "codex",
            expected_base_commit=base_commit,
            expected_patch_sha256=preview["patch_sha256"],
        )
    assert (repo / "app.py").read_text(encoding="utf-8") == "def greet():\n    return 'user-local-edit'\n"


def test_preexisting_dirty_worktree_refuses_overwrite_without_reset_or_branch(tmp_path):
    repo = tmp_path / "repo"
    base_commit = _init_repo(repo)
    mgr = WorktreeManager(tmp_path / "data")

    wt = mgr.provision_worktree("room_dirty", "codex", repo)
    wt_path = Path(wt["worktree_path"])
    (wt_path / "app.py").write_text("def greet():\n    return 'dirty-wip'\n", encoding="utf-8")

    # Re-provisioning without explicit reset or new_branch MUST refuse
    with pytest.raises(WorktreeDirtyError):
        mgr.provision_worktree("room_dirty", "codex", repo, base_commit=base_commit)
    assert "dirty-wip" in (wt_path / "app.py").read_text(encoding="utf-8")

    # Explicit new_branch preserves dirty WIP on the new branch
    branched = mgr.provision_worktree("room_dirty", "codex", repo, new_branch="wip/codex-branch")
    assert branched["branch"] == "wip/codex-branch"
    assert "dirty-wip" in (wt_path / "app.py").read_text(encoding="utf-8")

    # Explicit reset_dirty=True cleanly resets back to base_commit
    reset_wt = mgr.provision_worktree("room_dirty", "codex", repo, base_commit=base_commit, reset_dirty=True)
    assert reset_wt["clean"] is True
    assert "hello" in (wt_path / "app.py").read_text(encoding="utf-8")


def test_prune_worktrees_protects_dirty_and_unmanaged_and_prunes_clean(tmp_path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    data_dir = tmp_path / "data"
    mgr = WorktreeManager(data_dir)

    plan = mgr.plan_writer_isolation(repo, ["codex", "claude", "hermes"], room_id="room_prune")
    wt_codex = Path(plan["worktrees"]["codex"]["worktree_path"])
    wt_claude = Path(plan["worktrees"]["claude"]["worktree_path"])
    wt_hermes = Path(plan["worktrees"]["hermes"]["worktree_path"])

    # codex stays 100% clean
    # claude has uncommitted edits (dirty!)
    (wt_claude / "app.py").write_text("def greet():\n    return 'dirty-claude'\n", encoding="utf-8")
    # hermes has an unapplied commit ahead of base_commit (NOT clean!)
    (wt_hermes / "README.md").write_text("# Committed in worktree\n", encoding="utf-8")
    _git(wt_hermes, "add", "README.md")
    _git(wt_hermes, "commit", "-m", "unapplied commit")

    # Also drop a non-Concile user directory inside the room worktrees folder
    unmanaged_dir = data_dir / "worktrees" / "room_prune" / "user_manual_dir"
    unmanaged_dir.mkdir(parents=True)
    (unmanaged_dir / "keep.txt").write_text("do not delete", encoding="utf-8")

    summary = mgr.prune_worktrees("room_prune", force_clean_only=True)
    pruned_seats = [p["seat_handle"] for p in summary["pruned"]]
    skipped_seats = [s["seat_handle"] for s in summary["skipped_dirty"]]

    assert pruned_seats == ["codex"]
    assert sorted(skipped_seats) == ["claude", "hermes"]
    assert str(unmanaged_dir) in summary["ignored_unmanaged"]

    # Verify disk state: clean pruned, dirty + unapplied commit + unmanaged preserved!
    assert not wt_codex.exists()
    assert wt_claude.exists()
    assert "dirty-claude" in (wt_claude / "app.py").read_text(encoding="utf-8")
    assert wt_hermes.exists()
    assert (unmanaged_dir / "keep.txt").read_text(encoding="utf-8") == "do not delete"


def test_non_git_fallback_single_writer_and_read_only_proposals(tmp_path):
    plain_dir = tmp_path / "non_git_project"
    plain_dir.mkdir()
    (plain_dir / "notes.txt").write_text("hello", encoding="utf-8")

    mgr = WorktreeManager(tmp_path / "data")
    plan = mgr.plan_writer_isolation(plain_dir, ["codex", "claude", "hermes"], room_id="room_plain")

    assert plan["mode"] == "non_git_single_writer"
    assert plan["is_git"] is False
    assert plan["provisioned"] is False
    assert plan["primary_writer"] == "codex"
    assert plan["writer_seats"] == ["codex"]
    assert plan["read_only_proposal_seats"] == ["claude", "hermes"]
    assert plan["assignments"]["codex"]["role"] == "primary_writer"
    assert plan["assignments"]["codex"]["can_write"] is True
    assert plan["assignments"]["claude"]["role"] == "read_only_proposal"
    assert plan["assignments"]["claude"]["can_write"] is False
    assert plan["assignments"]["hermes"]["role"] == "read_only_proposal"
    assert plan["assignments"]["hermes"]["can_write"] is False

    # Explicit primary_writer override still allows AT MOST 1 writer
    plan2 = mgr.plan_writer_isolation(
        plain_dir,
        ["codex", "claude", "hermes"],
        primary_writer="claude",
    )
    assert plan2["primary_writer"] == "claude"
    assert plan2["writer_seats"] == ["claude"]
    assert plan2["read_only_proposal_seats"] == ["codex", "hermes"]


def test_security_rejects_path_traversal_and_symlinks(tmp_path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    data_dir = tmp_path / "data"
    mgr = WorktreeManager(data_dir)

    with pytest.raises(WorktreeSecurityError):
        mgr.provision_worktree("../escape", "codex", repo)

    with pytest.raises(WorktreeSecurityError):
        mgr.provision_worktree("room_ok", "../codex", repo)

    # Symlink inside worktrees directory must be rejected
    outside = tmp_path / "outside_target"
    outside.mkdir()
    room_dir = data_dir / "worktrees" / "room_sym"
    room_dir.mkdir(parents=True)
    (room_dir / "codex").symlink_to(outside)

    with pytest.raises(WorktreeSecurityError):
        mgr.provision_worktree("room_sym", "codex", repo)


def test_rollback_disables_new_worktrees_and_apply_while_preserving_files(tmp_path):
    repo = tmp_path / "repo"
    base_commit = _init_repo(repo)
    mgr = WorktreeManager(tmp_path / "data")

    wt = mgr.provision_worktree("room_rb", "codex", repo)
    wt_path = Path(wt["worktree_path"])
    (wt_path / "app.py").write_text("def greet():\n    return 'kept-on-rollback'\n", encoding="utf-8")
    preview = mgr.preview_patch("room_rb", "codex")

    # Rollback: disable manager
    state = mgr.set_enabled(False)
    assert state["enabled"] is False
    assert mgr.is_enabled() is False

    # Creating new worktrees and applying patches MUST be blocked
    with pytest.raises(WorktreeDisabledError):
        mgr.provision_worktree("room_rb", "claude", repo)

    with pytest.raises(WorktreeDisabledError):
        mgr.apply_patch(
            "room_rb",
            "codex",
            expected_base_commit=base_commit,
            expected_patch_sha256=preview["patch_sha256"],
        )

    # Existing worktree contents and canonical user files stay 100% intact & inspectable
    assert "kept-on-rollback" in (wt_path / "app.py").read_text(encoding="utf-8")
    assert "hello" in (repo / "app.py").read_text(encoding="utf-8")
    insp = mgr.inspect_worktree("room_rb", "codex")
    assert insp["changed_files"] == ["app.py"]


def test_prune_preserves_ignored_files_and_rejects_staged_symlinks(tmp_path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / ".gitignore").write_text("ignored/\n")
    _git(repo, "add", ".gitignore")
    _git(repo, "commit", "-m", "ignore directory")
    mgr = WorktreeManager(tmp_path / "data")
    info = mgr.provision_worktree("room_ignored", "a", repo)
    wt = Path(info["worktree_path"])
    (wt / "ignored").mkdir()
    (wt / "ignored/note").write_text("user data")
    assert not mgr.inspect_worktree("room_ignored", "a")["clean"]
    assert not mgr.prune_worktrees("room_ignored")["pruned"]
    assert (wt / "ignored/note").read_text() == "user data"
    (wt / "link").symlink_to(tmp_path / "other")
    _git(wt, "add", "link")
    preview = mgr.preview_patch("room_ignored", "a")
    assert not preview["can_apply"]
    with pytest.raises(WorktreeDriftError):
        mgr.apply_patch("room_ignored", "a", expected_base_commit=info["base_commit"],
                        expected_patch_sha256=preview["patch_sha256"])
    assert not (repo / "link").is_symlink()


def test_ignored_paths_make_workspace_evidence_incomplete(tmp_path):
    from concile.workspace_evidence import capture_workspace_anchor, compare_anchors

    git = tmp_path / "git"
    _init_repo(git)
    (git / ".gitignore").write_text("cache/\n")
    (git / "cache").mkdir()
    (git / "cache/private").write_text("private")
    plain = tmp_path / "plain"
    (plain / "build").mkdir(parents=True)
    (plain / "build/generated").write_text("generated")
    for ws in (git, plain):
        anchor = capture_workspace_anchor(str(ws))
        assert compare_anchors(anchor, anchor)["coverage_incomplete"] is True
