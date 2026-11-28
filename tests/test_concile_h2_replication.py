"""Offline regression checks for the fully archived, scored native H2 replication."""
import copy
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import live_h2_replication as replication


@pytest.fixture
def trial():
    return json.loads((ROOT / "docs/evidence/h2-live-replication-2026-11-28.json").read_text())


def test_paired_replication_regrades_all_answers_without_credentials(trial):
    replication.check_pins()
    assert replication.replay(trial) == trial["replay"]
    assert trial["replay"]["answer_count"] == 18


def test_zero_score_is_supported_only_by_three_archived_replies(trial):
    changed = copy.deepcopy(trial)
    arm = changed["arms"][0]
    for message in arm["answers"]:
        message["text"] = "A(3,2)=2, and B(3,2)=2."
        message["sha256"] = replication.digest(message["text"].encode())
    arm["score"] = 0
    arm["witnesses"] = []
    replication.replay(changed)
    arm["answers"].pop()
    with pytest.raises(ValueError, match="each seat"):
        replication.replay(changed)


def test_answer_and_published_witness_tampering_are_detected(trial):
    changed = copy.deepcopy(trial)
    changed["arms"][0]["answers"][0]["text"] += " B(1,3)=1."
    with pytest.raises(ValueError, match="integrity"):
        replication.replay(changed)
    changed = copy.deepcopy(trial)
    arm = next(a for a in changed["arms"] if a["witnesses"])
    arm["witnesses"].pop()
    with pytest.raises(ValueError, match="grader"):
        replication.replay(changed)


def test_archive_redaction_preserves_arithmetic_and_removes_connection_metadata():
    answer = "At https://host.internal/test and /home/operator/private use A(4,2)=2; note person@example.com."
    assert replication.redact_answer(answer) == "At [endpoint] and [local-path] use A(4,2)=2; note [email]."
