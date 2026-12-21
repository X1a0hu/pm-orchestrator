"""Exercise member help and downstream verification on a local-only batch."""

import pytest

from pm_orchestrator import models as m
from pm_orchestrator.cli import DemoRunner
from pm_orchestrator.orchestrator import create_orchestrator


@pytest.fixture
def team(tmp_path):
    pm = create_orchestrator(tmp_path, harness_config=m.ProjectHarnessConfig(default_backend="codex"))
    pm.runner = DemoRunner("contract", pm.workspace, pm.policy)
    pm.store.create_project("p", "test", pm.workspace.compute_snapshot())
    brief = pm.runner.run_pm_intake(project_id="p", user_request="test", available_roles=[], workspace_files=[])
    spec = pm.runner.run_pm_synthesize_spec(brief=brief, proposals=[])
    spec.status = m.SpecStatus.LOCKED
    for member, name in zip(brief.selected_members, ("dev-engine", "dev-service", "qa-integration")):
        member.instance_id = name
    pm.store.save_brief(brief)
    pm.store.save_spec(spec)
    pm._create_orders(brief, spec, brief.selected_members)
    return pm, spec


def ask(pm, spec, source, target=None, *, capability="custom", blocking=True):
    req = m.HelpRequest(request_id="ask", from_instance_id=source.instance_id,
                        work_order_id=source.order_id, suggested_role_id=target,
                        discovered_dependency="Need test coverage", needed_capability=capability,
                        blocks_current_order=blocking)
    pm._support(spec, source, target or "", req.discovered_dependency,
                review=False, blocking=blocking, request=req)


@pytest.mark.parametrize("target,capability", [
    ("qa-integration", "verification"),
    ("qa-integration", "independent_verification"),
    ("qa", "independent_verification"),
    (None, "请由 qa-integration 独立复测并归档证据"),
    (None, "integration_testing"),
])
def test_downstream_qa_receives_request_without_backward_dependency(team, target, capability):
    pm, spec = team
    source, _, qa = pm._active_orders("p")
    source.status = m.WorkOrderStatus.AWAITING_REVIEW
    pm.store.save_work_order(source)
    ask(pm, spec, source, target, capability=capability, blocking=capability != "independent_verification")
    updated, _, verifier = pm._active_orders("p")
    assert verifier.order_id == qa.order_id
    assert verifier.dependencies == qa.dependencies
    assert verifier.allowed_tools == qa.allowed_tools
    assert updated.status == m.WorkOrderStatus.AWAITING_REVIEW and not updated.dependencies
    note, = verifier.rework_feedback
    assert source.instance_id in note and source.order_id in note and source.criteria_ids[0] in note
    routed = next(e for e in pm.store.list_events("p") if e.event_type == "help.routed")
    assert routed.payload["target_order_id"] == verifier.order_id
    assert routed.payload["request_id"] == "ask" and not routed.payload["review"]
    assert routed.payload["verification"]


@pytest.mark.parametrize("target", ["qa-missing", "dev-service"])
@pytest.mark.parametrize("blocking", [True, False])
def test_named_verification_never_falls_back_to_another_recipient(team, target, blocking):
    pm, spec = team
    source, _, qa = pm._active_orders("p")
    source.status = m.WorkOrderStatus.AWAITING_REVIEW
    pm.store.save_work_order(source)
    ask(pm, spec, source, target, capability="independent_verification", blocking=blocking)
    item, = pm.store.list_help_exchanges("p")
    assert item.status == "blocked" and not item.target_order_id
    assert item.request.suggested_role_id == target and "指定" in item.reason
    assert not pm.store.get_work_order(qa.order_id).rework_feedback
    assert not any(e.event_type == "help.routed" for e in pm.store.list_events("p"))
    assert source.status == (m.WorkOrderStatus.BLOCKED if blocking else m.WorkOrderStatus.AWAITING_REVIEW)


@pytest.mark.parametrize("capability", ["integration_testing", "regression_testing", "qa", "独立验证",
                                         "qa-integration", "请由 qa-integration 独立复测并归档证据"])
