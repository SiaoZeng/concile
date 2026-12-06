"""Git hardening (P0-5, P3, E-1): hostile repository config, hooks and environment cannot execute or redirect.

Every scenario uses a temporary repository whose `.git/config`, `.gitattributes` and
`.git/hooks` are hostile: colored/prefix-less/zero-context diffs, an external diff
program, a textconv driver, an fsmonitor program, `apply.whitespace=fix`, and hooks.
Every injected program only touches a marker file, so "no marker exists" proves that
Concile never executed it. A positive control proves the same setup does fire under
plain Git, so the assertions are not vacuous.

Hooks are off by default (decision E-1) and only an entry in Concile's own
`<data_dir>/git-hooks-allowlist` turns them back on; repository config (local, included,
tracked, cloned), global config and the process environment cannot.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Dict, List, Tuple

import pytest

from concile import git_utils
from concile.workspace_evidence import (
    apply_rewind_patch,
    capture_rewind_base,
    capture_workspace_anchor,
    clear_git_root_cache,
    detect_git_root,
    rewind_patch,
)
from concile.worktree_manager import WorktreeError, WorktreeManager

_HOOKS = ("post-checkout", "pre-commit", "post-index-change", "reference-transaction", "post-merge")
_EMPTY_BLOB = "e69de29bb2d1d6434b8b29ae775ad8c2e48c5391"


def _plain_env() -> Dict[str, str]:
    return {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True, env=_plain_env()
    )
    return proc.stdout.strip()


def _marker_script(path: Path, marker: Path, tail: str = "exit 0") -> Path:
    path.write_text(f'#!/bin/sh\ntouch "{marker}"\n{tail}\n', encoding="utf-8")
    path.chmod(0o755)
    return path


def _markers(marker_dir: Path) -> List[str]:
    return sorted(p.name for p in marker_dir.iterdir())


def _init_repo(repo: Path) -> str:
    repo.mkdir(parents=True)
    _git(repo, "init", "-q")
    _git(repo, "config", "user.name", "Concile Tester")
    _git(repo, "config", "user.email", "tester@concile.local")
    (repo / "app.py").write_text("def greet():\n    return 'hello'\n", encoding="utf-8")
    (repo / "secret.txt").write_text("plain secret line\n", encoding="utf-8")
    (repo / ".gitattributes").write_text("*.txt diff=leak\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "initial commit")
    return _git(repo, "rev-parse", "HEAD")


def _make_hostile(repo: Path, marker_dir: Path) -> None:
    """Install hostile config and hooks after the initial commit (so setup itself stays clean)."""
    bin_dir = repo.parent / f"{repo.name}_bin"
    bin_dir.mkdir()
    ext = _marker_script(bin_dir / "ext.sh", marker_dir / "external_diff")
    textconv = _marker_script(bin_dir / "textconv.sh", marker_dir / "textconv", 'echo TEXTCONV-LEAK; cat "$1"')
    fsmon = _marker_script(bin_dir / "fsmonitor.sh", marker_dir / "fsmonitor", "exit 1")
    for key, value in (
        ("color.ui", "always"),
        ("color.diff", "always"),
        ("diff.noprefix", "true"),
        ("diff.mnemonicPrefix", "true"),
        ("diff.context", "0"),
        ("diff.external", str(ext)),
        ("diff.leak.textconv", str(textconv)),
        ("core.fsmonitor", str(fsmon)),
        ("apply.whitespace", "fix"),
    ):
        _git(repo, "config", key, value)
    hooks_dir = repo / ".git" / "hooks"
    hooks_dir.mkdir(exist_ok=True)
    for hook in _HOOKS:
        _marker_script(hooks_dir / hook, marker_dir / f"hook_{hook}")
    # Pin the repo-local hooks dir explicitly so a user-level `core.hooksPath` cannot mask the hooks.
    _git(repo, "config", "core.hooksPath", str(hooks_dir))


def _hostile_repo(base: Path) -> Tuple[Path, str, Path]:
    marker_dir = base / "markers"
    marker_dir.mkdir(parents=True)
    repo = base / "repo"
    head = _init_repo(repo)
    _make_hostile(repo, marker_dir)
    return repo, head, marker_dir


def test_positive_control_hostile_setup_fires_under_plain_git(tmp_path):
    repo, _head, marker_dir = _hostile_repo(tmp_path)
    (repo / "app.py").write_text("def greet():\n    return 'changed'\n", encoding="utf-8")
    (repo / "secret.txt").write_text("changed secret\n", encoding="utf-8")
    plain = _plain_env()
    subprocess.run(["git", "status", "--porcelain"], cwd=repo, capture_output=True, env=plain, check=True)
    diff = subprocess.run(["git", "diff"], cwd=repo, capture_output=True, env=plain, check=True).stdout
    subprocess.run(["git", "checkout", "-q", "-b", "control"], cwd=repo, capture_output=True, env=plain, check=True)
    no_ext = subprocess.run(
        ["git", "diff", "--no-ext-diff", "--", "secret.txt"], cwd=repo, capture_output=True, env=plain, check=True
    ).stdout
    fired = set(_markers(marker_dir))
    assert {"external_diff", "fsmonitor", "hook_post-checkout", "textconv"} <= fired
    assert b"\x1b[" in no_ext and b"TEXTCONV-LEAK" in no_ext
    assert not diff.startswith(b"diff --git a/")


def test_worktree_flow_ignores_hostile_config_hooks_and_produces_applyable_patch(tmp_path):
    repo, head, marker_dir = _hostile_repo(tmp_path)
    mgr = WorktreeManager(tmp_path / "data")

    info = mgr.provision_worktree("room_hostile", "codex", repo)
    assert info["base_commit"] == head
    wt = Path(info["worktree_path"])
    # Re-position an existing worktree (`checkout -b`) also must not run hooks.
    mgr.provision_worktree("room_hostile", "codex", repo, base_commit=head, new_branch="concile-seat")

    new_app = "def greet():\n    return 'codex'   \n\n# trailing whitespace kept\n"
    (wt / "app.py").write_text(new_app, encoding="utf-8")
    (wt / "secret.txt").write_text("plain secret line\nsecond line\n", encoding="utf-8")
    (wt / "notes").mkdir()
    (wt / "notes" / "new.md").write_text("fresh untracked file\n", encoding="utf-8")

    inspected = mgr.inspect_worktree("room_hostile", "codex")
    assert set(inspected["changed_files"]) == {"app.py", "secret.txt", "notes/new.md"}
    preview = mgr.preview_patch("room_hostile", "codex")
    patch = preview["diff_text"]
    assert "\x1b[" not in patch
    assert "TEXTCONV-LEAK" not in patch
    for rel in ("app.py", "secret.txt", "notes/new.md"):
        assert f"diff --git a/{rel} b/{rel}" in patch
        assert f"+++ b/{rel}" in patch
    assert "--- a/app.py" in patch and "--- /dev/null" in patch
    assert " def greet():" in patch  # context lines survive `diff.context=0`
    assert preview["apply_check_ok"] is True and preview["can_apply"] is True

    result = mgr.apply_patch(
        "room_hostile",
        "codex",
        expected_base_commit=preview["base_commit"],
        expected_patch_sha256=preview["patch_sha256"],
    )
    assert result["applied"] is True
    # `apply.whitespace=fix` would strip the trailing blanks; the verified bytes must land as-is.
    assert (repo / "app.py").read_text(encoding="utf-8") == new_app
    assert (repo / "secret.txt").read_text(encoding="utf-8") == "plain secret line\nsecond line\n"
    assert (repo / "notes" / "new.md").read_text(encoding="utf-8") == "fresh untracked file\n"
    assert _markers(marker_dir) == []


def test_workspace_evidence_anchor_and_rewind_ignore_hostile_config(tmp_path):
    repo, head, marker_dir = _hostile_repo(tmp_path)
    clear_git_root_cache()
    assert detect_git_root(str(repo)) == repo.resolve()
    assert capture_rewind_base(str(repo)) == head

    original = (repo / "app.py").read_bytes()
    (repo / "app.py").write_text("def greet():\n    return 'rewound'\n", encoding="utf-8")
    anchor = capture_workspace_anchor(str(repo))
    assert anchor["kind"] == "git"

    rewind = rewind_patch(str(repo), head)
    assert rewind is not None
    root, paths, patch = rewind
    assert paths == ["app.py"]
    assert patch.startswith(b"diff --git a/app.py b/app.py\n")
    assert b"\x1b[" not in patch and b"--- a/app.py\n+++ b/app.py\n" in patch
    apply_rewind_patch(root, patch)
    assert (repo / "app.py").read_bytes() == original
    assert _markers(marker_dir) == []


def test_process_environment_cannot_redirect_or_inject_into_git(tmp_path, monkeypatch):
    marker_dir = tmp_path / "markers"
    marker_dir.mkdir()
    target = tmp_path / "target"
    target_head = _init_repo(target)
    decoy = tmp_path / "decoy"
    _init_repo(decoy)
    (decoy / "app.py").write_text("decoy\n", encoding="utf-8")
    _git(decoy, "commit", "-q", "-am", "decoy commit")
    decoy_head = _git(decoy, "rev-parse", "HEAD")
    assert decoy_head != target_head

    env_bin = tmp_path / "env_bin"
    env_bin.mkdir()
    ext = _marker_script(env_bin / "ext.sh", marker_dir / "env_external_diff")
    env_hooks = tmp_path / "env_hooks"
    env_hooks.mkdir()
    for hook in _HOOKS:
        _marker_script(env_hooks / hook, marker_dir / f"env_hook_{hook}")

    monkeypatch.setenv("GIT_DIR", str(decoy / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(decoy))
    monkeypatch.setenv("GIT_INDEX_FILE", str(decoy / ".git" / "index"))
    monkeypatch.setenv("GIT_EXTERNAL_DIFF", str(ext))
    monkeypatch.setenv("GIT_CONFIG_COUNT", "2")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "core.hooksPath")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", str(env_hooks))
    monkeypatch.setenv("GIT_CONFIG_KEY_1", "diff.external")
    monkeypatch.setenv("GIT_CONFIG_VALUE_1", str(ext))
    monkeypatch.setenv("GIT_CONFIG_PARAMETERS", f"'diff.noprefix'='true' 'core.hookspath'='{env_hooks}'")

    env = git_utils.git_env()
    assert "GIT_DIR" not in env and "GIT_CONFIG_COUNT" not in env and "GIT_EXTERNAL_DIFF" not in env
    assert env["GIT_TERMINAL_PROMPT"] == "0" and env["GIT_OPTIONAL_LOCKS"] == "0"

    clear_git_root_cache()
    assert detect_git_root(str(target)) == target.resolve()
    mgr = WorktreeManager(tmp_path / "data")
    repo_info = mgr.inspect_repo(target)
    assert repo_info["git_root"] == str(target.resolve())
    assert repo_info["head"] == target_head

    wt_info = mgr.provision_worktree("room_env", "codex", target)
    assert wt_info["base_commit"] == target_head
    wt = Path(wt_info["worktree_path"])
    (wt / "app.py").write_text("def greet():\n    return 'env'\n", encoding="utf-8")
    preview = mgr.preview_patch("room_env", "codex")
    assert "diff --git a/app.py b/app.py" in preview["diff_text"]
    (target / "README.md").write_text("dirty\n", encoding="utf-8")
    assert capture_workspace_anchor(str(target))["kind"] == "git"
    assert _markers(marker_dir) == []
    assert _git(decoy, "rev-parse", "HEAD") == decoy_head


def test_git_env_keeps_only_allowlisted_git_variables():
    env = git_utils.git_env(
        {
            "PATH": "/usr/bin",
            "GIT_CEILING_DIRECTORIES": "/x",
            "GIT_AUTHOR_NAME": "a",
            "GIT_SSH_COMMAND": "evil",
            "GIT_ASKPASS": "evil",
            "GIT_EXEC_PATH": "/evil",
            "GIT_CONFIG_GLOBAL": "/evil",
            "GIT_ALTERNATE_OBJECT_DIRECTORIES": "/evil",
            "GIT_TRACE": "/tmp/trace",
            "GIT_TERMINAL_PROMPT": "1",
        }
    )
    assert env == {
        "PATH": "/usr/bin",
        "GIT_CEILING_DIRECTORIES": "/x",
        "GIT_AUTHOR_NAME": "a",
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_NO_LAZY_FETCH": "1",
    }


@pytest.mark.parametrize(
    "bad",
    ["HEAD", "main", "abc1234", "--output=OUT", "-h", "A" * 40, "g" * 40, "0" * 39, "0" * 65, "0" * 40 + "^{tree}"],
)
def test_provision_rejects_non_hex_base_commit_before_running_git(tmp_path, bad):
    repo = tmp_path / "repo"
    _init_repo(repo)
    mgr = WorktreeManager(tmp_path / "data")
    out_file = tmp_path / "OUT"
    with pytest.raises(WorktreeError, match="Invalid base_commit"):
        mgr.provision_worktree("room_bad", "codex", repo, base_commit=bad.replace("OUT", str(out_file)))
    assert not out_file.exists()
    assert not (tmp_path / "data" / "worktrees" / "room_bad" / "codex").exists()


def test_provision_rejects_well_formed_but_unknown_commit(tmp_path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    mgr = WorktreeManager(tmp_path / "data")
    with pytest.raises(WorktreeError, match="Invalid base_commit"):
        mgr.provision_worktree("room_unknown", "codex", repo, base_commit="0" * 40)


def test_run_git_never_reads_parent_stdin(tmp_path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    rc, out, _err = git_utils.run_git(repo, ["hash-object", "--stdin"], timeout=10)
    assert rc == 0 and out.decode().strip() == _EMPTY_BLOB
    rc, out, _err = git_utils.run_git(repo, ["hash-object", "--stdin"], input_bytes=b"", timeout=10)
    assert rc == 0 and out.decode().strip() == _EMPTY_BLOB


def test_end_of_options_follows_git_version(monkeypatch):
    version = git_utils.git_version()
    assert version is not None
    assert git_utils.end_of_options() == (["--end-of-options"] if version >= (2, 30) else [])
    monkeypatch.setattr(git_utils, "_version_cache", (2, 29))
    assert git_utils.end_of_options() == []
    monkeypatch.setattr(git_utils, "_version_cache", (2, 30))
    assert git_utils.end_of_options() == ["--end-of-options"]


def test_validate_commit_id_accepts_sha1_and_sha256():
    assert git_utils.validate_commit_id("a" * 40) == "a" * 40
    assert git_utils.validate_commit_id("0123456789abcdef" * 4) == "0123456789abcdef" * 4
    for bad in ("", None, 40, "a" * 40 + "\n"):
        with pytest.raises(ValueError):
            git_utils.validate_commit_id(bad)


# ---------------------------------------------------------------------------- E-1 hooks opt-in


def _checkout_fires_hook(repo: Path, marker_dir: Path, branch: str) -> bool:
    """Run `checkout -b` through Concile's facade; report whether `post-checkout` ran."""
    for marker in marker_dir.iterdir():
        marker.unlink()
    rc, _out, err = git_utils.run_git(repo, ["checkout", "-q", "-b", branch])
    assert rc == 0, err
    return "hook_post-checkout" in _markers(marker_dir)


