"""Negative QA reports cover a batch, while PM evaluates each criterion."""

import pytest

from pm_orchestrator import models as m
from pm_orchestrator.cli import DemoRunner
from pm_orchestrator.orchestrator import PMOrchestrator
from pm_orchestrator.policy import PolicyEngine
from pm_orchestrator.registry import RoleRegistry
from pm_orchestrator.state import StateStore
from pm_orchestrator.workspace import WorkspaceManager


@pytest.fixture
def review(tmp_path, monkeypatch):
    workspace, policy = WorkspaceManager(tmp_path), PolicyEngine()
    runner = DemoRunner("contract", workspace, policy)
    with StateStore(":memory:") as store:
        pm = PMOrchestrator(RoleRegistry.load_default(), store, policy, workspace, runner)
        snapshot = workspace.compute_snapshot()
        store.create_project("p", "build", snapshot)
        brief = runner.run_pm_intake(project_id="p", user_request="build", available_roles=[], workspace_files=[])
        brief.acceptance_criteria.append(m.AcceptanceCriterion(id="AC2", description="browser", verifiable_by="qa"))
        spec = runner.run_pm_synthesize_spec(brief=brief, proposals=[])
        spec.status = m.SpecStatus.LOCKED
        store.save_brief(brief)
        store.save_spec(spec)
        pm._create_orders(brief, spec, brief.selected_members)
        orders = pm._active_orders("p")
        for order in orders:
            order.status = m.WorkOrderStatus.AWAITING_REVIEW
        group = m.VerificationEvidence(evidence_id="batch", project_id="p", produced_by="qa", role_id="qa",
            snapshot_hash=snapshot, artifact_version=snapshot, criteria_ids=["AC1", "AC2"], passed=False,
            summary="Regression failed, browser tests skipped")
        store.save_evidence(group)

        def run(statuses, **extra):
            for key, fields in extra.items():
                store.save_evidence(group.model_copy(update={"evidence_id": key, **fields}))
            report = m.ReviewReport(review_id="r", project_id="p", spec_version=spec.version,
                snapshot_hash=snapshot, summary="review", verdict="accepted", code_accepted=True,
                criteria_statuses=[m.CriterionStatus(criterion_id=cid, status=value, notes=note)
                                   for cid, value, note in statuses])
            monkeypatch.setattr(runner, "run_pm_review", lambda **kwargs: report)
            result = pm._review(brief, spec, orders)
            assert result.verdict == "blocked" and not result.code_accepted
            assert store.get_latest_review("p") == result
            return result.criteria_statuses, store.list_events("p")[-1].payload

        yield run


def test_failed_batch_keeps_pm_distinction_and_notes(review):
    (failure, missing), event = review([("AC1", "failed", "Regression failed"),
                                        ("AC2", "unverified", "Missing browser")])
    assert failure.status == "failed" and failure.notes == "Regression failed"
    assert failure.evidence_ids == ["batch"]
    assert missing.status == "unverified" and missing.notes == "Missing browser"
    assert event["failed"] == ["AC1"] and event["unverified"] == ["AC2"]


def test_failed_batch_cannot_verify_unmeasured_or_conflicting_criteria(review):
    (claimed, omitted), _ = review([("AC1", "verified", "All passed")],
                                   other=dict(passed=True, criteria_ids=["AC1"]))
    assert claimed.status == omitted.status == "unverified"
    assert "other" not in claimed.evidence_ids and "All passed" not in claimed.notes


@pytest.mark.parametrize("role", ["qa", "security"])
def test_specific_failure_overrides_group_and_other_checks(review, role):
    (failure, missing), _ = review([("AC1", "verified", ""), ("AC2", "unverified", "")],
                                   other=dict(passed=True, criteria_ids=["AC1"]),
                                   direct=dict(role_id=role, criteria_ids=["AC1"]))
    assert failure.status == "failed" and "direct" in failure.evidence_ids
    assert missing.status == "unverified"
