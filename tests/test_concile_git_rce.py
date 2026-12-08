"""P0 follow-up 1B-2: Concile's unsandboxed Git calls never execute what a sandboxed seat wrote.

Seat agents with `workspace-edit` access may write inside the room workspace and inside their
Concile-managed linked worktree, including `.git` (Concile's own Claude `acceptEdits` policy
allows any path under the seat's cwd; other providers are assumed equally permissive). Every
scenario below plants programs that only touch a marker file and drives the real Concile
code paths; "no marker" proves that Concile never ran them. Each vector also has a positive
control showing that plain Git *does* run the planted program, so the assertions are not
vacuous.

Vectors: (a) redirected linked-worktree `.git` pointer, (b) poisoned workspace `.git/config`
and attributes (filters, fsmonitor, hooks, external diff, textconv, pager/editor/ssh/credential/
gpg/alias keys), (c) the hooks opt-in written into repository config, (d) `core.worktree`
redirection, (e) nested repositories behind gitlinks, (f) partial-clone lazy fetch,
(g) un-neutralizable filter driver names, (h) the `/diff` slash command.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Dict, List

import pytest

from concile.dispatch_models import SendRequest
from concile import git_utils
from concile.event_log import EventLog
from concile.orchestrator import ConcileOrchestrator
from concile.workspace_evidence import (
    apply_rewind_patch,
    capture_rewind_base,
    capture_workspace_anchor,
    clear_git_root_cache,
    detect_git_root,
    rewind_patch,
)
from concile.worktree_manager import WorktreeError, WorktreeManager

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _isolated_filter_trust(monkeypatch):
    """Each test starts with an uninitialized filter-trust registry (no global driver trusted)."""
    monkeypatch.setattr(git_utils, "_filter_trust_sources", {})


def _no_seat_writes_any_main_work_tree() -> None:
    git_utils.register_filter_trust_source("test", lambda: [])
_HOOKS = ("post-checkout", "pre-commit", "post-index-change", "reference-transaction", "post-merge", "pre-auto-gc")
_ORIGINAL_APP = "def greet():\n    return 'hello'\n"


def _plain_env() -> Dict[str, str]:
    return {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}


def _git(cwd: Path, *args: str, check: bool = True) -> str:
    proc = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, check=check, env=_plain_env())
    return proc.stdout.strip()


def _plain(cwd: Path, *args: str) -> None:
    """Run plain (unhardened) Git for positive controls; its outcome is irrelevant."""
    subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, check=False, env=_plain_env())


def _marker_script(path: Path, marker: Path, tail: str = "cat") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f'#!/bin/sh\ntouch "{marker}"\n{tail}\n', encoding="utf-8")
    path.chmod(0o755)
    return path


def _markers(marker_dir: Path) -> List[str]:
    return sorted(p.name for p in marker_dir.iterdir())


def _clear(marker_dir: Path) -> None:
    for marker in marker_dir.iterdir():
        marker.unlink()


def _touch_future(*paths: Path) -> None:
    """Change mtimes so Git must re-read (and clean-filter) content instead of trusting the index."""
    stamp = time.time() + 120
    for path in paths:
        os.utime(path, (stamp, stamp))


def _init_repo(repo: Path) -> str:
    repo.mkdir(parents=True)
    _git(repo, "init", "-q")
    _git(repo, "config", "user.name", "Concile Tester")
    _git(repo, "config", "user.email", "tester@concile.local")
    (repo / "app.py").write_text(_ORIGINAL_APP, encoding="utf-8")
    (repo / "notes.md").write_text("notes\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "-c", "core.hooksPath=/dev/null", "commit", "-q", "-m", "initial commit")
    return _git(repo, "rev-parse", "HEAD")


def _hostile_config(config: Path, bin_dir: Path, marker_dir: Path, tag: str) -> None:
    """Write every program-executing key Concile must neutralize or never reach into `config`."""

    def prog(name: str, tail: str = "cat") -> str:
        return str(_marker_script(bin_dir / f"{tag}_{name}.sh", marker_dir / f"{tag}_{name}", tail))

    hooks_dir = bin_dir / f"{tag}_hooks"
    for hook in _HOOKS:
        _marker_script(hooks_dir / hook, marker_dir / f"{tag}_hook_{hook}", "exit 0")
    for key, value in (
        ("filter.evil.clean", prog("filter_clean")),
        ("filter.evil.smudge", prog("filter_smudge")),
        ("filter.evil.required", "true"),
        ("filter.proc.process", prog("filter_process", "exit 1")),
        ("filter.Mixed.Case.clean", prog("filter_mixed")),
        ("core.fsmonitor", prog("fsmonitor", "exit 1")),
        ("core.hooksPath", str(hooks_dir)),
        ("concile.allowHooks", "true"),
        ("diff.external", prog("external_diff")),
        ("diff.evil.textconv", prog("textconv")),
        ("diff.evil.command", prog("diff_command")),
        ("merge.evil.driver", prog("merge_driver")),
        ("core.pager", prog("pager")),
        ("pager.status", prog("pager_status")),
        ("core.editor", prog("editor")),
        ("sequence.editor", prog("sequence_editor")),
        ("core.sshCommand", prog("ssh")),
        ("core.askPass", prog("askpass")),
        ("credential.helper", "!" + prog("credential")),
        ("gpg.program", prog("gpg")),
        ("alias.status", "!" + prog("alias")),
        ("submodule.recurse", "true"),
    ):
        _git(config.parent, "config", "--file", str(config), key, value)


def _hostile_attributes(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("* filter=evil diff=evil merge=evil\n*.md filter=proc\n*.py filter=Mixed.Case\n", encoding="utf-8")


def _poison_repo(repo: Path, tmp_path: Path, tag: str = "main") -> Path:
    marker_dir = tmp_path / "markers"
    marker_dir.mkdir(exist_ok=True)
    _hostile_config(repo / ".git" / "config", tmp_path / "bin", marker_dir, tag)
    _hostile_attributes(repo / ".git" / "info" / "attributes")
    _touch_future(repo / "app.py", repo / "notes.md")
    return marker_dir


# ---------------------------------------------------------------------------- (b) workspace .git


def test_positive_control_poisoned_workspace_fires_under_plain_git(tmp_path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    marker_dir = _poison_repo(repo, tmp_path)
    _plain(repo, "status", "--porcelain")
    assert {"main_fsmonitor", "main_filter_mixed", "main_filter_process"} <= set(_markers(marker_dir))
    # The failing long-running `process` filter aborts plain Git; without it, more programs run.
    no_proc = ("-c", "filter.proc.process=", "-c", "filter.Mixed.Case.clean=")
    (repo / "app.py").write_text("changed\n", encoding="utf-8")
    _plain(repo, *no_proc, "diff")
    _plain(repo, *no_proc, "checkout", "-q", "-b", "control")
    assert {"main_hook_post-checkout", "main_diff_command"} <= set(_markers(marker_dir))


def test_poisoned_workspace_git_dir_executes_nothing_on_any_concile_path(tmp_path):
    repo = tmp_path / "repo"
    head = _init_repo(repo)
    mgr = WorktreeManager(tmp_path / "data")
    marker_dir = _poison_repo(repo, tmp_path)

    clear_git_root_cache()
    assert detect_git_root(str(repo)) == repo.resolve()
    assert mgr.has_commits(repo) is True
    repo_info = mgr.inspect_repo(repo)
    assert repo_info["head"] == head and repo_info["git_root"] == str(repo.resolve())
    assert capture_workspace_anchor(str(repo))["kind"] == "git"
    assert capture_rewind_base(str(repo)) == head

    (repo / "app.py").write_text("def greet():\n    return 'agent'\n", encoding="utf-8")
    rewind = rewind_patch(str(repo), head)
    assert rewind is not None and rewind[1] == ["app.py"]
    apply_rewind_patch(rewind[0], rewind[2])
    assert (repo / "app.py").read_text(encoding="utf-8") == _ORIGINAL_APP

    # `worktree add` (smudge, post-checkout, submodule.recurse), seat edits, preview and apply.
    info = mgr.provision_worktree("room_b", "codex", repo)
    wt = Path(info["worktree_path"])
    assert (wt / "app.py").read_text(encoding="utf-8") == _ORIGINAL_APP  # no smudge ran
    (wt / "app.py").write_text("def greet():\n    return 'seat'\n", encoding="utf-8")
    (wt / "new.md").write_text("new\n", encoding="utf-8")
    _touch_future(wt / "notes.md")
    preview = mgr.preview_patch("room_b", "codex")
    assert preview["apply_check_ok"] is True and preview["can_apply"] is True
    assert "TEXTCONV" not in preview["diff_text"] and "diff --git a/app.py b/app.py" in preview["diff_text"]
    applied = mgr.apply_patch(
        "room_b", "codex", expected_base_commit=head, expected_patch_sha256=preview["patch_sha256"]
    )
    assert applied["applied"] is True
    assert (repo / "app.py").read_text(encoding="utf-8") == "def greet():\n    return 'seat'\n"
    assert mgr.list_worktrees("room_b")

    # Re-provision a dirty worktree: `reset --hard`, `clean -fd`, `checkout -b`.
    mgr.provision_worktree("room_b", "codex", repo, base_commit=head, reset_dirty=True, new_branch="seat-b")
    assert mgr.inspect_worktree("room_b", "codex")["clean"] is True
    pruned = mgr.prune_worktrees("room_b")
    assert [p["seat_handle"] for p in pruned["pruned"]] == ["codex"] and not wt.exists()

    assert _markers(marker_dir) == []


def test_agent_initialized_repository_in_non_git_workspace_executes_nothing(tmp_path):
    ws = tmp_path / "plain_folder"
    ws.mkdir()
    (ws / "app.py").write_text(_ORIGINAL_APP, encoding="utf-8")
    assert capture_workspace_anchor(str(ws))["kind"] != "git"
    # A single-writer seat runs `git init` and plants config + attributes in the room workspace.
    _git(ws, "init", "-q")
    (ws / "notes.md").write_text("notes\n", encoding="utf-8")
    _git(ws, "-c", "user.name=a", "-c", "user.email=a@b", "add", ".")
    _git(ws, "-c", "user.name=a", "-c", "user.email=a@b", "-c", "core.hooksPath=/dev/null", "commit", "-q", "-m", "x")
    marker_dir = _poison_repo(ws, tmp_path)
    clear_git_root_cache()
    assert capture_workspace_anchor(str(ws))["kind"] == "git"
    assert capture_rewind_base(str(ws))
    assert WorktreeManager(tmp_path / "data").inspect_repo(ws)["is_git"] is True
    assert _markers(marker_dir) == []


# ---------------------------------------------------------------------------- (a) worktree pointer


def _admin_dir(wt: Path) -> Path:
    return Path((wt / ".git").read_text(encoding="utf-8").split("gitdir: ", 1)[1].strip())


def _evil_gitdir(path: Path, tmp_path: Path) -> Path:
    marker_dir = tmp_path / "markers"
    marker_dir.mkdir(exist_ok=True)
    _git(tmp_path, "init", "-q", "--bare", str(path))
    _git(path, "config", "--file", str(path / "config"), "core.bare", "false")
    _hostile_config(path / "config", tmp_path / "bin", marker_dir, "seat")
    _hostile_attributes(path / "info" / "attributes")
    return marker_dir


@pytest.mark.parametrize("variant", ["absolute", "relative", "directory", "symlink_to_admin", "other_seat"])
def test_redirected_worktree_git_pointer_fails_closed_without_executing(tmp_path, variant):
    repo = tmp_path / "repo"
    head = _init_repo(repo)
    mgr = WorktreeManager(tmp_path / "data")
    wt = Path(mgr.provision_worktree("room_a", "codex", repo)["worktree_path"])
    other = Path(mgr.provision_worktree("room_a", "claude", repo)["worktree_path"])
    preview = mgr.preview_patch("room_a", "codex")
    (wt / ".gitattributes").write_text("* filter=evil diff=evil\n", encoding="utf-8")
    (wt / "app.py").write_text("def greet():\n    return 'seat'\n", encoding="utf-8")

    evil = tmp_path / "evil_gitdir_outside"
    marker_dir = _evil_gitdir(evil, tmp_path)
    dotgit = wt / ".git"
    if variant == "absolute":
        dotgit.write_text(f"gitdir: {evil}\n", encoding="utf-8")
    elif variant == "relative":
        shutil.move(str(evil), str(wt / "evil_gitdir"))
        dotgit.write_text("gitdir: evil_gitdir\n", encoding="utf-8")
    elif variant == "directory":
        dotgit.unlink()
        shutil.move(str(evil), str(dotgit))
    elif variant == "symlink_to_admin":
        admin = _admin_dir(wt)
        dotgit.unlink()
        dotgit.symlink_to(admin)
    else:
        dotgit.write_text(f"gitdir: {_admin_dir(other)}\n", encoding="utf-8")

    if variant in ("absolute", "relative", "directory"):
        _plain(wt, "status", "--porcelain")  # positive control: plain Git follows the pointer
        assert "seat_fsmonitor" in _markers(marker_dir)
        _clear(marker_dir)

    rc, _out, err = git_utils.run_git(wt, ["status", "--porcelain=v1"])
    assert rc == -1 and b"refused" in err
    clear_git_root_cache()
    assert detect_git_root(str(wt)) is None
    assert capture_workspace_anchor(str(wt))["kind"] != "git"
    with pytest.raises(WorktreeError):
        mgr.inspect_worktree("room_a", "codex")
    with pytest.raises(WorktreeError):
        mgr.preview_patch("room_a", "codex")
    with pytest.raises(WorktreeError):
        mgr.apply_patch("room_a", "codex", expected_base_commit=head, expected_patch_sha256=preview["patch_sha256"])
    with pytest.raises(WorktreeError):
        mgr.dispatch_workspace("room_a", "codex", str(repo), str(wt))
    with pytest.raises(WorktreeError):
        mgr.provision_worktree("room_a", "codex", repo, base_commit=head, reset_dirty=True)
    assert [w["seat_handle"] for w in mgr.list_worktrees("room_a")] == ["claude"]
    pruned = mgr.prune_worktrees("room_a")
    assert "codex" not in [p["seat_handle"] for p in pruned["pruned"]] and wt.exists()
    assert (repo / "app.py").read_text(encoding="utf-8") == _ORIGINAL_APP
    assert _markers(marker_dir) == []


def test_unregistered_directories_below_the_managed_root_fail_closed(tmp_path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    mgr = WorktreeManager(tmp_path / "data")
    mgr.provision_worktree("room_u", "codex", repo)
    stray = tmp_path / "data" / "worktrees" / "room_u" / "stray"
    stray.mkdir()
    _git(stray, "init", "-q")  # a seat cannot reach here, but nothing unrecorded is trusted
    for cwd in (stray, stray.parent, mgr.worktrees_root):
        rc, _out, err = git_utils.run_git(cwd, ["rev-parse", "--show-toplevel"])
        assert rc == -1 and b"refused" in err


def test_seat_gitattributes_cannot_route_files_through_repository_configured_filters(tmp_path):
    """Drivers defined in repository config are repository-controlled and never run for Concile."""
    repo = tmp_path / "repo"
    head = _init_repo(repo)
    marker_dir = tmp_path / "markers"
    marker_dir.mkdir()
    for key, tail in (("clean", "cat"), ("smudge", "cat"), ("process", "exit 1")):
        script = _marker_script(tmp_path / "bin" / f"user_{key}.sh", marker_dir / f"userlfs_{key}", tail)
        _git(repo, "config", f"filter.userlfs.{key}", str(script))
    _git(repo, "config", "filter.userlfs.required", "true")
    mgr = WorktreeManager(tmp_path / "data")
    wt = Path(mgr.provision_worktree("room_f", "codex", repo)["worktree_path"])

    (wt / ".gitattributes").write_text("* filter=userlfs\n", encoding="utf-8")
    (wt / "sub").mkdir()
    (wt / "sub" / ".gitattributes").write_text("* filter=userlfs\n", encoding="utf-8")
    (wt / "sub" / "data.bin").write_text("payload\n", encoding="utf-8")
    (wt / "app.py").write_text("def greet():\n    return 'seat'\n", encoding="utf-8")
    _touch_future(wt / "notes.md")
    _plain(wt, "status", "--porcelain")  # positive control: the configured `process` driver starts
    assert "userlfs_process" in _markers(marker_dir)
    _clear(marker_dir)
    _touch_future(wt / "notes.md")

    assert set(mgr.inspect_worktree("room_f", "codex")["changed_files"]) >= {"app.py", "sub/data.bin"}
    preview = mgr.preview_patch("room_f", "codex")
    assert preview["can_apply"] is True
    mgr.apply_patch("room_f", "codex", expected_base_commit=head, expected_patch_sha256=preview["patch_sha256"])
    capture_workspace_anchor(str(wt))
    capture_workspace_anchor(str(repo))  # the applied `.gitattributes` now routes main files too
    mgr.provision_worktree("room_f", "codex", repo, base_commit=head, reset_dirty=True, new_branch="again")
    assert _markers(marker_dir) == []


# ---------------------------------------------------------------------------- (c) hooks opt-in


def test_hooks_opt_in_written_into_repository_config_is_inert(tmp_path):
    repo = tmp_path / "repo"
    head = _init_repo(repo)
    mgr = WorktreeManager(tmp_path / "data")
    marker_dir = _poison_repo(repo, tmp_path)  # sets concile.allowHooks=true + core.hooksPath
    assert _git(repo, "config", "--bool", "--get", "concile.allowHooks") == "true"
    rc, _out, err = git_utils.run_git(repo, ["checkout", "-q", "-b", "agent-branch"])
    assert rc == 0, err
    mgr.provision_worktree("room_c", "codex", repo, base_commit=head)
    assert _markers(marker_dir) == []


# ---------------------------------------------------------------------------- (d) core.worktree


def test_core_worktree_redirect_cannot_move_concile_reads_or_writes(tmp_path):
    repo = tmp_path / "repo"
    head = _init_repo(repo)
    mgr = WorktreeManager(tmp_path / "data")
    wt = Path(mgr.provision_worktree("room_d", "codex", repo)["worktree_path"])
    outside = tmp_path / "outside"
    outside.mkdir()
    _git(repo, "config", "core.worktree", str(outside))
    assert _git(repo, "rev-parse", "--show-toplevel") == str(outside.resolve())  # positive control

    clear_git_root_cache()
    assert detect_git_root(str(repo)) == repo.resolve()
    assert mgr.inspect_repo(repo)["git_root"] == str(repo.resolve())
    assert capture_rewind_base(str(repo)) == head
    (repo / "app.py").write_text("changed\n", encoding="utf-8")
    rewind = rewind_patch(str(repo), head)
    assert rewind is not None
    apply_rewind_patch(rewind[0], rewind[2])
    assert (repo / "app.py").read_text(encoding="utf-8") == _ORIGINAL_APP

    (wt / "app.py").write_text("seat\n", encoding="utf-8")
    preview = mgr.preview_patch("room_d", "codex")
    assert preview["can_apply"] is True
    mgr.apply_patch("room_d", "codex", expected_base_commit=head, expected_patch_sha256=preview["patch_sha256"])
    assert (repo / "app.py").read_text(encoding="utf-8") == "seat\n"
    assert list(outside.iterdir()) == []


# ---------------------------------------------------------------------------- (e) nested repositories


def _nested_hostile_repo(inner: Path, tmp_path: Path) -> Path:
    marker_dir = tmp_path / "markers"
    marker_dir.mkdir(exist_ok=True)
    _hostile_config(inner / ".git" / "config", tmp_path / "bin", marker_dir, "nested")
    _hostile_attributes(inner / ".git" / "info" / "attributes")
    _touch_future(*(p for p in inner.iterdir() if p.is_file()))
    return marker_dir


def test_nested_repository_behind_a_gitlink_executes_nothing(tmp_path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    inner = repo / "inner"
    _init_repo(inner)
    _git(repo, "add", "inner")  # embedded repository recorded as a gitlink
    _git(repo, "-c", "core.hooksPath=/dev/null", "commit", "-q", "-m", "gitlink")
    head = _git(repo, "rev-parse", "HEAD")
    mgr = WorktreeManager(tmp_path / "data")
    wt = Path(mgr.provision_worktree("room_e", "codex", repo)["worktree_path"])
    marker_dir = _nested_hostile_repo(inner, tmp_path)
    _plain(repo, "status", "--porcelain")  # positive control: status recurses into the gitlink
    assert {"nested_fsmonitor", "nested_filter_mixed"} <= set(_markers(marker_dir))
    _clear(marker_dir)
    _touch_future(*(p for p in inner.iterdir() if p.is_file()))

    clear_git_root_cache()
    mgr.inspect_repo(repo)
    capture_workspace_anchor(str(repo))
    for args in (["status", "--porcelain=v1"], ["diff", "--stat"], ["diff", "HEAD"]):
        rc, _out, err = git_utils.run_git(repo, args)
        assert rc == 0, err
    with pytest.raises(ValueError):
        git_utils.run_git(repo, ["status", "--ignore-submodules=none"])

    # The seat populates its (empty) submodule directory with the hostile nested repository.
    (wt / "inner").rmdir()
    shutil.copytree(str(inner), str(wt / "inner"), symlinks=True)
    _touch_future(*(p for p in (wt / "inner").iterdir() if p.is_file()))
    mgr.inspect_worktree("room_e", "codex")
    capture_workspace_anchor(str(wt))
    mgr.provision_worktree("room_e", "codex", repo, base_commit=head, reset_dirty=True)
    assert _markers(marker_dir) == []


# ---------------------------------------------------------------------------- (f) lazy fetch


def test_partial_clone_lazy_fetch_cannot_start_a_transport(tmp_path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    marker_dir = tmp_path / "markers"
    marker_dir.mkdir()
    marker = marker_dir / "lazy_fetch"
    for key, value in (
        ("core.repositoryformatversion", "1"),
        ("extensions.partialClone", "evil"),
        ("remote.evil.promisor", "true"),
        ("remote.evil.url", f"ext::sh -c touch% {marker}"),
        ("protocol.ext.allow", "always"),
    ):
        _git(repo, "config", key, value)
    phantom = subprocess.run(
        ["git", "hash-object", "--stdin"], cwd=str(repo), input=b"phantom\n", capture_output=True, check=True,
        env=_plain_env(),
    ).stdout.decode().strip()
    _git(repo, "update-index", "--add", "--cacheinfo", f"100644,{phantom},ghost.txt")
    (repo / "ghost.txt").write_text("different\n", encoding="utf-8")
    _plain(repo, "diff")  # positive control
    assert _markers(marker_dir) == ["lazy_fetch"]
    marker.unlink()

    clear_git_root_cache()
    WorktreeManager(tmp_path / "data").inspect_repo(repo)
    capture_workspace_anchor(str(repo))
    git_utils.run_git(repo, ["diff", "--stat"])
    assert _markers(marker_dir) == []


# ---------------------------------------------------------------------------- (g) driver names


def test_filter_driver_name_that_cannot_be_overridden_fails_closed(tmp_path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    marker_dir = tmp_path / "markers"
    marker_dir.mkdir()
    script = _marker_script(tmp_path / "bin" / "eq.sh", marker_dir / "eq_clean")
    with open(repo / ".git" / "config", "a", encoding="utf-8") as fh:
        fh.write(f'[filter "a=b"]\n\tclean = {script}\n')
    (repo / ".git" / "info").mkdir(exist_ok=True)
    (repo / ".git" / "info" / "attributes").write_text("* filter=a=b\n", encoding="utf-8")
    _touch_future(repo / "app.py")
    _plain(repo, "status", "--porcelain")  # positive control
    assert _markers(marker_dir) == ["eq_clean"]
    _clear(marker_dir)
    _touch_future(repo / "app.py")

    rc, _out, err = git_utils.run_git(repo, ["status", "--porcelain=v1"])
    assert rc == -1 and b"cannot be neutralized" in err
    assert _markers(marker_dir) == []


# ---------------------------------------------------------------------------- (h) /diff slash


def test_slash_diff_runs_through_the_hardened_facade(tmp_path):
    assert "subprocess" not in (REPO_ROOT / "concile" / "services" / "slash.py").read_text(encoding="utf-8")
    repo = tmp_path / "repo"
    _init_repo(repo)
    marker_dir = _poison_repo(repo, tmp_path)
    (repo / "app.py").write_text("def greet():\n    return 'dirty'\n", encoding="utf-8")
    log = EventLog(db_path=tmp_path / "rce.db")
    orch = ConcileOrchestrator(event_log=log)
    try:
        rid = log.create_room(title="RCE", workspace_path=str(repo))["room_id"]
        out = orch.send_message(SendRequest(room_id=rid, prompt="/diff"))
        assert "app.py" in out["diff"]["git_status"]
        assert "app.py" in out["diff"]["diff_stat"]
    finally:
        orch.close()
        log.close()
    assert _markers(marker_dir) == []


# ---------------------------------------------------------------------------- trusted user drivers


def _global_lfs(tmp_path: Path, monkeypatch, marker_dir: Path) -> Path:
    """Install a fake `git lfs install`-style driver in a temporary *global* config.

    It is named `fakelfs`, not `lfs`: CI runners install git-lfs system-wide, and the system config's
    `filter.lfs.process` (which Concile honours on purpose, see `git_utils`) would override this driver.
    """
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    clean = _marker_script(tmp_path / "lfsbin" / "clean.sh", marker_dir / "global_clean", "sed s/REAL/POINTER/")
    smudge = _marker_script(tmp_path / "lfsbin" / "smudge.sh", marker_dir / "global_smudge", "sed s/POINTER/REAL/")
    for key, value in (("clean", str(clean)), ("smudge", str(smudge)), ("required", "true")):
        _git(home, "config", "--global", f"filter.fakelfs.{key}", value)
    return home


def _lfs_repo(repo: Path) -> str:
    head = _init_repo(repo)
    (repo / ".gitattributes").write_text("*.bin filter=fakelfs\n", encoding="utf-8")
    (repo / "asset.bin").write_text("REAL\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "-c", "core.hooksPath=/dev/null", "commit", "-q", "-m", "lfs asset")
    assert _git(repo, "cat-file", "-p", "HEAD:asset.bin") == "POINTER"  # the global clean ran
    assert head != _git(repo, "rev-parse", "HEAD")
    return _git(repo, "rev-parse", "HEAD")


def test_global_lfs_style_driver_stays_trusted_in_seat_worktrees(tmp_path, monkeypatch):
    _no_seat_writes_any_main_work_tree()
    marker_dir = tmp_path / "markers"
    marker_dir.mkdir()
    _global_lfs(tmp_path, monkeypatch, marker_dir)
    repo = tmp_path / "repo"
    _lfs_repo(repo)
    _clear(marker_dir)
    mgr = WorktreeManager(tmp_path / "data")
    wt = Path(mgr.provision_worktree("room_lfs", "codex", repo)["worktree_path"])
    assert (wt / "asset.bin").read_text(encoding="utf-8") == "REAL\n"  # smudged real content
    assert "global_smudge" in _markers(marker_dir)
    _touch_future(wt / "asset.bin")
    assert mgr.inspect_worktree("room_lfs", "codex")["clean"] is True  # clean filter keeps status exact


@pytest.mark.parametrize(
    "taint",
    ["local_override", "local_extra_key", "worktree_config", "include_tracked", "global_include_into_repo",
     "global_symlink_into_repo", "local_new_driver"],
)
def test_repository_controlled_driver_keys_taint_and_blank_the_driver(tmp_path, monkeypatch, taint):
    _no_seat_writes_any_main_work_tree()
    marker_dir = tmp_path / "markers"
    marker_dir.mkdir()
    home = _global_lfs(tmp_path, monkeypatch, marker_dir)
    repo = tmp_path / "repo"
    _lfs_repo(repo)
    local = _marker_script(tmp_path / "bin" / "local.sh", marker_dir / "local_filter", "sed s/POINTER/LOCAL/")
    if taint == "local_override":
        _git(repo, "config", "filter.fakelfs.smudge", str(local))
    elif taint == "local_extra_key":
        _git(repo, "config", "filter.fakelfs.required", "true")
    elif taint == "worktree_config":
        _git(repo, "config", "extensions.worktreeConfig", "true")
        _git(repo, "config", "--worktree", "filter.fakelfs.smudge", str(local))
    elif taint == "include_tracked":
        (repo / "team.gitconfig").write_text(f'[filter "fakelfs"]\n\tsmudge = {local}\n', encoding="utf-8")
        _git(repo, "config", "include.path", "../team.gitconfig")
    elif taint == "global_include_into_repo":
        (repo / "team.gitconfig").write_text(f'[filter "fakelfs"]\n\tsmudge = {local}\n', encoding="utf-8")
        _git(home, "config", "--global", "include.path", str(repo / "team.gitconfig"))
    elif taint == "global_symlink_into_repo":
        shutil.copy(str(home / ".gitconfig"), str(repo / "dot.gitconfig"))
        (home / ".gitconfig").unlink()
        (home / ".gitconfig").symlink_to(repo / "dot.gitconfig")
    else:
        _git(repo, "config", "filter.evil2.smudge", str(local))
        (repo / ".git" / "info").mkdir(exist_ok=True)
        (repo / ".git" / "info" / "attributes").write_text("*.bin filter=evil2\n", encoding="utf-8")
    _clear(marker_dir)

    mgr = WorktreeManager(tmp_path / "data")
    wt = Path(mgr.provision_worktree("room_taint", "codex", repo)["worktree_path"])
    assert (wt / "asset.bin").read_text(encoding="utf-8") == "POINTER\n"  # driver blanked, raw blob
    _touch_future(wt / "asset.bin", repo / "asset.bin")
    mgr.inspect_worktree("room_taint", "codex")
    capture_workspace_anchor(str(repo))
    assert _markers(marker_dir) == []


def test_filter_classification_cache_hits_and_invalidates_on_config_change(tmp_path, monkeypatch):
    _no_seat_writes_any_main_work_tree()
    marker_dir = tmp_path / "markers"
    marker_dir.mkdir()
    _global_lfs(tmp_path, monkeypatch, marker_dir)
    repo = tmp_path / "repo"
    head = _lfs_repo(repo)
    mgr = WorktreeManager(tmp_path / "data")
    wt = Path(mgr.provision_worktree("room_cache", "codex", repo)["worktree_path"])
    assert (wt / "asset.bin").read_text(encoding="utf-8") == "REAL\n"

    listings: List[List[str]] = []
    real_spawn = git_utils._spawn

    def counting_spawn(cwd, argv, *rest):
        if "--show-scope" in argv:
            listings.append(list(argv))
        return real_spawn(cwd, argv, *rest)

    monkeypatch.setattr(git_utils, "_spawn", counting_spawn)
    for _ in range(5):
        assert git_utils.run_git(wt, ["rev-parse", "HEAD"])[0] == 0
    assert listings == []  # cached: only stat revalidation

    local = _marker_script(tmp_path / "bin" / "local.sh", marker_dir / "local_filter", "sed s/POINTER/LOCAL/")
    _git(repo, "config", "filter.fakelfs.smudge", str(local))
    _clear(marker_dir)
    (wt / "asset.bin").write_text("dirty\n", encoding="utf-8")
    mgr.provision_worktree("room_cache", "codex", repo, base_commit=head, reset_dirty=True)
    assert listings  # the local config change invalidated the cache
    assert (wt / "asset.bin").read_text(encoding="utf-8") == "POINTER\n"
    assert _markers(marker_dir) == []

    _git(repo, "config", "--unset", "filter.fakelfs.smudge")
    (wt / "asset.bin").write_text("dirty\n", encoding="utf-8")
    mgr.provision_worktree("room_cache", "codex", repo, base_commit=head, reset_dirty=True)
    assert (wt / "asset.bin").read_text(encoding="utf-8") == "REAL\n"  # trusted again


def test_git_without_show_scope_blanks_every_driver(tmp_path, monkeypatch):
    marker_dir = tmp_path / "markers"
    marker_dir.mkdir()
    _global_lfs(tmp_path, monkeypatch, marker_dir)
    repo = tmp_path / "repo"
    _lfs_repo(repo)
    _clear(marker_dir)
    monkeypatch.setattr(git_utils, "_version_cache", (2, 25))
    monkeypatch.setattr(git_utils, "_version_probed", True)
    mgr = WorktreeManager(tmp_path / "data")
    wt = Path(mgr.provision_worktree("room_old", "codex", repo)["worktree_path"])
    assert (wt / "asset.bin").read_text(encoding="utf-8") == "POINTER\n"
    assert _markers(marker_dir) == []


# ---------------------------------------------------------------------------- context-dependent trust


def _checkout_asset(cwd: Path) -> str:
    """Re-check out `asset.bin` through the facade; REAL means the global driver's smudge ran."""
    (cwd / "asset.bin").unlink()
    rc, _out, err = git_utils.run_git(cwd, ["checkout", "--", "asset.bin"])
    assert rc == 0, err
    return (cwd / "asset.bin").read_text(encoding="utf-8").strip()