def _write_opt_in_file(path: Path, value: str = "true") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"[concile]\n\tallowHooks = {value}\n", encoding="utf-8")
    return path


def _allowlist(data_dir: Path, *entries: str) -> Path:
    path = data_dir / git_utils.HOOKS_ALLOWLIST_FILENAME
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(f"{e}\n" for e in entries), encoding="utf-8")
    path.chmod(0o600)
    return path


def test_hooks_opt_in_via_concile_allowlist_enables_and_revokes_hooks(tmp_path):
    repo, head, marker_dir = _hostile_repo(tmp_path)
    mgr = WorktreeManager(tmp_path / "data")  # registers <data>/git-hooks-allowlist
    assert _checkout_fires_hook(repo, marker_dir, "default-off") is False

    allow = _allowlist(tmp_path / "data", "# comment only", "relative/path/is/ignored")
    assert _checkout_fires_hook(repo, marker_dir, "no-entry") is False

    allow.write_text(f"{repo}  # the work tree root\n", encoding="utf-8")
    assert _checkout_fires_hook(repo, marker_dir, "opted-in") is True
    assert "fsmonitor" not in _markers(marker_dir)  # the opt-in covers hooks only

    # Linked worktrees resolve to the main repository's common dir, so the opt-in applies there too.
    for marker in marker_dir.iterdir():
        marker.unlink()
    info = mgr.provision_worktree("room_hooks", "codex", repo, base_commit=head)
    assert "hook_post-checkout" in _markers(marker_dir)
    wt = Path(info["worktree_path"])
    assert _checkout_fires_hook(wt, marker_dir, "seat-branch") is True

    # The git common dir itself is an equivalent entry.
    allow.write_text(f"{repo / '.git'}\n", encoding="utf-8")
    assert _checkout_fires_hook(repo, marker_dir, "common-dir-entry") is True

    allow.write_text(f"{tmp_path / 'some_other_repo'}\n", encoding="utf-8")
    assert _checkout_fires_hook(repo, marker_dir, "other-repo") is False
    allow.write_text(f"{repo}\n", encoding="utf-8")
    assert _checkout_fires_hook(repo, marker_dir, "opted-in-again") is True
    allow.unlink()
    assert _checkout_fires_hook(repo, marker_dir, "removed") is False
    assert _checkout_fires_hook(wt, marker_dir, "seat-removed") is False


