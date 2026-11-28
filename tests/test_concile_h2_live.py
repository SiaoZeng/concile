"""Check the live comparison's deterministic score without contacting any model."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from live_h2_eval import SPEC, grade


def test_h2_grader_checks_both_implementations_and_the_contract_domain():
    cases = {c["id"]: c for c in SPEC["cases"]}
    for name, witness in [("blocks", "A(4,2)=2 B(1,3)=1"), ("clock", "A(22,1)=3 B(3,3)=0"),
                          ("nearest", "A(5,2)=6 B(20,3)=21")]:
        outputs = grade(cases[name], [("alpha", witness), ("judge", witness)])
        assert {x["candidate"] for x in outputs} == {"A", "B"}
        assert len(outputs) == 4
        assert all(x["candidate_value"] != x["reference_value"] == x["submitted_expected"] for x in outputs)
    assert grade(cases["blocks"], [("alpha", "A(4,2)=3 B(1,0)=3 B(4,2)=2 A(61,3)=21")]) == []