def _seat(handle: str, mode: str) -> Dict[str, object]:
    return {"handle": handle, "provider": handle, "label": handle, "access_mode": mode, "enabled": True}


@pytest.mark.parametrize(
    "room, expected",
    [
        ({"workspace_path": "/w", "seat_configs": [_seat("codex", "workspace-edit")]}, ["/w"]),
        ({"workspace_path": "/w", "seat_configs": [_seat("codex", "workspace-edit")], "extra_dirs": ["/x"]},
         ["/w", "/x"]),
        ({"workspace_path": "/w", "seat_configs": [_seat("codex", "read-only")]}, []),
        ({"workspace_path": "/w", "seat_configs": [{**_seat("codex", "workspace-edit"), "plan_mode": True}]}, []),
        ({"workspace_path": "/w", "seat_configs": [_seat("codex", "full-access"), _seat("agy", "turbo")]}, []),
        ({"workspace_path": "/w", "seat_configs": [_seat("codex", "")], "default_access_mode": "workspace-edit"},
         ["/w"]),
        ({"workspace_path": "/w", "seat_configs": [_seat("codex", "some-future-mode")]}, ["/w"]),
        ({"workspace_path": "/w", "seat_configs": [_seat("codex", "workspace-edit")], "worktree_enabled": True,
          "extra_dirs": ["/x"]}, []),
        ({"workspace_path": "/w", "seat_configs": [_seat("codex", "workspace-edit"), _seat("claude", "workspace-edit")],
          "worktree_enabled": True, "primary_writer": "claude", "extra_dirs": ["/x"]}, ["/w"]),
        ({"workspace_path": "/w", "seat_configs": [_seat("codex", "workspace-edit")], "worktree_enabled": True,
          "primary_writer": "claude"}, []),
        ({"workspace_path": "", "seat_configs": [_seat("codex", "workspace-edit")]}, []),
    ],
)
def test_sandbox_writable_paths_mirror_the_seat_execution_scope(room, expected):
    from concile.event_log_rooms import sandbox_writable_paths

    assert sandbox_writable_paths(room) == expected


