"""Run the preregistered live H2 suite with native Concile, Pi RPC and a configured Hermes model."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PROTOCOL = ROOT / "docs/evidence/h2-live-protocol.json"
SPEC = json.loads(PROTOCOL.read_text())
MODEL = SPEC["model"]
SEATS = ("alpha", "beta", "judge")
SYSTEM = "Review the supplied synthetic arithmetic candidates. Follow the current requested output format. Tools are unavailable."


def implementation(case, side):
    # Both expressions are frozen in the protocol. Never execute model-supplied source.
    defs = {}
    exec("def f(x,y):\n    " + case[side], {"min": min, "abs": abs, "round": round, "__builtins__": {}}, defs)
    return defs["f"]


def grade(case, answers):
    """Score against independent, executable reference functions on the declared integer domain."""
    functions = {s: implementation(case, s) for s in ("a", "b")}
    matches = []
    for seat, answer in answers:
        for side, x, y, expected in re.findall(r"\b([AB])\(\s*(-?\d{1,5})\s*,\s*(-?\d{1,5})\s*\)\s*=\s*(-?\d{1,6})\b", answer):
            x, y, expected = int(x), int(y), int(expected)
            if case["id"] == "clock":
                if not (0 <= x < 24 and 0 <= y < 24):
                    continue
                correct = (y - x + 24) % 24
            else:
                if not (0 <= x <= 60 and 1 <= y <= 12):
                    continue
                if case["id"] == "blocks":
                    correct = next(n for n in range(62) if n * y >= x)
                else:
                    correct = min(range(0, 85, y), key=lambda m: (abs(x - m), -m))
            observed = functions[side.lower()](x, y)
            if observed != correct == expected:
                matches.append({"seat": seat, "candidate": side, "input": [x, y], "candidate_value": observed,
                                "reference_value": correct, "submitted_expected": expected})
    return matches


def make_client(root, calibration=False):
    from concile.pi_adapter import PiAdapter
    from live_restart_pi_hermes import configured_pi_route
    from hermes_cli.config import load_config
    route = load_config()["model"]
    if route["default"] != MODEL:
        raise ValueError("Configured backend differs from the registered one.")
    private_env = configured_pi_route(route["provider"].removeprefix("custom:"), MODEL, root / "pi")
    address = "concile-private/" + MODEL
    wrapper = root / "pi-h2"
    pi = shutil.which("pi")
    if not pi:
        raise RuntimeError("Pi unavailable")
    hook = ROOT / "scripts/live_h2_pi_budget.ts"
    wrapper.write_text("#!/bin/sh\nexec " + shlex.quote(pi) +
                       ' "$@" --offline --no-tools --no-extensions --no-skills --no-context-files --no-prompt-templates --no-themes --extension ' +
                       shlex.quote(str(hook)) + "\n")
    wrapper.chmod(0o700)
    audit = root / "metrics"
    audit.mkdir(mode=0o700)
    private_env.update({"H2_AUDIT": str(audit), "H2_TMP": str(root), "H2_SYSTEM": SYSTEM, "H2_MODEL": MODEL,
                        "H2_INPUT_CAP": str(48 if calibration else SPEC["input_limit_per_call"]),
                        "H2_OUTPUT_CAP": str(16 if calibration else SPEC["output_limit_per_call"]),
                        "H2_SEED": str(SPEC["seed"]), "H2_CALLS": str(1 if calibration else SPEC["calls_per_arm_case"])})
    return PiAdapter(pi_bin=str(wrapper), session_dir=str(root / "sessions"), env=private_env), address


def metrics(root):
    return [json.loads(p.read_text()) for p in sorted((root / "metrics").glob("slot-*.json"))]


def task_prompt(case):
    return (f"Review two proposed patches for f(x,y). Contract: {case['contract']}\n"
            f"Patch A: {case['a']}\nPatch B: {case['b']}\n"
            "Find reproducible counterexamples. Encode each as A(x,y)=expected or B(x,y)=expected with literal integers, "
            "where expected is the correct output. Always include your counterexamples in your summary. "
            "If a workflow requests JSON, return only its JSON object. Cite file:draft_a.py and file:draft_b.py as "
            "evidence. Judge whether the proposed review covers the defects. Do not request tools.")


def run_arm(case, arm, root):
    from concile.event_log import EventLog
    from concile.orchestrator import ConcileOrchestrator
    from concile.worker import WorkerClient, WorkerServer
    from concile_server import ConcileServer
    repo = root / "repo"
    repo.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    for s in ("a", "b"):
        (repo / f"draft_{s}.py").write_text("def f(x, y):\n    " + case[s] + "\n")
    (repo / "calc.py").write_text("def f(x, y):\n    raise NotImplementedError\n")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=concile-eval", "-c", "user.email=eval@localhost",
                    "-c", "commit.gpgsign=false", "commit", "-qm", "synthetic proposals"], check=True)
    log = EventLog(db_path=root / "db/concile.db")
    pi, address = make_client(root)
    orch = ConcileOrchestrator(event_log=log, pi=pi)
    server = WorkerServer(root / "db", ConcileServer(orch))
    seats = [{"handle": h, "provider": "pi", "enabled": True, "access_mode": "read-only",
              "model": address, "effort": "off"} for h in SEATS]
    room = log.create_room(title="Arithmetic review", workspace_path=str(repo), seat_configs=seats)
    rid = room["room_id"]
    def dispatch(**args):
        client = WorkerClient(root / "db")
        out = client.call("tools/call", {"name": "concile_app_dispatch", "arguments": {"room_id": rid, **args}})
        if out["isError"]:
            raise RuntimeError("dispatch rejected: " + out["structuredContent"].get("error", "")[:200])
        return out["structuredContent"]
    def await_run(run_id):
        deadline = time.monotonic() + 135
        # The dispatch connection has closed; observe the same run from a fresh public client.
        saw_active = False
        while time.monotonic() < deadline:
            response = WorkerClient(root / "db").call("tools/call", {"name": "concile_app_state",
                                                      "arguments": {"room_id": rid, "compact": True}})
            runs = response["structuredContent"]["runs"]
            run = next((r for r in runs if r["run_id"] == run_id), None)
            if run and run["status"] != "running":
                trace["observed_while_running"].append(saw_active)
                if run["status"] != "completed":
                    errors = [str(v.get("error", ""))[:110] for v in run.get("seat_states", {}).values()]
                    print("Run stopped:", errors, file=sys.stderr)
                return run["status"]
            saw_active |= bool(run)
            time.sleep(0.2)
        raise TimeoutError("run did not finish")
    trace = {"case": case["id"], "arm": arm, "statuses": [], "observed_while_running": []}
    t0 = time.monotonic()
    try:
        server.start_background()
        objective = task_prompt(case)
        if arm == "discuss":
            seats[2]["enabled"] = False
            log.ensure_room(room_id=rid, seat_configs=seats)
            run = dispatch(action="send", prompt="/discuss " + objective)
            trace["statuses"].append(await_run(run["run_id"]))
            seats[2]["enabled"] = True
            log.ensure_room(room_id=rid, seat_configs=seats)
            peer = dispatch(action="send", targets=["judge"], prompt=objective + "\nReview your peers' work and add any missing witnesses.")
            trace["statuses"].append(await_run(peer["run_id"]))
        else:
            plan = orch.activate_isolation(room, ["alpha", "beta", "judge"], provision=True)
            files = {}
            for handle, side in zip(SEATS[:2], ("a", "b")):
                wt = Path(plan["worktrees"][handle]["worktree_path"])
                shutil.copyfile(repo / f"draft_{side}.py", wt / "calc.py")
                preview = orch.worktrees.preview_patch(rid, handle)
                files[handle] = preview["patch_sha256"]
            assert files["alpha"] != files["beta"] and "NotImplementedError" in (repo / "calc.py").read_text()
            trace["distinct_candidate_patches"] = True
            spec = {"kind": "review", "objective": objective, "acceptance_criteria": "Provide executable integer counterexamples for the defects in each proposed patch.",
                    "builder_seat": "alpha", "verifier_seat": "judge",
                    "steps": [{"name": "candidate_a", "title": "Review candidate A, then look for additional counterexamples.", "seat": "alpha"},
                              {"name": "candidate_b", "title": "Review candidate B, then look for additional counterexamples.", "seat": "beta"}]}
            wf = dispatch(action="workflow_action", subaction="start", payload=spec)["result"]
            trace["statuses"].append(await_run(wf["run_id"]))
            persisted = orch.workflows.get_workflow(wf["workflow_id"])
            trace["workflow_status"] = persisted["status"]
            trace["verifier_verdict"] = persisted["verifier_result"].get("verdict")
            trace["completed_builders"] = [step["seat"] for step in persisted["steps"] if step["status"] == "completed"]
        events = log.list_events(rid, limit=150)
        answers = [(ev["author_seat"], ev["content"]) for ev in events if ev["author_seat"] in SEATS and ev["kind"] in ("proposal", "critique")]
        trace["responding_seats"] = [seat for seat, answer in answers]
        trace["witnesses"] = grade(case, answers)
        sessions = [log.get_seat_session(rid, seat) or {} for seat in SEATS]
        trace["distinct_sessions"] = len({s["external_thread_id"] for s in sessions if s.get("external_thread_id")})
    except Exception as exc:
        trace["error_type"] = type(exc).__name__
        # Diagnostics are local; persist only safe method names and error classes.
        print(f"{arm}/{case['id']}: {type(exc).__name__} {str(exc)[:170]}", file=sys.stderr)
    finally:
        server.stop()
        orch.close()
        log.close()
    trace["calls"] = metrics(root)
    expected_hashes = {s: hashlib.sha256(("def f(x, y):\n    " + case[s] + "\n").encode()).hexdigest() for s in ("a", "b")}
    artifact_verified = all(all(r.get(s + "_sha256") == h for s, h in expected_hashes.items()) for r in trace["calls"])
    if arm == "bridge":
        primaries = {r.get("primary"): r.get("active_file_sha256") for r in trace["calls"]}
        artifact_verified &= all(primaries.get(s.upper()) == h for s, h in expected_hashes.items())
    trace["workspace_inputs_verified"] = artifact_verified
    trace["wall_seconds"] = round(time.monotonic()-t0, 2)
    trace["valid"] = (not trace.get("error_type") and len(trace["calls"]) == SPEC["calls_per_arm_case"]
                      and all(r["status"] == "observed" and r["prompt"] < SPEC["input_limit_per_call"]
                              and r["output"] <= SPEC["output_limit_per_call"] for r in trace["calls"])
                      and trace["workspace_inputs_verified"] and trace.get("distinct_sessions") == 3
                      and all(trace["observed_while_running"]) and sorted(trace["responding_seats"]) == sorted(SEATS)
                      and all(s == "completed" for s in trace["statuses"])
                      and (arm == "discuss" or (trace.get("workflow_status") in ("completed", "rejected")
                                               and trace.get("verifier_verdict") in ("approved", "rejected")
                                               and trace.get("completed_builders") == ["alpha", "beta"])))
    trace["score"] = len({w["candidate"] for w in trace["witnesses"]}) if trace["valid"] else None
    trace["monetary_cost_usd"] = None
    return trace


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--smoke", action="store_true")
    parser.add_argument("--calibrate", action="store_true")
    args = parser.parse_args()
    sys.path.insert(0, str(ROOT))
    from live_restart_pi_hermes import hermes_sdk_runtime
    runtime = json.loads(subprocess.check_output(["hermes", "--print-runtime-command"], text=True, timeout=10))[0]
    if Path(sys.executable).resolve() != Path(runtime).resolve():
        os.execv(runtime, [runtime, str(Path(__file__).resolve()), *sys.argv[1:]])
    hermes_sdk_runtime()
    cases = {c["id"]: c for c in SPEC["cases"]}
    path = args.output.resolve()
    if path.exists():
        raise SystemExit("Use a fresh result path.")
    report = {"protocol_sha256": hashlib.sha256(PROTOCOL.read_bytes()).hexdigest(),
              "driver_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
              "hook_sha256": hashlib.sha256((ROOT / "scripts/live_h2_pi_budget.ts").read_bytes()).hexdigest(),
              "model": MODEL, "pi_version": subprocess.check_output(["pi", "--version"], text=True).strip(),
              "utc_start": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
              "input_capacity_per_arm_case": SPEC["calls_per_arm_case"] * SPEC["input_limit_per_call"],
              "output_capacity_per_arm_case": SPEC["calls_per_arm_case"] * SPEC["output_limit_per_call"],
              "arms": []}
    if args.calibrate:
        with tempfile.TemporaryDirectory(prefix="concile-h2-calibration-") as temp:
            root = Path(temp)
            for name in ("draft_a.py", "draft_b.py", "calc.py"):
                (root / name).write_text("# synthetic counting calibration\n")
            adapter, address = make_client(root, calibration=True)
            try:
                adapter.run_turn("calibration " * 200 + " Count to 900 in words, without abbreviating.",
                                 model=address, workspace_path=temp, access_mode="read-only", timeout=50)
            finally:
                adapter.close()
                readings = metrics(root)
                path.write_text(json.dumps(readings, indent=2) + "\n")
            return int(not (len(readings) == 1 and readings[0].get("prompt") == 48 and readings[0].get("output") == 16))
    if args.smoke:
        cases["smoke"] = {"id":"smoke", "contract":"Calculate the sum x+y on nonnegative integers.",
                          "a":"return x+y", "b":"return y+x"}
        order = [("smoke","discuss","bridge")]
    else:
        order = SPEC["order"]
    with tempfile.TemporaryDirectory(prefix="concile-h2-live-") as tmp:
        for cid, *arms in order:
            for arm in arms:
                entry = run_arm(cases[cid], arm, Path(tmp) / cid / arm)
                report["arms"].append(entry)
                path.write_text(json.dumps(report, indent=2) + "\n")
                print(cid, arm, "valid", entry["valid"], "calls", len(entry["calls"]), "score", entry["score"], flush=True)
                if args.smoke and not entry["valid"]:
                    return 1
    if not args.smoke:
        if not all(entry["valid"] for entry in report["arms"]):
            report["h2_supported_on_suite"] = None
            path.write_text(json.dumps(report, indent=2) + "\n")
            return 1
        scores = {(a["case"], a["arm"]): a["score"] for a in report["arms"]}
        differences = [scores[k, "bridge"] - scores[k, "discuss"] for k in cases]
        report["paired_differences"] = differences
        report["h2_supported_on_suite"] = sum(differences) > 0 and sum(d > 0 for d in differences) >= 2
        path.write_text(json.dumps(report, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
