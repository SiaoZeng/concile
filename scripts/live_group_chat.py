"""Run with --compare for synthetic probes or --chat to read messages from stdin.
Both options use the existing CLI logins and can consume model credits. No production room.
"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from contextlib import closing
from pathlib import Path
from threading import Lock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from concile.dispatch_models import SendRequest
from concile.event_log import EventLog
from concile.orchestrator import ConcileOrchestrator
from concile.proc_utils import child_seat_env, popen_group_kwargs, terminate_tree
from concile.redaction import redact_text
from scripts.group_chat import Chat, RoutingError, recipients

COMMANDS = {
    "claude": ["claude", "-p", "--restricted", "--tools", "", "--strict-mcp-config",
               "--disable-slash-commands", "--no-session-persistence", "--max-budget-usd", "0.30", "--model", "haiku"],
    "codex": ["codex", "exec", "--ephemeral", "--ignore-user-config", "--sandbox", "read-only",
              "--skip-git-repo-check", "--disable", "plugins", "--disable", "apps", "--disable", "shell_tool",
              "--disable", "multi_agent", "-c", 'model_reasoning_effort="low"', "-"],
}
SEATS = tuple(COMMANDS)
PAIR = ("alpha", "beta")
CASES = {
    "public": "Jeder für sich, eine knappe Antwort. Wie viele Sekunden dauern 192 Bilder bei 24 Bildern pro Sekunde?",
    "review": ("@alpha Prüfe 17 × 19 = 323. Bitte anschließend Beta um eine unabhängige Gegenprüfung "
               "mit der unveränderten Referenz FR-17/A. Beta soll mir direkt das Endergebnis mit Referenz melden."),
    "decision": ("@beta Für eine Ausgabe fehlt meine Entscheidung zwischen Hochformat und Querformat. "
                 "Frag mich direkt nach der Auswahl. Keine weitere Aktion."),
}
LIMIT = 4


def invoke(seat: str, prompt: str) -> str:
    with tempfile.TemporaryDirectory(prefix="group-chat-") as workspace:
        with subprocess.Popen(COMMANDS[seat], cwd=workspace, env=child_seat_env(seat),
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              text=True, encoding="utf-8", **popen_group_kwargs()) as proc:
            try:
                output, _ = proc.communicate(prompt, timeout=90)
            finally:
                terminate_tree(proc, wait=True)
            if proc.returncode:
                raise subprocess.CalledProcessError(proc.returncode, COMMANDS[seat])
    if not output.strip():
        raise RuntimeError("empty_reply")
    return redact_text(output.removesuffix("\n"))


def baseline(question: str, call):
    """Run Concile's coordinator and ledger in a new disposable room using the same CLI calls."""
    targets = recipients("user", question, PAIR)
    lock = Lock()
    calls = 0
    exhausted = False

    class Transport:
        def is_available(self):
            return True

        def run_turn(self, prompt, **kwargs):
            nonlocal calls, exhausted
            with lock:
                if calls >= LIMIT:
                    exhausted = True
                    raise RuntimeError("limit")
                calls += 1
            return {"response": call(prompt)}

    with tempfile.TemporaryDirectory(prefix="group-baseline-") as d, closing(EventLog(Path(d) / "room.db")) as log:
        workspace = Path(d) / "workspace"
        workspace.mkdir()
        configs = [dict(provider="claude", handle=h, enabled=True, access_mode="read-only") for h in PAIR]
        room = log.create_room(title="Group chat", workspace_path=str(workspace), seat_configs=configs,
                               auto_mode="complete", auto_max_rounds=LIMIT, default_access_mode="read-only")
        with closing(ConcileOrchestrator(log, claude=Transport())) as orch:
            rid = room["room_id"]
            result = orch.send_message(SendRequest(room_id=rid, prompt=question, explicit_targets=targets,
                                                   timeout=400, wait_seconds=400))
            messages = [{"author": e["author_seat"], "text": e["content"]} for e in log.list_events(rid)
                        if e["kind"] in ("question", "proposal", "critique")]
            outcome = (result.get("autopilot") or {}).get("stop_reason") or "incomplete"
            return messages, "limit" if exhausted else outcome


def compare():
    for case, question in CASES.items():
        for mode in ("chat", "complete"):
            sizes = []

            def measured(prompt):
                sizes.append(len(prompt))
                return invoke("claude", prompt)

            if mode == "chat":
                chat = Chat(PAIR, lambda seat, prompt: measured(prompt))
                outcome = chat.send(question, LIMIT)
                messages = chat.messages
            else:
                messages, outcome = baseline(question, measured)
            print(json.dumps(dict(case=case, mode=mode, outcome=outcome, calls=len(sizes), input_chars=sum(sizes),
                                  replies=messages[1:]), ensure_ascii=False), flush=True)


def interactive():
    chat = Chat(SEATS, invoke)
    for line in sys.stdin:
        text = line.rstrip("\r\n")
        if text == "/quit":
            break
        if not text:
            continue
        first = len(chat.messages) + 1
        try:
            outcome = chat.send(text, LIMIT)
        except RoutingError as exc:
            outcome = str(exc)
        print(json.dumps(dict(outcome=outcome, replies=chat.messages[first:]), ensure_ascii=False), flush=True)


if __name__ == "__main__":
    modes = {"--compare": compare, "--chat": interactive}
    if len(sys.argv) != 2 or sys.argv[1] not in modes:
        raise SystemExit(__doc__)
    try:
        modes[sys.argv[1]]()
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        raise SystemExit(json.dumps({"error": type(exc).__name__})) from exc
