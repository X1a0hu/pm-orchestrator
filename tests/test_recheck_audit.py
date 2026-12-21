"""A read-only recheck may follow a legitimate edit on the same order."""

import pytest

from pm_orchestrator import models as m
from pm_orchestrator.cli import DemoRunner
from pm_orchestrator.orchestrator import PMOrchestrator
from pm_orchestrator.policy import PolicyEngine
from pm_orchestrator.registry import RoleRegistry
from pm_orchestrator.rework import ReworkPlan
from pm_orchestrator.state import StateStore
from pm_orchestrator.workspace import WorkspaceManager


@pytest.fixture
def batch(tmp_path):
    workspace, policy = WorkspaceManager(tmp_path), PolicyEngine()
    demo = DemoRunner("contract", workspace, policy)
    with StateStore(":memory:") as store:
        pm = PMOrchestrator(RoleRegistry.load_default(), store, policy, workspace, demo)
        store.create_project("p", "build", workspace.compute_snapshot())
        brief = demo.run_pm_intake(project_id="p", user_request="build", available_roles=[], workspace_files=[])
        spec = demo.run_pm_synthesize_spec(brief=brief, proposals=[])
        spec.status = m.SpecStatus.LOCKED
        spec.contract_paths = ["backend/result.txt"]
        store.save_brief(brief)
        store.save_spec(spec)
        pm._create_orders(brief, spec, brief.selected_members)
        yield pm, spec


@pytest.mark.parametrize("write", [None, "backend/result.txt", "unexpected.txt"])
def test_readonly_recheck_preserves_prior_audit_and_rejects_actual_writes(batch, tmp_path, monkeypatch, write):
    pm, spec = batch
    backend, frontend, _ = pm._active_orders("p")
    original = pm._execute(spec, backend)
    pm._execute(spec, frontend)
    plan = ReworkPlan(repairs={frontend.order_id: ["fix"]}, rechecks={backend.order_id})
    assert pm._schedule_rework("p", pm._active_orders("p"), plan)
    backend, frontend, _ = pm._active_orders("p")
    pm._execute(spec, frontend)
    assert not backend.write_scope

    def inspect(**kwargs):
        if write:
            (tmp_path / write).write_text("unexpected edit")
        return original.model_copy(update=dict(base_snapshot=backend.base_snapshot,
            result_snapshot=pm.workspace.compute_snapshot(), changed_files=[],
            attempt_id=backend.attempt_id, self_check_commands=[])), []

    monkeypatch.setattr(pm.runner, "run_member_execution", inspect)
    checked = pm._execute(spec, backend)
    audits = [e.payload for e in pm.store.list_events("p") if e.event_type == "diff.audited"
              and e.actor == backend.instance_id]
    first, last = audits
    if write:
        assert checked is None and backend.status == m.WorkOrderStatus.BLOCKED
        assert write in last["finding"]["out_of_scope_files"]
    else:
        assert backend.status == m.WorkOrderStatus.AWAITING_REVIEW
        assert checked.changed_files == original.changed_files == ["backend/result.txt"]
        assert checked.base_snapshot == original.base_snapshot
        assert last["finding"] == first["finding"]
        assert last["finding"]["triggered_roles"] == ["qa"]


@pytest.mark.parametrize("replay", ["delivery", "command"])
def test_rechecking_same_snapshot_cannot_replay_prior_receipts(batch, monkeypatch, replay):
    pm, spec = batch
    backend, *_ = pm._active_orders("p")
    previous = pm._execute(spec, backend)
    old_attempt = previous.attempt_id

    def inspect(**kwargs):
        return previous.model_copy(update=dict(base_snapshot=backend.base_snapshot,
            result_snapshot=pm.workspace.compute_snapshot(), changed_files=[],
            attempt_id=old_attempt if replay == "delivery" else backend.attempt_id,
            self_check_commands=previous.self_check_commands if replay == "command" else [])), []

    monkeypatch.setattr(pm.runner, "run_member_execution", inspect)
    assert pm._execute(spec, backend) is None
    assert backend.status == m.WorkOrderStatus.BLOCKED and backend.attempt_id != old_attempt
    assert len(pm.store.list_deliverables("p")) == 1
    assert all(g.revoked_at for g in pm.store.list_grants("p"))