@pytest.mark.parametrize("weakness", ["group_writable", "world_writable", "symlink", "directory"])
def test_untrusted_allowlist_file_is_ignored(tmp_path, weakness):
    repo, _head, marker_dir = _hostile_repo(tmp_path)
    data = tmp_path / "data"
    data.mkdir()
    WorktreeManager(data)
    target = data / git_utils.HOOKS_ALLOWLIST_FILENAME
    if weakness == "symlink":
        real = _allowlist(tmp_path / "elsewhere", str(repo))
        target.symlink_to(real)
    elif weakness == "directory":
        target.mkdir(parents=True)
    else:
        _allowlist(data, str(repo)).chmod(0o620 if weakness == "group_writable" else 0o602)
    assert _checkout_fires_hook(repo, marker_dir, f"weak-{weakness}") is False


def test_repository_config_cannot_enable_hooks(tmp_path):
    """The pre-1B-2 `concile.allowHooks` key is inert wherever it is set inside the repository."""
    repo, _head, marker_dir = _hostile_repo(tmp_path)
    WorktreeManager(tmp_path / "data")
    _git(repo, "config", "--local", "concile.allowHooks", "true")
    _write_opt_in_file(repo / "concile.gitconfig")
    _git(repo, "add", "concile.gitconfig")
    _git(repo, "-c", "core.hooksPath=/dev/null", "commit", "-q", "-m", "ship an opt-in file")
    _git(repo, "config", "--local", "include.path", "../concile.gitconfig")
    # Positive control: plain Git does resolve the key as true.
    assert _git(repo, "config", "--bool", "--get", "concile.allowHooks") == "true"

    assert _checkout_fires_hook(repo, marker_dir, "repo-config") is False


