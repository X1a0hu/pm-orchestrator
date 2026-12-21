"""Exercise manual recovery against a local-only, interruptible team."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from pm_orchestrator import models as m, recovery, server
from pm_orchestrator.cancellation import checkpoint, stop_signal
from pm_orchestrator.cli import DemoRunner
from pm_orchestrator.harness_rpc import HarnessRateLimit
from pm_orchestrator.harnesses import CodexHarnessRunner, RoutingAgentRunner
from pm_orchestrator.interfaces import OrchestratorError
from pm_orchestrator.state import StateStore
from pm_orchestrator.workspace import WorkspaceManager


URL = "/api/projects/resumable"


@pytest.fixture
def interrupted(tmp_path, monkeypatch):
    class Team(DemoRunner):
        attempts = []
        retried, release = Event(), Event()

        def __init__(self, policy, workspace, harness_config, *, event_sink, **kwargs):
            super().__init__("contract", workspace, policy)
            self.harness_config = harness_config
            self.emit = event_sink

        def close(self):
            pass

        def discussion(self, pid, role, actor, messages, schema, images, session):
            self.emit(m.ProjectEvent(project_id=pid, actor=actor, event_type="harness.activity"))
            return schema(reply="MVP", plan="List items", write_scope=["frontend", "backend"])

        def run_member_execution(self, **kwargs):
            order = kwargs["work_order"]
            self.emit(m.ProjectEvent(project_id=order.project_id, actor=order.instance_id,
                                     event_type="harness.activity", payload={"backend": "codex"}))
            self.attempts.append(order.instance_id)
            if order.instance_id == "frontend":
                if self.attempts.count("frontend") == 1:
                    raise OrchestratorError("codex 主通道中断或超时，任务已发送，未自动重试")
                self.retried.set()
                assert self.release.wait(5)
                assert self.workspace.authorized_scope == ["frontend", "backend"]
            return super().run_member_execution(**kwargs)

    monkeypatch.delenv("PM_AUTH_TOKEN", raising=False)
    monkeypatch.setattr(server, "probe_codex", lambda: SimpleNamespace(available=True, authenticated=True))
    monkeypatch.setattr(server, "codex_sandbox", lambda: True)
    monkeypatch.setattr("pm_orchestrator.harnesses.codex_sandbox", lambda: True)
    monkeypatch.setattr(server, "RoutingAgentRunner", Team)
    with TestClient(server.create_app(tmp_path)) as client:
        plan = client.post("/api/projects", json=dict(mode="live", project_id="resumable",
            user_request="List items", harness_config=dict(default_backend="codex"), sync=True)).json()["workflow"]["plan"]
        result = client.post(URL + "/execute", json=dict(plan=plan, sync=True))
        result.raise_for_status()
        detail = result.json()
        assert detail["view"]["status"] == "blocked" and detail["resume_available"]
        assert {e["payload"]["lane"] for e in detail["events"]
                if e["event_type"] == "harness.activity"} == {"discussion", "execution"}
    return Team


def test_resume_persisted_batch_preserves_deliveries_and_excludes_duplicate_runs(tmp_path, interrupted):
    with TestClient(server.create_app(tmp_path)) as client:
        before = client.get(URL).json()
        assert before["resume_available"]
        try:
            started = client.post(URL + "/resume", json={})
            assert started.status_code == 202 and started.json()["executing"]
            assert interrupted.retried.wait(5)
            assert not client.get(URL).json()["resume_available"]
            assert client.post(URL + "/resume", json={}).status_code == 409
        finally:
            interrupted.release.set()
    with TestClient(server.create_app(tmp_path)) as client:
        after = client.get(URL).json()
        assert after["view"]["status"] == "completed" and not after["resume_available"]
        assert before["workflow"] == after["workflow"]
        assert after["deliverables"][0] == before["deliverables"][0]
        assert interrupted.attempts == ["backend", "frontend", "frontend", "qa"]
        assert sum(e["event_type"] == "project.resumed" for e in after["events"]) == 1
        assert client.post(URL + "/resume", json={"sync": True}).status_code == 409


def test_resume_refuses_modified_workspace(tmp_path, interrupted):
    with TestClient(server.create_app(tmp_path)) as client:
        (tmp_path / "changed.txt").write_text("unrelated edit")
        assert not client.get(URL).json()["resume_available"]
        assert client.post(URL + "/resume", json={}).status_code == 409
        assert interrupted.attempts == ["backend", "frontend"]


def test_busy_workspace_and_switched_acceptance_mode_preserve_original_checkpoint(tmp_path, interrupted):
    with TestClient(server.create_app(tmp_path)) as client:
        with ThreadPoolExecutor() as pool, WorkspaceManager(tmp_path).lock:
            blocked = pool.submit(client.post, URL + "/resume", json={}).result(timeout=3)
            assert blocked.status_code == 409 and "已保留" in blocked.json()["detail"]
            assert client.get(URL).json()["workspace_busy"]
        assert client.get(URL).json()["resume_available"]
        settings = client.get("/api/features").json()["settings"]
        client.put("/api/features", json={**settings, "work_orders_enabled": False}).raise_for_status()
        assert not client.get(URL).json()["resume_available"]
        blocked = client.post(URL + "/resume", json={})
        assert blocked.status_code == 409 and "工单系统" in blocked.json()["detail"]
        client.put("/api/features", json=settings).raise_for_status()
        assert client.get(URL).json()["resume_available"]
        assert interrupted.attempts == ["backend", "frontend"]


def test_current_batch_is_shared_but_displayed_ids_never_authorize_resume(tmp_path, interrupted):
    with TestClient(server.create_app(tmp_path)) as client:
        detail = m.ProjectDetailResponse.model_validate(client.get(URL).json())
    view = detail.view
    assert detail.current_order_ids == [o.order_id for o in view.work_orders]
    batch, orders = view.current_batch(detail.events)
    assert batch and orders == view.work_orders
    # A new iteration may reuse the same specification.
    batch.payload["previous_orders"] = [orders[0].order_id]
    assert view.current_batch(detail.events)[1] == orders[1:]
    batch.payload.pop("previous_orders")
    assert not recovery.resume_orders(detail, view.current_snapshot)
    assert view.current_batch(detail.events) == (None, [])
    assert view.current_batch([]) == (None, orders)


def test_safe_stop_between_orders_is_resumable_but_started_work_is_not(tmp_path, interrupted):
    with TestClient(server.create_app(tmp_path)) as client:
        detail = m.ProjectDetailResponse.model_validate(client.get(URL).json())
    detail.view.status = "stopped"
    order = next(o for o in detail.view.work_orders if o.instance_id == "frontend")
    order.status, order.blocked_reason = m.WorkOrderStatus.PENDING, ""
    detail.events.append(m.ProjectEvent(project_id=order.project_id, actor="system", event_type="project.stopped",
                                        seq=detail.events[-1].seq + 1))
    assert not recovery.resume_orders(detail, detail.view.current_snapshot)
    detail.events = [e for e in detail.events if e.event_type not in {"work.started", "work.blocked"}
                     or e.payload["order_id"] != order.order_id]
    pending = recovery.resume_orders(detail, detail.view.current_snapshot)
    assert {o.instance_id for o in pending} == {"frontend", "qa"}


def test_resume_rejects_non_transient_and_unsafe_work(tmp_path, interrupted):
    with TestClient(server.create_app(tmp_path)) as client:
        detail = m.ProjectDetailResponse.model_validate(client.get(URL).json())
    snapshot = detail.view.current_snapshot
    interrupted_order = next(o for o in detail.view.work_orders if o.instance_id == "frontend")
    failure = next(e for e in detail.events if e.event_type == "work.blocked")
    failure.payload["reason"] = interrupted_order.blocked_reason = "not a transport failure"
    assert not recovery.resume_orders(detail, snapshot)
    failure.payload["transient"] = True
    assert recovery.resume_orders(detail, snapshot)
    interrupted_order.phase = m.Phase.RELEASE
    assert not recovery.resume_orders(detail, snapshot)
    interrupted_order.phase = m.Phase.EXECUTION
    interrupted_order.status = m.WorkOrderStatus.IN_PROGRESS
    assert not recovery.resume_orders(detail, snapshot)
    interrupted_order.status = m.WorkOrderStatus.BLOCKED
    detail.workflow.plan.write_scope.append("outside")
    assert not recovery.resume_orders(detail, snapshot)
    detail.workflow.plan.write_scope.pop()
    detail.external_operations.append(m.ExternalOperationRecord(op_id="op", project_id="resumable",
        work_order_id=interrupted_order.order_id, approval_id="approval", operation="release",
        target_environment="production", artifact_version=snapshot, status="dispatched_unknown"))
    assert not recovery.resume_orders(detail, snapshot)


@pytest.mark.default_features
@pytest.mark.parametrize("interruption", ["stop", "parallel_stop", "parallel_partial_stop", "rate_limit"])
def test_isolated_worker_can_resume_only_after_safe_interruption(tmp_path, monkeypatch, interruption):
    actors = ["frontend", "backend"] if interruption.startswith("parallel") else ["frontend"]
    completed = ["frontend"] if interruption == "parallel_partial_stop" else []
    pending = [a for a in actors if a not in completed]
    staged = Barrier(len(actors), timeout=5)
    committed = Event()
    attempts = []

    save = StateStore.save_deliverable

    def record_delivery(self, pid, delivery):
        save(self, pid, delivery)
        if delivery.instance_id in completed:
            committed.set()

    def discussion(self, pid, role, actor, messages, schema, images, session):
        return schema(reply="Plan", plan="Create files", write_scope=actors)

    def intake(self, *, project_id, user_request, **kwargs):
        return m.RequirementBrief(project_id=project_id, user_request=user_request, summary="Create files",
            acceptance_criteria=[m.AcceptanceCriterion(id=a, description=a, verifiable_by=a) for a in actors],
            selected_members=[m.RoleAssignment(instance_id=a, role_id="implementer", rationale=a,
                deliverable_owner_for=[a], write_scope=[a]) for a in actors])

    def invoke(self, root, messages, schema, writable):
        assert writable and root != tmp_path
        attempts.append(self.actor)
        (root / self.actor).write_text("done")
        if attempts.count(self.actor) == 1:
            if interruption == "rate_limit":
                raise HarnessRateLimit()
            staged.wait()
            if self.actor in pending:
                if completed:
                    assert committed.wait(5)
                stop_signal.get().set()
                checkpoint()
        return schema(summary="done", criteria_claimed=[self.actor], requested_operations=[dict(
            tool_name="run_command", operation=f"grep -qx done {self.actor}", target_environment="isolated",
            diff_summary="检查恢复后的输出", impact="仅检查副本", rollback_plan="丢弃副本")])

    monkeypatch.delenv("PM_AUTH_TOKEN", raising=False)
    monkeypatch.setattr(server, "probe_codex", lambda: SimpleNamespace(available=True, authenticated=True))
    monkeypatch.setattr(server, "codex_sandbox", lambda: True)
    monkeypatch.setattr("pm_orchestrator.harnesses.codex_sandbox", lambda: True)
    monkeypatch.setattr("pm_orchestrator.harnesses.probe_codex", server.probe_codex)
    monkeypatch.setattr(RoutingAgentRunner, "discussion", discussion)
    monkeypatch.setattr(RoutingAgentRunner, "run_pm_intake", intake)
    monkeypatch.setattr(CodexHarnessRunner, "_invoke", invoke)
    monkeypatch.setattr(StateStore, "save_deliverable", record_delivery)
    with TestClient(server.create_app(tmp_path)) as client:
        plan = client.post("/api/projects", json=dict(mode="live", project_id="resumable",
            user_request="Create files", harness_config=dict(default_backend="codex"), sync=True)).json()["workflow"]["plan"]
        result = client.post(URL + "/execute", json=dict(plan=plan, sync=True))
        result.raise_for_status()
        detail = m.ProjectDetailResponse.model_validate(result.json())
        assert detail.view.status == ("blocked" if interruption == "rate_limit" else "stopped")
        assert detail.resume_available and [d.instance_id for d in detail.deliverables] == completed
        assert sorted(attempts) == sorted(actors)
        assert all(not (tmp_path / a).exists() for a in pending)
        assert all((tmp_path / a).read_text() == "done" for a in completed)
        if interruption != "rate_limit":
            discarded = [e for e in detail.events if e.event_type == "work.deferred"]
            assert sorted(e.actor for e in discarded) == sorted(pending)
            snapshot = detail.view.current_snapshot
            discard = discarded[0]
            for update in ({"actor": "other"}, {"project_id": "other"}, {"seq": 0}):
                changed = detail.model_copy(deep=True)
                index = detail.events.index(discard)
                changed.events[index] = discard.model_copy(update=update)
                assert not recovery.resume_orders(changed, snapshot)
            discarded[0].payload.pop("discarded")
            assert not recovery.resume_orders(detail, snapshot)

    with TestClient(server.create_app(tmp_path)) as client:
        assert client.get(URL).json()["resume_available"]
        resumed = client.post(URL + "/resume", json=dict(sync=True))
        resumed.raise_for_status()
        assert resumed.json()["view"]["status"] == "completed"
        assert sorted(attempts) == sorted(actors + pending)
        assert all((tmp_path / a).read_text() == "done" for a in actors)
        assert client.post(URL + "/resume", json=dict(sync=True)).status_code == 409
