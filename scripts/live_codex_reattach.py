"""Opt-in authenticated acceptance test. Starts and stops only disposable local workers and daemon."""

import argparse
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from concile.codex_adapter import CodexAppServerClient, CodexRpcRejectedError
from concile.worker import WorkerClient


def wait_until(check, seconds, label):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        value = check()
        if value:
            return value
        time.sleep(0.025)
    raise RuntimeError("Timed out waiting for " + label)


def terminate(process):
    if process is not None and process.poll() is None:
        process.terminate()
        try:
            process.wait(8)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(5)


def run(model, exercise_input=False, multi_turn=False):
    binary = shutil.which("codex")
    if not binary:
        raise RuntimeError("Codex CLI is unavailable.")
    with tempfile.TemporaryDirectory(dir="/tmp", prefix="concile-live-") as temp:
        area = Path(temp)
        data, workspace, socket = area / "data", area / "workspace", area / "daemon.sock"
        data.mkdir(mode=0o700)
        workspace.mkdir(mode=0o700)
        provider_flags = ["--enable", "default_mode_request_user_input"] if exercise_input else []
        daemon = subprocess.Popen([binary, *provider_flags, "app-server", "--listen", f"unix://{socket}"],
                                  cwd=workspace, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        provider = CodexAppServerClient(daemon_socket=socket)
        worker = None
        db = None
        thread = ""
        archived = False
        client = WorkerClient(data)
        def start_worker():
            return subprocess.Popen([sys.executable, str(ROOT / "concile_server.py"), "--worker", "--data-dir", str(data)],
                                    env={**os.environ, "CONCILE_CODEX_DAEMON_SOCKET": str(socket)},
                                    cwd=workspace, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        def ready():
            if worker.poll() is not None:
                raise RuntimeError("Disposable worker exited during startup.")
            try:
                return client.call("worker/status", {}, timeout=.5)
            except (RuntimeError, OSError):
                return None

        def dispatch(**args):
            result = client.call("tools/call", {"name": "concile_app_dispatch", "arguments": args}, timeout=20)
            if result.get("isError"):
                raise RuntimeError("Disposable worker rejected " + args["action"])
            return result["structuredContent"]

        try:
            wait_until(socket.exists, 8, "provider socket")
            provider.connect()
            account = provider._request("account/read", {}).get("account")
            if not account or not account.get("type"):
                raise RuntimeError("Codex daemon has no authenticated account.")
            worker = start_worker()
            initial_boot = wait_until(ready, 15, "first worker")["boot_id"]
            room = dispatch(action="create_room", workspace=str(workspace), seat_configs=[
                {"handle":"codex", "provider":"codex", "enabled":True, "access_mode":"full-access", "model":model, "effort":"low"}
            ])["room"]["room_id"]
            objective = ("For this isolated acceptance test compute 23 + 19 and answer with the result. "
                         "Mark this goal complete using the native goal tool. No shell, file or network tools.")
            if exercise_input:
                objective = ("Call request_user_input with one multiple-choice question asking which test colour to "
                             "use, offering Blue and Green. Wait for that answer, report the chosen colour, "
                             "and mark this synthetic goal complete. Use no shell, files, or other external tools.")
                if multi_turn:
                    objective = ("This acceptance test has two milestones. In the first native turn reply "
                                 "'checkpoint reached' and leave the goal active. In the next native turn: " + objective)
            sent = dispatch(action="send", room_id=room, prompt="@codex /goal " + objective, client_request_id="live-codex-reconnect")
            run_id = sent["run_id"]
            db = sqlite3.connect(f"file:{data/'concile.db'}?mode=ro", uri=True, timeout=5)
            db.row_factory = sqlite3.Row

            def recorded_turn():
                row = db.execute("SELECT * FROM goal_attempts WHERE run_id=?", (run_id,)).fetchone()
                if row and row["external_turn_id"]:
                    return row
                if row and row["status"] in ("interrupted", "failed", "outcome_unknown", "completed"):
                    raise RuntimeError("Original attempt ended before a native turn was recorded: " + row["status"])
                return None
            attempt = wait_until(recorded_turn, 30, "original turn journal")
            thread, turn, gid, aid = (attempt[k] for k in ("external_thread_id", "external_turn_id", "goal_id", "attempt_id"))
            if not json.loads(attempt["external_effects_json"]).get("codex_daemon"):
                raise RuntimeError("Original attempt has no persisted daemon identity.")
            worker.kill()
            worker.wait(5)
            worker = start_worker()
            restarted = wait_until(ready, 30, "replacement worker")
            if initial_boot == restarted["boot_id"]:
                raise RuntimeError("Worker boot identity did not change.")
            def recovered_goal():
                row = db.execute("SELECT * FROM goals WHERE goal_id=?", (gid,)).fetchone()
                evidence = json.loads(row["last_reconcile_json"] or "{}")
                if row["status"] == "needs_reconcile":
                    history = provider.read_thread(thread)["thread"].get("turns") or []
                    def relationship(t):
                        if t.get("id") == turn:
                            return "original"
                        return "original_root" if t.get("rootTurnId") == turn else "different_or_absent_root"
                    known_reasons = ("An independent Codex turn followed", "Recorded Codex goal is unavailable",
                                     "Codex daemon changed", "The observed daemon turn", "Budget", "expired",
                                     "Unrecognized Codex turn", "Conflicting active", "provider reported")
                    reason = str(evidence.get("reason") or "")
                    category = next((r for r in known_reasons if r.lower() in reason.lower()), "unclassified")
                    print(json.dumps({"result":"needs_reconcile", "stage":evidence.get("stage"),
                                      "reason_class":category, "native_turns":[
                                          {"status":t.get("status"), "binding":relationship(t)} for t in history
                                      ], "native_goal_status":(provider.get_goal(thread).get("goal") or {}).get("status")}))
                    raise RuntimeError("Replacement worker requires reconciliation.")
                return row if evidence.get("stage") == 2 else None
            wait_until(recovered_goal, 15, "reattach evidence")

            answered = set()
            def terminal():
                if exercise_input:
                    pending = db.execute("SELECT interaction_id, payload_json FROM pending_interactions WHERE goal_id=? "
                                         "AND status='pending' AND kind='user_input'", (gid,)).fetchall()
                    for item in pending:
                        iid = item["interaction_id"]
                        payload = json.loads(item["payload_json"])
                        if iid in answered or payload.get("method") != "item/tool/requestUserInput":
                            continue
                        questions = (payload.get("params") or {}).get("questions") or []
                        if len(questions) != 1:
                            raise RuntimeError("Expected one synthetic colour question.")
                        question = questions[0]
                        blue = next((o["label"] for o in question.get("options", [])
                                     if o.get("label", "").lower().startswith("blue")), None)
                        if not blue:
                            raise RuntimeError("Expected an explicit Blue option.")
                        dispatch(action="resolve_interaction", room_id=room, interaction_id=iid,
                                 decision="submit", answers={question["id"]:blue})
                        answered.add(iid)
                row = recovered_goal()
                return row if row and row["status"] in ("completed", "budget_limited", "cancelled", "failed", "blocked", "paused") else None
            final = wait_until(terminal, 100, "observed native goal completion")
            receipt = dispatch(action="request_status", room_id=room, client_request_id="live-codex-reconnect")
            after = db.execute("SELECT * FROM goal_attempts WHERE goal_id=?", (gid,)).fetchall()
            provider_snapshot = provider.read_thread(thread)["thread"]
            turns = provider_snapshot["turns"]
            native_goal = provider.get_goal(thread)["goal"]
            original = next((item for item in turns if item["id"] == turn), {})
            native_root = original.get("rootTurnId") or turn
            report = {
                "cli": subprocess.check_output([binary, "--version"], text=True).strip(),
                "model": model,
                "authenticated": True,
                "worker_boot_changed": True,
                "reattached_stage": 2,
                "one_attempt": len(after) == 1 and after[0]["attempt_id"] == aid,
                "same_turn": bool(original) and after[0]["external_turn_id"] == turn,
                "same_thread": provider_snapshot["id"] == thread and after[0]["external_thread_id"] == thread,
                "same_run": receipt["run_id"] == run_id,
                "only_original_root": all(item["id"] == turn or item.get("rootTurnId") == native_root for item in turns),
                "goal_status": final["status"],
                "attempt_status": after[0]["status"],
                "run_status": receipt["run"]["status"],
                "native_goal_status": native_goal["status"],
                "provider_turn_count": len(turns),
                "post_restart_questions_answered": len(answered),
                "goal_tokens": native_goal.get("tokensUsed"),
            }
            if not (report["same_run"] and report["one_attempt"] and report["same_turn"] and report["same_thread"]
                    and report["only_original_root"] and report["native_goal_status"] in ("completed", "complete")
                    and report["goal_status"] == report["run_status"] == report["attempt_status"] == "completed"):
                raise RuntimeError("Recovery assertions failed.")
            if exercise_input and not answered:
                raise RuntimeError("No new native question was observed and answered after restart.")
            provider._request("thread/archive", {"threadId": thread}, timeout=10)
            archived = True
            report["test_thread_archived"] = True
            print(json.dumps(report, sort_keys=True))
        finally:
            terminate(worker)
            if db is not None:
                if not thread:
                    row = db.execute("SELECT external_thread_id FROM goal_attempts LIMIT 1").fetchone()
                    thread = row[0] if row else ""
                db.close()
            if thread and not archived:
                try:
                    provider._request("thread/archive", {"threadId":thread}, timeout=5)
                except RuntimeError:
                    pass
            provider.close()
            terminate(daemon)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", default="gpt-6.2-sol")
    parser.add_argument("--exercise-input", action="store_true", help="Exercise a new native question after worker restart.")
    parser.add_argument("--multi-turn", action="store_true", help="Ask for two native turns in the input probe.")
    args = parser.parse_args()
    try:
        run(args.model, args.exercise_input or args.multi_turn, args.multi_turn)
    except CodexRpcRejectedError as exc:
        raise SystemExit(f"Codex rejected {exc.method} (RPC {exc.code}).") from None