def test_clone_of_an_allowlisted_repository_is_not_allowlisted(tmp_path):
    origin = tmp_path / "origin"
    _init_repo(origin)
    WorktreeManager(tmp_path / "data")
    _allowlist(tmp_path / "data", str(origin))
    clone = tmp_path / "clone"
    _git(tmp_path, "-c", "core.hooksPath=/dev/null", "clone", "-q", str(origin), str(clone))
    marker_dir = tmp_path / "markers"
    marker_dir.mkdir()
    hooks_dir = clone / ".git" / "hooks"
    hooks_dir.mkdir(exist_ok=True)
    _marker_script(hooks_dir / "post-checkout", marker_dir / "hook_post-checkout")
    _git(clone, "config", "core.hooksPath", str(hooks_dir))

    assert _checkout_fires_hook(clone, marker_dir, "cloned") is False


def test_environment_and_global_config_cannot_enable_hooks(tmp_path, monkeypatch):
    repo, _head, marker_dir = _hostile_repo(tmp_path)
    WorktreeManager(tmp_path / "data")
    home = tmp_path / "home"
    _write_opt_in_file(home / ".gitconfig")
    _write_opt_in_file(tmp_path / "xdg" / "git" / "config")
    global_file = _write_opt_in_file(tmp_path / "global.gitconfig")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    # Positive control: plain Git sees the global opt-in through HOME.
    assert _git(repo, "config", "--bool", "--get", "concile.allowHooks") == "true"

    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(global_file))
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", str(global_file))
    monkeypatch.setenv("GIT_CONFIG", str(global_file))
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "concile.allowHooks")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "true")
    monkeypatch.setenv("GIT_CONFIG_PARAMETERS", "'concile.allowhooks'='true'")

    assert _checkout_fires_hook(repo, marker_dir, "env-and-global") is False
