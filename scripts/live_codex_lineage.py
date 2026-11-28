"""Opt-in authenticated check of an explicitly linked native child and its recovered input request."""

import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading

from live_codex_reattach import terminate, wait_until
from concile.codex_adapter import CodexAdapter, CodexAppServerClient


def run():
    binary = shutil.which("codex")
    if not binary:
        raise RuntimeError("Codex CLI is unavailable.")
    model = "gpt-6.2-sol"
    objective = "Perform this synthetic colour test and mark the native goal complete after receiving the requested colour."
    with tempfile.TemporaryDirectory(prefix="concile-lineage-", dir="/tmp") as tmp:
        endpoint = Path(tmp) / "daemon.sock"
        daemon = subprocess.Popen(
            [binary, "--enable", "default_mode_request_user_input", "app-server", "--listen", f"unix://{endpoint}"],
            cwd=tmp, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        producer = CodexAppServerClient(daemon_socket=endpoint)
        observer = CodexAdapter(daemon_socket=endpoint)
        thread_id = ""
        try:
            wait_until(endpoint.exists, 8, "socket")
            producer.connect()
            if not producer._request("account/read", {}).get("account"):
                raise RuntimeError("Codex daemon has no authenticated account.")
            started = producer._request("thread/start", {
                "cwd": tmp, "sandbox": "read-only", "approvalPolicy": "never", "ephemeral": False, "model": model,
            })
            thread_id = started["thread"]["id"]
            producer.set_goal(thread_id, objective=objective, status="active")
            paused = producer.set_goal(thread_id, status="paused")["goal"]

            def start_turn(prompt, **lineage):
                result = producer._request("turn/start", {
                    "threadId": thread_id, "input": [{"type": "text", "text": prompt}], "effort": "low", **lineage,
                })
                return result["turn"]["id"]

            first = start_turn("Reply only with the word FIRST. Use no tools.")

            def root_completed():
                turns = producer.read_thread(thread_id)["thread"].get("turns") or []
                return any(t["id"] == first and t["status"] == "completed" for t in turns)

            wait_until(root_completed, 45, "first completion")
            second = start_turn(
                "For this synthetic colour test call request_user_input and ask me to choose Blue or Green. "
                "Once I choose, report it and mark the goal complete. Use no shell or file tools.",
                rootTurnId=first, parentTurnId=first,
            )
            producer.set_goal(thread_id, status="active")
            producer.close()
            answered = threading.Event()

            def answer(request):
                if request["method"] == "item/tool/requestUserInput":
                    questions = request["params"]["questions"]
                    if len(questions) == 1:
                        choice = next((o["label"] for o in questions[0].get("options", [])
                                       if o["label"].lower().startswith("blue")), None)
                        if choice:
                            answered.set()
                            return {"decision": "submit", "answers": {questions[0]["id"]: {"answers": [choice]}}}
                return {"decision": "deny"}

            identity = {"daemon_identity": observer.daemon_identity(), "objective": objective,
                        "goal_created_at": paused["createdAt"]}
            attached = observer.attach_turn(thread_id, first, on_server_request=answer, **identity)
            if attached != second:
                raise RuntimeError("Observer did not attach the expected child.")

            def child_completed():
                snapshot = observer.observe_attached_turn(thread_id, first, **identity)
                if snapshot["goal_status"] in ("complete", "completed") and snapshot["turn_status"] == "completed":
                    return snapshot

            snapshot = wait_until(child_completed, 60, "completed native child")
            history = observer.read_thread(thread_id)["thread"]["turns"]
            if not (len(history) == 2 and history[1]["id"] == second and history[1]["rootTurnId"] == first
                    and answered.is_set()):
                raise RuntimeError("Native child lineage or its answered question was unproven.")
            observer.detach_turn(thread_id)
            observer._client._request("thread/archive", {"threadId": thread_id}, timeout=10)
            thread_id = ""
            print(json.dumps({
                "cli": subprocess.check_output([binary, "--version"], text=True).strip(), "model": model,
                "authenticated": True, "native_turns": len(history), "bound_child_attached": True,
                "native_child_root_matches_original": True, "new_native_question_answered": True,
                "native_goal_status": snapshot["goal_status"], "observed_turn_status": snapshot["turn_status"],
                "goal_tokens": snapshot["goal_tokens"], "proof_scope": "native adapter and explicitly linked turns",
                "test_thread_archived": True,
            }, sort_keys=True))
        finally:
            if thread_id:
                try:
                    producer.connect()
                    producer._request("thread/archive", {"threadId": thread_id}, timeout=5)
                except (OSError, RuntimeError):
                    pass
            producer.close()
            observer.close()
            terminate(daemon)


if __name__ == "__main__":
    run()
