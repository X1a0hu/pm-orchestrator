"""Reinspection can resolve missing attachments, never contrary or unrelated findings."""

import pytest

from pm_orchestrator import models as m
from pm_orchestrator.orchestrator import _reassessed_qa_batches


@pytest.mark.parametrize("case", [
    "complete", "not_fresh", "different_agent", "different_snapshot", "changed_criterion",
    "negative", "not_all", "still_blocked", "command_failure", "individual", "not_referenced",
])
def test_same_snapshot_reinspection(case):
    ids = ["A", "B", "C"]
    qa = m.WorkOrder(project_id="p", order_id="q", instance_id="q", role_id="qa",
                     phase="verification", status="awaiting_review", title="Review", goal="Read",
                     base_snapshot="s", spec_version=1, criteria_ids=ids)
    previous = m.ReviewReport(
        project_id="p", review_id="r", spec_version=1, snapshot_hash="s", verdict="blocked", summary="missing",
        criteria_statuses=[m.CriterionStatus(criterion_id=k, status="unverified", evidence_ids=["old"])
                           for k in ids],
        rework_instructions=[m.ReworkInstruction(order_id="q", instance_id="q", reason="attachments",
                                                 required_changes=["verify"], evidence_ids=["old"])],
    )
    report = previous.model_copy(deep=True)
    report.verdict = m.AuditVerdict.ACCEPTED
    report.rework_instructions = []
    for status in report.criteria_statuses:
        status.status = "verified"
    old = m.VerificationEvidence(
        project_id="p", evidence_id="old", spec_version=1, snapshot_hash="s", artifact_version="s",
        produced_by="q", role_id="qa", check_kind="static_inspection", summary="missing", passed=False,
        criteria_ids=ids[:2], criterion_fingerprints={"A": "a", "B": "b"})
    new = old.model_copy(deep=True, update={"passed": True, "evidence_id": "new", "criteria_ids": ids})
    new.criterion_fingerprints["C"] = "c"
    before = {"old"}
    if case == "not_fresh":
        before.add("new")
    elif case == "different_agent":
        new.produced_by = "q2"
    elif case == "different_snapshot":
        new.snapshot_hash = "other"
    elif case == "changed_criterion":
        new.criterion_fingerprints["A"] = "changed"
    elif case == "negative":
        previous.criteria_statuses[0].status = "failed"
    elif case == "not_all":
        new.criteria_ids = ids[:2]
    elif case == "still_blocked":
        report.verdict = m.AuditVerdict.BLOCKED
    elif case == "command_failure":
        old.check_kind = "command_verification"
    elif case == "individual":
        old.criteria_ids = ["A"]
    elif case == "not_referenced":
        previous.rework_instructions[0].evidence_ids = []
    result = _reassessed_qa_batches(previous, report, [old, new], qa, {"old"}, before)
    assert result == ({"old"} if case == "complete" else set())
    assert not old.stale and not old.passed
