"""Replicate the frozen H2 trial, or audit every archived response without a provider."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import live_h2_eval as original

ROOT = original.ROOT
sys.path.insert(0, str(ROOT))
from concile.redaction import redact_text

FIRST = ROOT / "docs/evidence/h2-live-2026-11-28.json"
PINS = {
    "docs/evidence/h2-live-protocol.json": "4e952fbcf611c1989f114d72ae03654c4f6f0f3e99bcb9ba785501d5fa8fb49c",
    "scripts/live_h2_eval.py": "5e66adc44be752e9c782efff7bd3a883d4a2fc9371ec543195d9310816ec2af0",
    "scripts/live_h2_pi_budget.ts": "7023ed0ec908ed8b632980bbb6027d4e5f583c116dfca787085c379a9132464e",
    "docs/evidence/h2-live-2026-11-28.json": "f196ba642d38aa4f56640104df31559dc5661810ef4fe6b9c235a6744e2b8d66",
}
CASES = {case["id"]: case for case in original.SPEC["cases"]}
ORDER = [(case, arm) for case, *arms in original.SPEC["order"] for arm in arms]


def digest(data):
    return hashlib.sha256(data).hexdigest()


def check_pins():
    for name, wanted in PINS.items():
        if digest((ROOT / name).read_bytes()) != wanted:
            raise ValueError("Frozen H2 input changed: " + name)


def redact_answer(raw):
    text = redact_text(raw)
    text = re.sub(r"(?:https?|wss?)://[^\s<>()\"']+", "[endpoint]", text, flags=re.I)
    text = re.sub(r"(?<!\w)/(?:private/)?(?:var/folders|Users|home|tmp)/[^\s<>()\"']+", "[local-path]", text)
    text = re.sub(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b", "[email]", text)
    text = re.sub(r"\b[\w.-]+\.(?:ts\.net|internal|local)\b", "[host]", text, flags=re.I)
    text = re.sub(r"\b(?:\d{1,3}\.){3}\d{1,3}\b", "[address]", text)
    text = re.sub(r"\b[\da-f]{8}(?:-[\da-f]{4}){3}-[\da-f]{12}\b", "[id]", text, flags=re.I)
    text = re.sub(r"\b(?:room|goal|run|wf|session|thread)_[a-z\d]{8,}\b", "[id]", text, flags=re.I)
    return text


def capture(db, case):
    # Open read-only after the actual worker and its SQLite log have closed.
    with sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True) as conn:
        rows = conn.execute("SELECT author_seat,content FROM events WHERE kind IN ('proposal','critique') "
                            "AND author_seat IN ('alpha','beta','judge') ORDER BY seq").fetchall()
    replies = []
    for seat, raw in rows:
        answer = redact_answer(raw)
        if original.grade(case, [(seat, raw)]) != original.grade(case, [(seat, answer)]):
            raise ValueError("Redaction changed the witness set for an answer.")
        replies.append({"seat": seat, "text": answer, "sha256": digest(answer.encode()),
                        "redacted": answer != raw})
    return replies


def replay(report):
    """Check completeness, content integrity, budgets, registered witnesses, scores and decision."""
    if report["frozen_inputs"] != PINS:
        raise ValueError("Wrong frozen inputs.")
    arms = report["arms"]
    if [(x["case"], x["arm"]) for x in arms] != ORDER:
        raise ValueError("Wrong or incomplete paired cases.")
    scores = {}
    invalid_arms = []
    for arm in arms:
        replies = arm["answers"]
        if sorted(m["seat"] for m in replies) != sorted(original.SEATS):
            raise ValueError("Expected a complete answer from each seat.")
        for m in replies:
            text = m["text"]
            if not text or m["sha256"] != digest(text.encode()) or text != redact_answer(text):
                raise ValueError("Answer integrity or redaction check failed.")
        if len(arm["calls"]) != original.SPEC["calls_per_arm_case"]:
            raise ValueError("Incomplete model calls.")
        for call in arm["calls"]:
            if (call["status"] != "observed" or not 0 < call["prompt"] < original.SPEC["input_limit_per_call"]
                    or not 0 < call["output"] <= original.SPEC["output_limit_per_call"]):
                raise ValueError("Missing or invalid bounded model usage.")
        answers = [(msg["seat"], msg["text"]) for msg in replies]
        verified = original.grade(CASES[arm["case"]], answers)
        score = len({w["candidate"] for w in verified})
        expected_valid = (not arm.get("error_type") and arm["workspace_inputs_verified"] and arm["distinct_sessions"] == 3
                          and all(arm["observed_while_running"]) and sorted(arm["responding_seats"]) == sorted(original.SEATS)
                          and all(status == "completed" for status in arm["statuses"])
                          and (arm["arm"] == "discuss" or (arm.get("workflow_status") in ("completed", "rejected")
                                    and arm.get("verifier_verdict") in ("approved", "rejected")
                                    and arm.get("completed_builders") == ["alpha", "beta"])))
        # A timeout in the frozen driver returns before it calls its grader. In
        # that case the complete SQLite output remains independently scoreable.
        original_witnesses = arm.get("witnesses")
        if original_witnesses is None and not arm.get("error_type"):
            raise ValueError("Original arm lacks witnesses without a recorded failure.")
        if (expected_valid != arm["valid"] or (score if expected_valid else None) != arm["score"]
                or (original_witnesses is not None and verified != original_witnesses)):
            raise ValueError("Archived answers disagree with the original grader result.")
        if not arm["valid"]:
            invalid_arms.append({"case": arm["case"], "arm": arm["arm"], "statuses": arm["statuses"],
                                 "workflow_status": arm.get("workflow_status"), "error_type": arm.get("error_type")})
        scores[(arm["case"], arm["arm"])] = score
    differences = [scores[k, "bridge"] - scores[k, "discuss"] for k in CASES]
    decision = sum(differences) > 0 and sum(x > 0 for x in differences) >= 2
    return {"answer_count": sum(len(x["answers"]) for x in arms),
            "distinct_defects_by_arm": {arm: sum(scores[k, arm] for k in CASES) for arm in ("discuss","bridge")},
            "regraded_cells": [{"case": k, "discuss": scores[k, "discuss"], "bridge": scores[k, "bridge"]} for k in CASES],
            "paired_differences_from_full_answers": differences,
            "invalid_arms_under_original_driver": invalid_arms,
            "h2_supported_on_suite": None if invalid_arms else decision}


def write_result(path, report):
    part = path.with_suffix(path.suffix + ".partial")
    part.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n")
    part.replace(path)


def run(path):
    from live_restart_pi_hermes import hermes_sdk_runtime
    runtime = json.loads(subprocess.check_output(["hermes", "--print-runtime-command"], text=True, timeout=10))[0]
    if Path(sys.executable).resolve() != Path(runtime).resolve():
        os.execv(runtime, [runtime, str(Path(__file__).resolve()), *sys.argv[1:]])
    hermes_sdk_runtime()
    if path.exists():
        raise SystemExit("Use a fresh output file for a new trial.")
    report = {"frozen_inputs": PINS, "report_type": "independent_replication", "model": original.MODEL,
              "utc_start": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
              "pi_version": subprocess.check_output(["pi","--version"],text=True).strip(),
              "archived_content": "Complete user-visible answer events supplied to the grader; transport metadata excluded.",
              "design_change": "Additional post-run archiving only; same live task, seed, model, prompts, caps, worktrees and grading.",
              "arms": []}
    with tempfile.TemporaryDirectory(prefix="concile-h2-replica-") as tmp:
        for case, arm in ORDER:
            root = Path(tmp) / case / arm
            result = original.run_arm(CASES[case], arm, root)
            result["answers"] = capture(root / "db/concile.db", CASES[case])
            report["arms"].append(result)
            write_result(path, report)
            print(case, arm, result["score"], len(result["answers"]), result.get("workflow_status"), flush=True)
    report["replay"] = replay(report)
    write_result(path, report)
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--audit", type=Path, help="Offline replay of the complete redacted answer archive")
    action.add_argument("--output", type=Path, help="Execute the live protocol once and persist all six arms")
    args = parser.parse_args()
    check_pins()
    if args.audit:
        report = json.loads(args.audit.read_text())
        current = replay(report)
        if current != report["replay"]:
            raise ValueError("Published decision differs from independent replay.")
        print(json.dumps(current, ensure_ascii=False))
        return 0
    return run(args.output.resolve())


if __name__ == "__main__":
    raise SystemExit(main())
