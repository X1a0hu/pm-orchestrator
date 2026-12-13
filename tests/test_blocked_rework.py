"""Replay a legacy host verification rejection after a successful file edit."""

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from pm_orchestrator import models as m, recovery, server
from pm_orchestrator.cli import DemoRunner
from pm_orchestrator.interfaces import PolicyViolationError
from pm_orchestrator.orchestrator import PMOrchestrator


URL = "/api/projects/repair"


@pytest.fixture
def team(monkeypatch):
    class Team(DemoRunner):
        calls = []

        def __init__(self, policy, workspace, harness_config, **kwargs):
            super().__init__("contract", workspace, policy)
            self.harness_config = harness_config

        def close(self):
            pass

        def discussion(self, pid, role, actor, messages, schema, images, session):
            return schema(reply="MVP", plan="List items", write_scope=["frontend", "backend"])

        def run_member_execution(self, **kwargs):
            order = kwargs["work_order"]
            self.calls.append(order.instance_id)
            result = super().run_member_execution(**kwargs)
            if order.instance_id == "frontend":
                if not order.rework_count:
                    raise PolicyViolationError("implementer cannot use run_command during execution in browser lab")
                assert "run_command" not in order.allowed_tools
                assert "repair focus" in order.rework_feedback
            return result

        def run_pm_review(self, **kwargs):
            result = super().run_pm_review(**kwargs)
            order = next(o for o in kwargs["work_orders"] if o.instance_id == "frontend")
            if not order.rework_count:
                result.verdict = m.AuditVerdict.CHANGES_REQUESTED
                result.rework_instructions = [m.ReworkInstruction(order_id=order.order_id,
                    instance_id=order.instance_id, reason="focus lost", required_changes=["repair focus"])]
            return result

    monkeypatch.delenv("PM_AUTH_TOKEN", raising=False)
    monkeypatch.setattr(server, "probe_codex", lambda: SimpleNamespace(available=True, authenticated=True))
    monkeypatch.setattr(server, "codex_sandbox", lambda: True)
    monkeypatch.setattr("pm_orchestrator.harnesses.codex_sandbox", lambda: True)
    monkeypatch.setattr(server, "RoutingAgentRunner", Team)
    return Team


def start(client, config=None):
    created = client.post("/api/projects", json=dict(mode="live", project_id="repair",
        user_request="List items", harness_config=config or dict(default_backend="codex"), sync=True))
    plan = created.json()["workflow"]["plan"]
    result = client.post(URL + "/execute", json=dict(plan=plan, rework_limit=2, sync=True))
    result.raise_for_status()
    return result.json()


def test_automatic_rework_preserves_successes(tmp_path, team):
    with TestClient(server.create_app(tmp_path)) as client:
        detail = start(client)
        assert detail["view"]["status"] == "completed"
        assert team.calls == ["backend", "frontend", "frontend", "qa"]
        assert len([e for e in detail["events"] if e["event_type"] == "work.rework"]) == 1


def test_recover_saved_report_only_once(tmp_path, team, monkeypatch):
    with monkeypatch.context() as legacy, TestClient(server.create_app(tmp_path)) as client:
        legacy.setattr(PMOrchestrator, "_schedule_rework", lambda *args: False)
        before = start(client)
        assert before["view"]["status"] == "blocked"
        detail = m.ProjectDetailResponse.model_validate(before)
        snapshot = detail.view.current_snapshot
        assert recovery.pending_rework(detail, snapshot)
        assert not recovery.pending_rework(detail, "changed")
        for change in [
            lambda d: setattr(d.view.latest_review.rework_instructions[0], "instance_id", "forged"),
            lambda d: setattr(d.view.work_orders[1], "rework_count", 2),
            lambda d: setattr(d.view.work_orders[1], "blocked_reason", "unrelated"),
            lambda d: d.workflow.plan.write_scope.append("extra"),
            lambda d: setattr(d.view.work_orders[1], "phase", m.Phase.RELEASE),
        ]:
            changed = detail.model_copy(deep=True)
            change(changed)
            assert not recovery.pending_rework(changed, snapshot)
    with TestClient(server.create_app(tmp_path)) as client:
        assert client.get(URL).json()["resume_available"]
        current = client.post(URL + "/resume", json={"sync": True}).json()
        assert current["view"]["status"] == "completed"
        assert current["specs"] == before["specs"]
        assert team.calls == ["backend", "frontend", "frontend", "qa"]
        assert client.post(URL + "/resume", json={}).status_code == 409


def test_rework_admission_checks_only_current_batch_backends(tmp_path, team, monkeypatch):
    create_orders = PMOrchestrator._create_orders

    def with_previous_order(pm, brief, spec, *args, **kwargs):
        pm.store.save_work_order(m.WorkOrder(order_id="old", project_id=brief.project_id,
            instance_id="former", role_id="implementer", title="Previous", goal="Earlier work",
            spec_version=spec.version, base_snapshot="old", status=m.WorkOrderStatus.ACCEPTED))
        create_orders(pm, brief, spec, *args, **kwargs)

    monkeypatch.setattr(server, "probe_antigravity", lambda: SimpleNamespace(available=True, authenticated=True))
    config = dict(default_backend="antigravity", role_bindings={"former": {"backend": "codex"}})
    with TestClient(server.create_app(tmp_path)) as client:
        with monkeypatch.context() as legacy:
            legacy.setattr(PMOrchestrator, "_create_orders", with_previous_order)
            legacy.setattr(PMOrchestrator, "_schedule_rework", lambda *args: False)
            before = start(client, config)
        assert before["resume_available"] and "old" not in before["current_order_ids"]
        monkeypatch.setattr(server, "codex_sandbox", lambda: False)
        result = client.post(URL + "/resume", json={"sync": True})
        result.raise_for_status()
        assert result.json()["view"]["status"] == "completed"
        assert team.calls == ["backend", "frontend", "frontend", "qa"]


def test_tool_mapping_recovery_refuses_any_prior_tool_use(tmp_path, team, monkeypatch):
    with TestClient(server.create_app(tmp_path)) as client:
        detail = m.ProjectDetailResponse.model_validate(start(client))
    order = next(o for o in detail.view.work_orders if o.instance_id == "frontend")
    snap = detail.view.current_snapshot
    detail.view.status = "blocked"
    order.status = m.WorkOrderStatus.BLOCKED
    order.blocked_reason = "missing tool"
    delivery = next(d for d in reversed(detail.deliverables) if d.order_id == order.order_id)
    delivery.self_check_commands = []
    delivery.help_requests = [m.HelpRequest(request_id="missing", work_order_id=order.order_id,
        from_instance_id=order.instance_id, discovered_dependency="no read_file",
        needed_capability="workspace_file_access", blocks_current_order=True)]

    def event(kind, **payload):
        detail.events.append(m.ProjectEvent(seq=detail.events[-1].seq + 1, project_id=order.project_id,
            actor=order.instance_id, event_type=kind, payload=payload))

    batch = next(e for e in detail.events if e.event_type == "batch.started")
    event("project.resumed", phase="rework", snapshot=snap, order_ids=[order.order_id])
    event("work.rework", order_id=order.order_id)
    event("work.started", order_id=order.order_id, snapshot=snap)
    event("help.unresolved", blocking=True)
    event("work.blocked", reason=order.blocked_reason)
    event("project.reviewed", snapshot=snap)
    active = {order.order_id: order}
    assert recovery._unstarted_repairs(detail, snap, active, batch) == [order]
    event("harness.activity", tool_name="file_change")
    assert not recovery._unstarted_repairs(detail, snap, active, batch)