def test_capability_cannot_override_an_explicit_missing_recipient(team, capability):
    pm, spec = team
    source, _, qa = pm._active_orders("p")
    source.status = m.WorkOrderStatus.AWAITING_REVIEW
    pm.store.save_work_order(source)
    ask(pm, spec, source, "qa-specific", capability=capability)
    item, = pm.store.list_help_exchanges("p")
    assert source.status == m.WorkOrderStatus.BLOCKED
    assert item.status == "blocked" and not item.target_order_id and item.request.suggested_role_id == "qa-specific"
    assert not pm.store.get_work_order(qa.order_id).rework_feedback
    assert not any(e.event_type == "help.routed" for e in pm.store.list_events("p"))


def test_same_role_different_instance_reuses_actual_order_and_prevents_cycle(team):
    pm, spec = team
    engine, service, _ = pm._active_orders("p")
    engine.status = m.WorkOrderStatus.AWAITING_REVIEW
    ask(pm, spec, engine, "dev-service")
    engine, service, _ = pm._active_orders("p")
    assert engine.status == m.WorkOrderStatus.PENDING
    assert engine.dependencies == [service.order_id]
    assert engine.instance_id in service.rework_feedback[0]
    ask(pm, spec, service, "dev-engine")
    assert service.status == m.WorkOrderStatus.BLOCKED
    assert "循环支援" in service.blocked_reason
    assert not service.dependencies


def test_duplicate_requests_wait_once_and_unresolved_repeat_is_bounded(team):
    pm, spec = team
    engine, service, _ = pm._active_orders("p")
    for _ in range(2):
        ask(pm, spec, engine, "dev-service")
    assert engine.status == m.WorkOrderStatus.PENDING
    assert engine.dependencies == [service.order_id]
    service.status = m.WorkOrderStatus.AWAITING_REVIEW
    pm.store.save_work_order(service)
    engine.status = m.WorkOrderStatus.AWAITING_REVIEW
    ask(pm, spec, engine, "dev-service")
    assert engine.status == m.WorkOrderStatus.BLOCKED
    assert "依赖仍未解决" in engine.blocked_reason


def test_optional_qa_self_handoff_does_not_create_new_orders(team):
    pm, spec = team
    _, _, qa = pm._active_orders("p")
    qa.status = m.WorkOrderStatus.AWAITING_REVIEW
    ask(pm, spec, qa, "qa", capability="independent_verification", blocking=False)
    assert qa.status == m.WorkOrderStatus.AWAITING_REVIEW
    assert len(pm._active_orders("p")) == 3


@pytest.mark.parametrize("blocking", [False, True])
def test_unknown_free_text_is_never_a_role_and_optional_help_is_nonblocking(team, blocking):
    pm, spec = team
    source = pm._active_orders("p")[0]
    source.status = m.WorkOrderStatus.AWAITING_REVIEW
    ask(pm, spec, source, "missing-role", capability="please invent a new environment", blocking=blocking)
    assert source.status == (m.WorkOrderStatus.BLOCKED if blocking else m.WorkOrderStatus.AWAITING_REVIEW)
    assert "please invent" not in source.blocked_reason
    assert len(pm._active_orders("p")) == 3
    assert any(e.event_type == "help.unresolved" for e in pm.store.list_events("p"))


def test_execute_routes_optional_qa_handoff_without_dropping_delivery(team, monkeypatch):
    pm, spec = team
    source = pm._active_orders("p")[0]

    def deliver(**kwargs):
        req = m.HelpRequest(request_id="ask", from_instance_id=source.instance_id, work_order_id=source.order_id,
                            suggested_role_id="qa", needed_capability="independent_verification",
                            discovered_dependency="Verify candidate", blocks_current_order=False)
        return m.Deliverable(order_id=source.order_id, instance_id=source.instance_id, role_id=source.role_id,
                             spec_version=spec.version, base_snapshot=source.base_snapshot,
                             result_snapshot=source.base_snapshot, summary="Done", help_requests=[req]), []

    monkeypatch.setattr(pm.runner, "run_member_execution", deliver)
    assert pm._execute(spec, source)
    source, _, qa = pm._active_orders("p")
    assert source.status == m.WorkOrderStatus.AWAITING_REVIEW
    assert len(pm.store.list_deliverables("p")) == 1
    assert qa.rework_feedback and source.instance_id in qa.rework_feedback[0]
