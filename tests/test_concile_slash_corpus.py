"""Slash-command corpus (plan task 4F): today's observable output of every built-in command and its argument
variants, pinned byte for byte in `tests/fixtures/slash_corpus.json`.

Three layers are recorded:

* `catalog`: the built-in command listing (`get_slash_commands`) for every locale, in catalog order, and the
  seat-aware catalog of a fixture room (`build_capability_catalog`);
* `parse`: `parse_slash_command`, `validate_slash_dispatch` against single-seat catalogs and
  `format_prompt_for_provider` for every provider, per raw prompt;
* `execute`: each Concile-answered command sent through the real orchestrator (`send_message`) in a fixture
  room with fake adapters: the reply or the error, the events it appended and the seat settings afterwards.

Generated ids, timestamps, temp paths and git hashes are normalized. A diff means observable behavior changed;
if the change is intended, regenerate with ``CONCILE_UPDATE_SLASH_CORPUS=1`` and review the fixture diff.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from concile import migrations_003_schedules, scheduler
from concile.cron_expr import DetectedTimeZone
from concile.dispatch_models import SendRequest
from concile.event_log import EventLog
from concile.orchestrator import ConcileOrchestrator
from concile.providers.drivers import default_capabilities
from concile.redaction import normalize_workspace_path
from concile.slash_commands import (
    build_capability_catalog,
    format_prompt_for_provider,
    get_slash_commands,
    parse_slash_command,
    validate_slash_dispatch,
)

FIXTURE = ROOT / "tests" / "fixtures" / "slash_corpus.json"
UPDATE_ENV = "CONCILE_UPDATE_SLASH_CORPUS"
PROVIDERS = ("codex", "antigravity", "claude", "opencode", "pi", "hermes", "acp", "hermes_acp")
LOCALES = ("en", "de", "zh-TW")

_ID_RE = re.compile(r"\b(run|rnd|evt|room|int|att|goal|wf|lease|req|proc|ses|step|sch|sched|eff)_[0-9A-Za-z]{6,}\b")
_HEX_RE = re.compile(r"\b[0-9a-f]{12,64}\b")
_TIME_KEYS = frozenset({"ts", "timestamp", "duration_ms", "elapsed_ms", "deadline", "last_activity", "next_run",
                        "ttl_seconds"})

# Raw prompts of the parser layer: every built-in command and its argument variants (valid and invalid).
PARSE_PROMPTS: List[str] = [
    "/goal", "/goal Ship the release", "@codex @pi /goal Ship it", "/goal -- clear the cache", "/goal --",
    "/goal status", "/goal status now", "/goal pause", "/goal pause x", "/goal clear", "/goal clear y",
    "/goal resume", "/goal resume goal_abc123", "/goal resume a b", "/goal resume !bad",
    "/goal budget tokens=200k usd=5 time=2h", "/goal budget tokens=1m", "/goal budget usd=0", "/goal budget",
    "/goal budget minutes=30 hours=1", "/goal budget mins=15", "/goal budget tokens=2k tokens=3k",
    "/goal budget foo=1", "/goal budget usd=nan",
    "/fork", "/fork My branch", "/rewind", "/rewind 4", "/rewind 4 files", "/rewind history", "/rewind all 7",
    "/rewind bogus", "/clear", "@codex /clear", "/compact", "/compact keep decisions", "/btw what is X?",
    "/steer focus on tests", "/steer", "/schedule", "/schedule list", "/schedule once 10m ping",
    "/schedule ONCE 5m hi", "/schedule cron \"0 9 * * 1\" weekly", "/schedule pause sch_1", "/schedule resume",
    "/schedule delete sch_2", "/schedule bogus", "/browser https://example.org", "/review", "/review uncommitted",
    "/review branch main", "/review branch", "/review commit HEAD~1", "/review commit", "/review ultrareview",
    "/review ultrareview auth paths", "/review the parser", "/discuss", "/discuss pros and cons", "/stop",
    "@pi /stop", "/plan", "/plan on", "/plan OFF", "@claude /plan on", "/plan draft the migration",
    "/grill-me", "/grill-me caching", "/boost prove it", "/diff", "/context", "/usage", "/tasks", "/add-dir",
    "/add-dir ../other", "/worktree", "/worktree status", "/worktree create", "/worktree diff",
    "/worktree apply abc def", "/worktree prune", "/worktree enable", "/worktree disable", "/worktree bogus",
    "/model", "/model gpt-x", "/effort high", "/mode read-only", "/teamwork build it", "/swarm split it",
    "/research the bug", "/brainstorm names", "/learn the rule", "/alien-science atoms", "/skills", "/agents",
    "/mcp", "/hooks", "/login", "/logout", "/keybindings", "/config", "/my-skill do it", "/agent:helper go",
    "/UNKNOWN-cmd x", "not a command", "", "@codex", "/goal Use /plan inside", "/plan see /a/b/plan.md",
]


def _seat(handle: str, provider: str, *, access: str = "full-access") -> Dict[str, Any]:
    return {"handle": handle, "provider": provider, "label": handle.capitalize(), "model": f"{provider}-m1",
            "effort": "medium", "access_mode": access, "enabled": True}


class _Stub:
    """Fake provider adapter: deterministic answers, native steering/fork for the providers that have them."""

    def __init__(self, provider: str) -> None:
        self.provider = provider

    def is_available(self) -> bool:
        return True

    def health(self) -> Dict[str, Any]:
        return {"available": True, "provider": self.provider}

    def capabilities(self) -> Dict[str, Any]:
        return {"provider_id": self.provider, "supports_mid_turn_steering": self.provider in ("codex", "pi"),
                "connected": True}

    def supports_structured_interview(self) -> bool:
        return False

    def list_models(self, **_kw: Any) -> List[Dict[str, Any]]:
        return [{"id": f"{self.provider}-m1", "displayName": self.provider, "efforts": ["low", "medium", "high"],
                 "defaultEffort": "medium"}]

    def list_seats(self) -> List[Dict[str, Any]]:
        return []

    def list_agents(self) -> List[Dict[str, Any]]:
        return [{"name": "helper", "description": "Fixture agent"}]

    def list_skills(self, _ws: str = "") -> List[Dict[str, Any]]:
        return []

    def fork_thread(self, thread_id: str) -> Dict[str, Any]:
        return {"thread": {"id": f"{thread_id}_forked"}}

    def steer_turn(self, *args: Any, **kwargs: Any) -> Dict[str, Any]:
        return {"ok": True, "provider": self.provider, "turn_id": "t_steer_1"}

    steer_room = steer_turn

    def cancel(self, _run_key: str) -> bool:
        return True

    def close(self) -> None:
        pass

    def run_turn(self, prompt: str, **kw: Any) -> Dict[str, Any]:
        tid = kw.get("thread_id") or kw.get("session_id") or f"{self.provider}_thr_1"
        if kw.get("on_session_bound"):
            kw["on_session_bound"](tid, f"{self.provider}_stub")
        return {"transport": f"{self.provider}_stub", "thread_id": tid, "session_id": tid,
                "model": kw.get("model") or f"{self.provider}-m1", "effort": "medium", "thinking": "",
                "response": f"reply from {self.provider}"}


class _Normalizer:
    """Stable aliases for generated ids (in order of first appearance), masked times, paths and git hashes."""

    def __init__(self, paths: Dict[str, str]) -> None:
        self._paths = sorted(paths.items(), key=lambda kv: len(kv[0]), reverse=True)
        self._aliases: Dict[str, str] = {}
        self._counters: Dict[str, int] = {}

    def _alias(self, raw: str) -> str:
        if raw not in self._aliases:
            prefix = raw.split("_", 1)[0]
            self._counters[prefix] = self._counters.get(prefix, 0) + 1
            self._aliases[raw] = f"<{prefix}#{self._counters[prefix]}>"
        return self._aliases[raw]

    def text(self, value: str) -> str:
        out = value
        for raw, token in self._paths:
            out = out.replace(raw, token)
        out = _ID_RE.sub(lambda m: self._alias(m.group(0)), out)
        return _HEX_RE.sub("<hex>", out)

    def value(self, obj: Any, key: str = "") -> Any:
        if (key in _TIME_KEYS or key.endswith("_at")) and isinstance(obj, (int, float)) and not isinstance(obj, bool):
            return "<time>"
        if isinstance(obj, str):
            return self.text(obj)
        if isinstance(obj, (list, tuple)):
            return [self.value(v) for v in obj]
        if isinstance(obj, dict):
            return {self.text(str(k)): self.value(v, str(k)) for k, v in obj.items()}
        return obj


def _git(repo: Path, *args: str) -> None:
    env = {**os.environ, "GIT_AUTHOR_DATE": "2026-01-01T00:00:00Z", "GIT_COMMITTER_DATE": "2026-01-01T00:00:00Z"}
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, env=env)


def _fixture_repo(repo: Path) -> None:
    repo.mkdir(parents=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "corpus@concile.test")
    _git(repo, "config", "user.name", "Corpus")
    _git(repo, "config", "commit.gpgsign", "false")
    (repo / "proof.txt").write_text("evidence\n", encoding="utf-8")
    skill = repo / ".agents" / "skills" / "demo"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("---\nname: demo\ndescription: Demo skill\n---\nBody\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")
    (repo / "proof.txt").write_text("evidence\nchanged\n", encoding="utf-8")


def _error(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"


def _grouped(per_provider: Dict[str, str]) -> Dict[str, List[str]]:
    """`{outcome: [providers]}` in provider order (most rows agree across providers)."""
    out: Dict[str, List[str]] = {}
    for prov, value in per_provider.items():
        out.setdefault(value, []).append(prov)
    return out


def _parse_layer() -> List[Dict[str, Any]]:
    catalogs = {
        prov: build_capability_catalog(seat_configs=[_seat("s", prov)], workspace_path="",
                                       instance_caps={"s": default_capabilities(prov)})
        for prov in PROVIDERS
    }
    out: List[Dict[str, Any]] = []
    for raw in PARSE_PROMPTS:
        parsed = parse_slash_command(raw)
        row: Dict[str, Any] = {"prompt": raw}
        if parsed is None:
            row["parsed"] = None
            out.append(row)
            continue
        row["parsed"] = {**parsed.to_dict(), "leading_mentions": list(parsed.leading_mentions)}
        validation: Dict[str, Any] = {}
        prompts: Dict[str, Any] = {}
        for prov in PROVIDERS:
            try:
                entry = validate_slash_dispatch(parsed, [_seat("s", prov)], catalog=catalogs[prov])
                validation[prov] = "ok:" + str(entry["name"])
            except (ValueError, PermissionError) as exc:
                validation[prov] = _error(exc)
            try:
                prompts[prov] = format_prompt_for_provider("<projected>", provider=prov, slash=parsed)
            except ValueError as exc:
                prompts[prov] = _error(exc)
        row["validate"] = _grouped(validation)
        row["format"] = _grouped(prompts)
        out.append(row)
    return out


def _catalog_layer() -> Dict[str, Any]:
    seats = [_seat(prov, prov) for prov in ("codex", "antigravity", "pi", "acp")] + [
        _seat("ro", "claude", access="read-only")]
    return {
        "builtin": get_slash_commands("en"),
        # The locale-dependent fields of the other locales (the rest equals `builtin`, asserted below).
        "localized": {loc: [{k: e[k] for k in _LOCALIZED_KEYS} for e in get_slash_commands(loc)]
                      for loc in LOCALES[1:]},
        "builtin_worktrees_disabled": [e for e in get_slash_commands("en", worktrees_enabled=False)
                                       if e["name"] == "worktree"],
        "room": build_capability_catalog(
            locale="de", seat_configs=seats, workspace_path="",
            effective_policies={"ro": {"blocked": True, "reason": "fixture block"}},
            dynamic_commands=[{"name": "clear", "description": "ACP clear"}, {"name": "acp-only"}],
            codex_skills=[{"name": "fix-it", "description": "Codex skill", "path": "/skills/fix-it"}],
            agy_agents=[{"name": "Helper", "description": "Agent"}],
            instance_caps={prov: default_capabilities(prov) for prov in PROVIDERS},
        ),
    }


_LOCALIZED_KEYS = ("name", "execution_kind_label", "usage", "description", "badges")


def test_slash_catalog_locales_differ_only_in_localized_fields() -> None:
    base = [{k: v for k, v in e.items() if k not in _LOCALIZED_KEYS} for e in get_slash_commands("en")]
    for loc in LOCALES[1:]:
        assert [{k: v for k, v in e.items() if k not in _LOCALIZED_KEYS} for e in get_slash_commands(loc)] == base


# Prompts sent through the orchestrator, in order; `{schedule}` is the id of the last created schedule.
EXECUTE_PROMPTS: List[str] = [
    "/diff", "/context", "/usage", "/tasks", "/skills", "/agents", "/mcp", "/hooks",
    "/add-dir", "/add-dir {extra}", "@codex /add-dir @pi {extra}",
    "/model", "@codex /model", "@codex /model gpt-x", "/effort", "@claude /effort HIGH", "/effort bogus",
    "/mode", "/mode bogus", "@pi /mode read-only", "@codex /mode full-access",
    "/plan on", "@claude /plan off", "@pi /plan ON",
    "/schedule", "/schedule list", "@codex /schedule once 10m ping codex", "/schedule once 5m all seats",
    "/schedule once", "/schedule once 5m", "@codex /schedule cron \"0 9 * * 1\" weekly sync",
    "@pi /schedule cron 30 8 * * 1-5 standup", "/schedule cron bad", "/schedule cron \"0 9 * * 1",
    "/schedule list", "/schedule pause {schedule}", "/schedule pause", "/schedule pause sch_missing00",
    "/schedule resume {schedule}", "/schedule resume", "/schedule resume sch_missing00",
    "/schedule delete {schedule}", "/schedule delete", "/schedule delete sch_missing00", "/schedule bogus",
    "/worktree", "/worktree status", "/worktree bogus", "/worktree disable", "/worktree enable",
    "@codex /worktree create", "@codex /worktree diff", "/worktree diff", "@codex /worktree apply",
    "@codex /worktree apply abc def", "/worktree apply x y", "/worktree status", "/worktree prune",
    "/rewind", "/rewind 2 files", "/rewind 1 chat", "/rewind bogus",
    "@codex /steer focus on tests", "/steer", "@codex /steer", "@claude /steer go",
    "/fork Child room", "@codex /fork", "@pi /fork @pi side",
    "/clear", "@codex /clear",
    "/goal status", "@codex /goal pause", "/goal budget tokens=1k", "/goal resume", "/goal status extra",
    "/login", "/unknown-cmd", "/stop",
]
LOCALE_PROMPTS: List[str] = ["/usage", "/tasks", "/effort bogus", "/schedule once", "@codex /model gpt-y",
                             "/worktree status", "/hooks", "/clear"]


def _execute_layer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Dict[str, Any]:
    monkeypatch.setenv("CONCILE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home" / ".hermes"))
    monkeypatch.setenv("CONCILE_LANG", "en")
    # Schedules default to the host's time zone; pin it so the corpus does not depend on the machine (CI: UTC).
    # A non-UTC zone keeps the zone visibly carried through `/schedule` replies.
    pinned_tz = lambda: DetectedTimeZone("Asia/Taipei", "localtime")
    monkeypatch.setattr(scheduler, "detect_user_tz", pinned_tz)
    monkeypatch.setattr(migrations_003_schedules, "detect_user_tz", pinned_tz)
    repo = tmp_path / "repo"
    _fixture_repo(repo)
    extra = tmp_path / "extra"
    extra.mkdir()
    workspace = normalize_workspace_path(str(repo))
    norm = _Normalizer({workspace: "<workspace>", str(repo): "<workspace>", str(tmp_path.resolve()): "<tmp>",
                        str(tmp_path): "<tmp>"})
    stubs = {key: _Stub(prov) for key, prov in (("codex", "codex"), ("agy", "antigravity"), ("claude", "claude"),
                                                 ("pi", "pi"), ("hermes", "hermes"), ("opencode", "opencode"))}
    log = EventLog(db_path=tmp_path / "corpus.db")
    orch = ConcileOrchestrator(event_log=log, **stubs)
    steps: List[Dict[str, Any]] = []
    try:
        room_id = log.create_room(title="Corpus", auto_mode="off", workspace_path=workspace, seat_configs=[
            _seat("codex", "codex"), _seat("claude", "claude"), _seat("pi", "pi"),
            _seat("agy", "antigravity", access="turbo")])["room_id"]
        log.append_event(room_id, author_seat="user", kind="question", content="seed question")
        log.append_event(room_id, author_seat="codex", kind="proposal", content="seed answer")
        log.upsert_seat_session(room_id, "codex", external_thread_id="thr_codex_1", transport="codex")
        log.upsert_seat_session(room_id, "pi", external_thread_id="thr_pi_1", transport="pi")
        schedule_id = ""

        def _run(prompt: str) -> Dict[str, Any]:
            nonlocal schedule_id
            text = prompt.replace("{extra}", str(extra)).replace("{schedule}", schedule_id)
            before = int(log.list_events(room_id, limit=1000)[-1]["seq"])
            row: Dict[str, Any] = {"prompt": norm.text(text)}
            try:
                out = orch.send_message(SendRequest(room_id=room_id, prompt=text))
                row["result"] = out
                rec = out.get("schedule") if isinstance(out, dict) else None
                if isinstance(rec, dict) and rec.get("schedule_id"):
                    schedule_id = str(rec["schedule_id"])
            except Exception as exc:  # noqa: BLE001 - the error text is the recorded outcome
                row["error"] = _error(exc)
            row["events"] = [
                {k: ev.get(k) for k in ("author_seat", "kind", "target_seats", "content", "metadata")}
                for ev in log.list_events(room_id, limit=1000) if int(ev["seq"]) > before]
            room = log.get_room(room_id)
            row["seats"] = [{k: c.get(k) for k in ("handle", "model", "effort", "access_mode")}
                            for c in room["seat_configs"]]
            row["room"] = {k: room.get(k) for k in ("extra_dirs", "worktree_enabled")}
            return norm.value(row)

        for prompt in EXECUTE_PROMPTS:
            steps.append(_run(prompt))
        log.set_locale("de")
        localized = [_run(prompt) for prompt in LOCALE_PROMPTS]
    finally:
        orch.close()
        log.close()
    return {"en": steps, "de": localized}


def _render(obj: Any) -> str:
    return json.dumps(obj, indent=1, ensure_ascii=False, default=str) + "\n"


def test_slash_corpus_is_unchanged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    corpus = {"catalog": _catalog_layer(), "parse": _parse_layer(), "execute": _execute_layer(tmp_path, monkeypatch)}
    rendered = _render(corpus)
    if os.environ.get(UPDATE_ENV) == "1":
        FIXTURE.write_text(rendered, encoding="utf-8")
        return
    expected = FIXTURE.read_text(encoding="utf-8")
    if rendered != expected:
        import difflib

        diff = "\n".join(list(difflib.unified_diff(expected.splitlines(), rendered.splitlines(),
                                                   "fixtures/slash_corpus.json", "actual", lineterm="", n=2))[:200])
        raise AssertionError(f"slash corpus drift (behavior change?); {UPDATE_ENV}=1 regenerates it:\n{diff}")


def test_slash_corpus_covers_every_builtin_command() -> None:
    """Every built-in catalog entry is exercised by the parser corpus (a new command needs corpus rows)."""
    parsed = [parse_slash_command(p) for p in PARSE_PROMPTS]
    names = {p.name for p in parsed if p is not None}
    keyed = names | {f"{p.name} {p.subcommand}" for p in parsed if p is not None and p.subcommand}
    missing = [e["name"] for e in get_slash_commands("en") if e["name"] not in keyed]
    assert missing == []


def test_slash_corpus_fixture_is_byte_stable_json() -> None:
    data: Optional[Dict[str, Any]] = json.loads(FIXTURE.read_text(encoding="utf-8"))
    assert data is not None and set(data) == {"catalog", "parse", "execute"}