def test_readonly_recheck_retains_existing_violation(batch):
    pm, spec = batch
    backend, *_ = pm._active_orders("p")
    pm._audit(spec, backend, ["other/file.txt"])
    assert backend.status == m.WorkOrderStatus.BLOCKED
    backend.status, backend.write_scope, backend.allowed_tools = m.WorkOrderStatus.AWAITING_REVIEW, [], ["read_file"]
    pm._event("p", "work.recheck", backend.instance_id, order_id=backend.order_id)
    pm._audit(spec, backend, [])
    assert backend.status == m.WorkOrderStatus.BLOCKED
    assert "other/file.txt" in backend.blocked_reason


@pytest.mark.parametrize("marker", ["stale", "other_order", "other_actor"])
def test_recheck_marker_must_follow_audit_and_match_order_and_actor(batch, marker):
    pm, spec = batch
    backend, frontend, _ = pm._active_orders("p")
    if marker == "stale":
        pm._event("p", "work.recheck", backend.instance_id, order_id=backend.order_id)
    pm._execute(spec, backend)
    if marker == "other_order":
        pm._event("p", "work.recheck", backend.instance_id, order_id=frontend.order_id)
    if marker == "other_actor":
        pm._event("p", "work.recheck", frontend.instance_id, order_id=backend.order_id)
    backend.write_scope, backend.allowed_tools = [], ["read_file"]
    pm._audit(spec, backend, [])
    assert backend.status == m.WorkOrderStatus.BLOCKED


@pytest.mark.parametrize("legacy", [False, True], ids=["current", "legacy"])
@pytest.mark.parametrize("read_only", [False, True], ids=["writer", "reader"])
def test_targeted_repair_after_recheck_respects_original_assignment(batch, monkeypatch, legacy, read_only):
    pm, spec = batch
    backend, frontend, _ = pm._active_orders("p")
    member = m.RoleAssignment(instance_id="adapter", role_id="implementer", rationale="adapt result",
                              write_scope=["adapter/result.txt"], read_only=read_only, deliverable_owner_for=["AC1"])
    brief = pm.store.get_brief("p")
    brief.selected_members.append(member)
    pm.store.save_brief(brief)
    adapter = pm._order(spec, member, "adapt", ["AC1"], m.Phase.EXECUTION, [backend.order_id])
    if not legacy and not read_only:
        adapter.allowed_tools.remove("delete_file")
        pm.store.save_work_order(adapter)
    original_tools = set(adapter.allowed_tools)
    original_scope = list(adapter.write_scope)
    execute = pm.runner.run_member_execution

    def deliver(**kwargs):
        order = kwargs["work_order"]
        if order.write_scope:
            return execute(**kwargs)
        return m.Deliverable(order_id=order.order_id, instance_id=order.instance_id, role_id=order.role_id,
            spec_version=spec.version, base_snapshot=order.base_snapshot, result_snapshot=order.base_snapshot,
            summary="reviewed"), []

    monkeypatch.setattr(pm.runner, "run_member_execution", deliver)
    if legacy:
        emit = pm._event

        def legacy_event(pid, event, actor="pm", **payload):
            if event == "work.recheck":
                payload = {"order_id": payload["order_id"]}
            emit(pid, event, actor, **payload)

        monkeypatch.setattr(pm, "_event", legacy_event)

    for order in (backend, frontend, adapter):
        assert pm._execute(spec, order)
    plan = ReworkPlan(repairs={frontend.order_id: ["fix UI"]}, rechecks={adapter.order_id})
    assert pm._schedule_rework("p", pm._active_orders("p"), plan)
    assert pm._execute(spec, pm.store.get_work_order(frontend.order_id))
    review = pm.store.get_work_order(adapter.order_id)
    assert not review.write_scope and "write_file" not in review.allowed_tools
    assert review.dependencies == [backend.order_id, frontend.order_id]
    assert pm._execute(spec, review)
    assert review.status == m.WorkOrderStatus.AWAITING_REVIEW

    repair = ReworkPlan(repairs={adapter.order_id: ["fix adapter"]})
    scheduled = pm._schedule_rework("p", pm._active_orders("p"), repair)
    current = pm.store.get_work_order(adapter.order_id)
    assert current.write_scope == original_scope
    assert set(current.allowed_tools) <= original_tools - {"run_command", "deploy_release"}
    if not read_only:
        assert scheduled and current.status == m.WorkOrderStatus.REWORK
        assert {"edit_file", "write_file"} <= set(current.allowed_tools)
        assert current.dependencies == [backend.order_id]
        assert pm._execute(spec, current)