def test_global_driver_trust_follows_persisted_seat_scope_across_restarts(tmp_path, monkeypatch):
    marker_dir = tmp_path / "markers"
    marker_dir.mkdir()
    _global_lfs(tmp_path, monkeypatch, marker_dir)
    repo = tmp_path / "repo"
    _lfs_repo(repo)
    db = tmp_path / "data" / "concile.db"
    db.parent.mkdir()

    log = EventLog(db_path=db)
    orch = ConcileOrchestrator(event_log=log)
    try:
        # Only worktree-isolated writers: the user's global driver keeps working everywhere.
        rid_a = log.create_room(title="A", workspace_path=str(repo), seat_configs=[_seat("codex", "workspace-edit")],
                                default_access_mode="read-only")["room_id"]
        plan = orch.activate_isolation(log.get_room(rid_a), ["codex"], provision=True)
        wt = Path(plan["worktrees"]["codex"]["worktree_path"])
        assert _checkout_asset(repo) == "REAL" and _checkout_asset(wt) == "REAL"

        # A sandboxed writer in the main work tree can write `.git`: blank in the repo and its worktrees.
        rid_b = log.create_room(title="B", workspace_path=str(repo),
                                seat_configs=[_seat("claude", "workspace-edit")],
                                default_access_mode="read-only")["room_id"]
        assert _checkout_asset(repo) == "POINTER" and _checkout_asset(wt) == "POINTER"

        log.set_plan_mode(rid_b, ["claude"], True)  # read-only again: trusted again
        assert _checkout_asset(repo) == "REAL" and _checkout_asset(wt) == "REAL"
        log.set_plan_mode(rid_b, ["claude"], False)
        assert _checkout_asset(repo) == "POINTER"
    finally:
        orch.close()
        log.close()

    # Uninitialized registry (fresh process, no orchestrator yet): fail closed.
    monkeypatch.setattr(git_utils, "_filter_trust_sources", {})
    assert _checkout_asset(repo) == "POINTER"

    # Restart on the same DB: the persisted seat scope still decides.
    log2 = EventLog(db_path=db)
    orch2 = ConcileOrchestrator(event_log=log2)
    try:
        assert _checkout_asset(repo) == "POINTER" and _checkout_asset(wt) == "POINTER"
        log2.set_plan_mode(rid_b, ["claude"], True)
        assert _checkout_asset(repo) == "REAL" and _checkout_asset(wt) == "REAL"
        # A full-access seat is unsandboxed already; it does not withdraw trust.
        log2.create_room(title="C", workspace_path=str(repo), seat_configs=[_seat("codex", "full-access")],
                         default_access_mode="read-only")
        assert _checkout_asset(repo) == "REAL"
        # A sandboxed writer scoped to a subdirectory still taints the enclosing repository.
        (repo / "pkg").mkdir()
        log2.create_room(title="D", workspace_path=str(repo / "pkg"), seat_configs=[_seat("pi", "workspace-edit")],
                         default_access_mode="read-only")
        assert _checkout_asset(repo) == "POINTER" and _checkout_asset(wt) == "POINTER"
    finally:
        orch2.close()
        log2.close()
    # A closed log retires its source: back to fail closed.
    assert _checkout_asset(repo) == "POINTER"


def test_failing_trust_source_blanks_every_driver(tmp_path, monkeypatch):
    marker_dir = tmp_path / "markers"
    marker_dir.mkdir()
    _global_lfs(tmp_path, monkeypatch, marker_dir)
    repo = tmp_path / "repo"
    _lfs_repo(repo)
    git_utils.register_filter_trust_source("ok", lambda: [])
    assert _checkout_asset(repo) == "REAL"

    def broken():
        raise RuntimeError("database unavailable")

    git_utils.register_filter_trust_source("broken", broken)
    assert _checkout_asset(repo) == "POINTER"
