"""A missing source attestation must not stop unrelated edits and QA."""

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from pm_orchestrator import models as m, recovery, server
from pm_orchestrator.cli import DemoRunner
from pm_orchestrator.orchestrator import PMOrchestrator


URL = "/api/projects/independent"
DEPENDENCY = "等待核实 Open-Meteo 和 Wikidata 的许可与署名要求"


@pytest.fixture
def team(monkeypatch):
    class Team(DemoRunner):
        calls = []
        readonly_qa = True

        def __init__(self, policy, workspace, harness_config, **kwargs):
            super().__init__("contract", workspace, policy)
            self.harness_config = harness_config

        def close(self):
            pass

        def discussion(self, pid, role, actor, messages, schema, images, session):
            return schema(reply="MVP", plan="List items", write_scope=["backend", "frontend", "docs"])

        def run_pm_intake(self, **kwargs):
            brief = super().run_pm_intake(**kwargs)
            if self.readonly_qa:
                qa = next(member for member in brief.selected_members if member.role_id == "qa")
                qa.read_only = True
                qa.write_scope = []
            brief.selected_members.append(m.RoleAssignment(
                instance_id="docs-guide", role_id="docs", deliverable_owner_for=["AC1"],
                rationale="Document sources", write_scope=["docs/**"]))
            return brief

        def run_member_execution(self, **kwargs):
            order = kwargs["work_order"]
            if order.answer_for:
                assert order.instance_id == "backend" and not order.write_scope
                assert "run_command" not in order.allowed_tools
                self.calls.append(("answer", order.rework_count))
                return super().run_member_execution(**kwargs)
            self.calls.append((order.instance_id, order.rework_count))
            if order.role_id == "docs":
                request = m.HelpRequest(
                    request_id=f"license-{len(self.calls)}", from_instance_id=order.instance_id,
                    work_order_id=order.order_id, discovered_dependency=DEPENDENCY,
                    needed_capability="source_verification", suggested_role_id="backend",
                    blocks_current_order=True)
                return m.Deliverable(
                    order_id=order.order_id, instance_id=order.instance_id, role_id=order.role_id,
                    spec_version=order.spec_version, base_snapshot=order.base_snapshot,
                    result_snapshot=order.base_snapshot, summary="Source list drafted",
                    help_requests=[request], unresolved_issues=[DEPENDENCY]), []
            if order.instance_id == "frontend" and order.rework_count:
                assert "add empty state" in order.rework_feedback
                self.workspace.write_file("frontend/empty.txt", "No results", write_scope=order.write_scope,
                                          shared_file_owners={}, instance_id=order.instance_id)
            delivery, evidence = super().run_member_execution(**kwargs)
            if order.instance_id == "backend" and order.rework_count == order.max_reworks:
                delivery.unresolved_issues.append(DEPENDENCY)
            return delivery, evidence

        def run_pm_review(self, **kwargs):
            report = super().run_pm_review(**kwargs)
            frontend = next(o for o in kwargs["work_orders"] if o.instance_id == "frontend")
            if not frontend.rework_count:
                report.verdict = m.AuditVerdict.CHANGES_REQUESTED
                report.rework_instructions = [m.ReworkInstruction(
                    order_id=frontend.order_id, instance_id=frontend.instance_id,
                    reason="missing feedback", required_changes=["add empty state"])]
            return report

    monkeypatch.delenv("PM_AUTH_TOKEN", raising=False)
    monkeypatch.setattr(server, "probe_codex", lambda: SimpleNamespace(available=True, authenticated=True))
    monkeypatch.setattr(server, "codex_sandbox", lambda: True)
    monkeypatch.setattr("pm_orchestrator.harnesses.codex_sandbox", lambda: True)
    monkeypatch.setattr(server, "RoutingAgentRunner", Team)
    return Team


def start(client):
    created = client.post("/api/projects", json=dict(mode="live", project_id="independent",
        user_request="List items", harness_config=dict(default_backend="codex"), sync=True))
    created.raise_for_status()
    result = client.post(URL + "/execute", json=dict(plan=created.json()["workflow"]["plan"], rework_limit=2, sync=True))
    result.raise_for_status()
    return m.ProjectDetailResponse.model_validate(result.json())


def assert_repaired(detail, calls, *, backend_repairs=0):
    orders = {o.instance_id: o for o in detail.view.work_orders}
    assert orders["frontend"].rework_count == 1
    assert not orders["qa"].write_scope
    assert [n for name, n in calls if name == "frontend"] == [0, 1]
    assert [n for name, n in calls if name == "backend"] == list(range(backend_repairs + 1))
    assert calls.count(("answer", 0)) == 1
    assert calls[calls.index(("frontend", 1)) + 1:].count(("qa", 0)) == 1
    assert any(e.produced_by == "qa" and e.passed and not e.stale
               and e.snapshot_hash == detail.view.current_snapshot for e in detail.evidence)
    docs = next(d for d in reversed(detail.deliverables) if d.instance_id == "docs-guide")
    assert DEPENDENCY in docs.unresolved_issues
    assert orders["docs-guide"].status == m.WorkOrderStatus.BLOCKED
    assert calls.count(("docs-guide", 0)) == 2
    assert not detail.view.code_accepted and detail.view.status == "blocked"
    assert detail.view.latest_review.verdict == m.AuditVerdict.BLOCKED


def test_independent_edits_and_qa_continue_without_waiving_missing_evidence(tmp_path, team):
    with TestClient(server.create_app(tmp_path)) as client:
        assert_repaired(start(client), team.calls)


def test_writable_qa_still_waits_for_docs(tmp_path, team):
    team.readonly_qa = False
    with TestClient(server.create_app(tmp_path)) as client:
        detail = start(client)
    orders = {o.instance_id: o for o in detail.view.work_orders}
    assert orders["frontend"].rework_count == 1
    assert orders["qa"].write_scope
    assert orders["qa"].status == m.WorkOrderStatus.PENDING
    assert orders["docs-guide"].order_id in orders["qa"].dependencies
    assert all(name != "qa" for name, _ in team.calls)
    assert not detail.view.code_accepted


def test_resume_saved_repairs_once_and_reject_changed_candidate(tmp_path, team, monkeypatch):
    with monkeypatch.context() as legacy, TestClient(server.create_app(tmp_path)) as client:
        legacy.setattr("pm_orchestrator.orchestrator.independent_checks", lambda *args: [])
        legacy.setattr(PMOrchestrator, "_schedule_rework", lambda *args: False)
        before = start(client)
        orders = {o.instance_id: o for o in before.view.work_orders}
        assert orders["qa"].status == m.WorkOrderStatus.PENDING and not before.evidence
        assert orders["frontend"].status == m.WorkOrderStatus.AWAITING_REVIEW
        assert orders["docs-guide"].status == m.WorkOrderStatus.BLOCKED
        assert DEPENDENCY in orders["docs-guide"].blocked_reason
        snapshot = before.view.current_snapshot
        repair = recovery.pending_rework(before, snapshot)
        assert repair and set(repair.repairs) == {orders["frontend"].order_id}
        assert not recovery.pending_rework(before, "changed")
        forged = before.model_copy(deep=True)
        route = next(e for e in reversed(forged.events)
                     if e.actor == "docs-guide" and e.event_type == "help.routed")
        route.payload["target_order_id"] = orders["frontend"].order_id
        route.payload["target_instance_id"] = orders["frontend"].instance_id
        assert recovery.pending_rework(forged, snapshot) is None

    with TestClient(server.create_app(tmp_path)) as client:
        assert client.get(URL).json()["resume_available"]
        (tmp_path / "external.txt").write_text("external edit")
        assert not client.get(URL).json()["resume_available"]
        assert client.post(URL + "/resume", json={"sync": True}).status_code == 409
        (tmp_path / "external.txt").unlink()
        result = client.post(URL + "/resume", json={"sync": True})
        result.raise_for_status()
        after = m.ProjectDetailResponse.model_validate(result.json())
        assert after.specs == before.specs
        assert after.view.current_snapshot != snapshot
        assert_repaired(after, team.calls)
        assert client.post(URL + "/resume", json={"sync": True}).status_code == 409


@pytest.mark.parametrize("extra", [False, True])
def test_resume_mixed_report_limits_backend_and_preserves_waiting_docs(tmp_path, team, monkeypatch, extra):
    review = team.run_pm_review
    schedule = PMOrchestrator._schedule_rework

    def mixed_review(self, **kwargs):
        report = review(self, **kwargs)
        orders = {o.instance_id: o for o in kwargs["work_orders"]}
        backend, docs = orders["backend"], orders["docs-guide"]
        if not orders["frontend"].rework_count:
            repair = m.ReworkInstruction(order_id=backend.order_id, instance_id=backend.instance_id,
                reason="missing source metadata", required_changes=["record attribution"])
            if backend.rework_count < backend.max_reworks:
                report.rework_instructions = [repair]
            else:
                report.rework_instructions.insert(0, repair)
                report.rework_instructions.append(m.ReworkInstruction(
                    order_id=docs.order_id, instance_id=docs.instance_id, reason=DEPENDENCY,
                    required_changes=["document verified sources"]))
        return report

    def stop_at_mixed_report(self, pid, orders, plan):
        backend = next(o for o in orders if o.instance_id == "backend")
        if backend.rework_count == backend.max_reworks:
            return False
        return schedule(self, pid, orders, plan)

    with monkeypatch.context() as legacy, TestClient(server.create_app(tmp_path)) as client:
        legacy.setattr(team, "run_pm_review", mixed_review)
        legacy.setattr(PMOrchestrator, "_schedule_rework", stop_at_mixed_report)
        before = start(client)
        assert {r.instance_id for r in before.view.latest_review.rework_instructions} == {
            "backend", "frontend", "docs-guide"}
        orders = {o.instance_id: o for o in before.view.work_orders}
        backend = orders["backend"]
        assert backend.rework_count == backend.max_reworks == 2
        snapshot = before.view.current_snapshot
        assert not recovery.pending_rework(before, "changed")
        repair = recovery.pending_rework(before, snapshot)
        assert repair and set(repair.repairs) == {orders["frontend"].order_id}
        assert not repair.rechecks
        invalid = before.model_copy(deep=True)
        invalid.view.latest_review.rework_instructions[0].instance_id = "unknown"
        assert recovery.pending_rework(invalid, snapshot) is None

    with TestClient(server.create_app(tmp_path)) as client:
        body = {"sync": True}
        if extra:
            grant = dict(review_id=before.view.latest_review.review_id, snapshot_hash=snapshot,
                         order_ids=[backend.order_id])
            calls = team.calls.copy()
            for invalid in [
                {"review_id": "review-" + "0" * 32},
                {"snapshot_hash": "0" * 64},
                {"order_ids": [backend.order_id, backend.order_id]},
                {"order_ids": [orders["frontend"].order_id]},
                {"order_ids": [orders["qa"].order_id]},
                {"order_ids": [backend.order_id, orders["docs-guide"].order_id]},
            ]:
                rejected = client.post(URL + "/resume", json={**body, "extra_rework": grant | invalid})
                assert rejected.status_code == 409, invalid
            assert team.calls == calls
            assert client.get(URL).json()["view"]["work_orders"] == before.view.model_dump(mode="json")["work_orders"]
            body["extra_rework"] = grant
        result = client.post(URL + "/resume", json=body)
        result.raise_for_status()
        after = m.ProjectDetailResponse.model_validate(result.json())
        assert after.view.current_snapshot != snapshot
        expected = 3 if extra else 2
        assert_repaired(after, team.calls, backend_repairs=expected)
        saved = {o.instance_id: o for o in after.view.work_orders}
        assert saved["backend"].rework_count == saved["backend"].max_reworks == expected
        assert saved["backend"].status == m.WorkOrderStatus.AWAITING_REVIEW
        assert saved["frontend"].max_reworks == 2
        if not extra:
            assert [e.payload["order_id"] for e in after.events if e.event_type == "work.rework_limit"] == [
                backend.order_id]
        calls = team.calls.copy()
        assert client.post(URL + "/resume", json=body).status_code == 409
        assert team.calls == calls


def test_stalled_order_can_only_resume_on_a_matching_explicit_grant(tmp_path, team, monkeypatch):
    original = team.run_pm_review

    def stalled(self, **kwargs):
        report = original(self, **kwargs)
        frontend = next(o for o in kwargs["work_orders"] if o.instance_id == "frontend")
        report.verdict = m.AuditVerdict.CHANGES_REQUESTED
        report.code_accepted = False
        report.rework_instructions = [m.ReworkInstruction(
            order_id=frontend.order_id, instance_id=frontend.instance_id,
            reason="missing feedback", required_changes=["add empty state"])]
        return report

    monkeypatch.setattr(team, "run_pm_review", stalled)
    with TestClient(server.create_app(tmp_path)) as client:
        created = client.post("/api/projects", json=dict(mode="live", project_id="independent",
            user_request="List items", harness_config=dict(default_backend="codex"), sync=True))
        plan = created.json()["workflow"]["plan"]
        for bad in (0, 21, True, 1.2):
            assert client.post(URL + "/execute", json=dict(plan=plan, rework_limit=bad)).status_code == 422
        before = client.post(URL + "/execute", json=dict(plan=plan, sync=True)).raise_for_status().json()
        order = next(o for o in before["view"]["work_orders"] if o["instance_id"] == "frontend")
        assert order["max_reworks"] == 5 and order["rework_count"] == 2
        assert "连续两次" in order["blocked_reason"]
        assert before["extra_rework_order_ids"] == [order["order_id"]]
        assert not before["resume_available"]
        report = before["view"]["latest_review"]
        grant = dict(review_id=report["review_id"], snapshot_hash=report["snapshot_hash"],
                     order_ids=[order["order_id"]], attempts=1, note="复现提示")
        assert client.post(URL + "/resume", json={"sync": True}).status_code == 409
        for bad in (0, 6, True, 1.2):
            assert client.post(URL + "/resume", json={"extra_rework": grant | {"attempts": bad}}).status_code == 422
        after = client.post(URL + "/resume", json=dict(sync=True, extra_rework=grant)).raise_for_status().json()
        target = next(o for o in after["view"]["work_orders"] if o["instance_id"] == "frontend")
        assert target["rework_count"] == 3 and "达到返工上限" in target["blocked_reason"]
        assert "复现提示" in str(target["rework_feedback"])
        assert client.post(URL + "/resume", json=dict(extra_rework=grant)).status_code == 409
        (tmp_path / "foreign.txt").write_text("changed")
        assert client.get(URL).json()["extra_rework_order_ids"] == []


def test_progress_is_scoped_to_order_and_cannot_oscillate():
    from pm_orchestrator.rework import repair_progress

    order = SimpleNamespace(project_id="p", order_id="o", instance_id="dev", criteria_ids=["a","b"])
    events = []
    for i, (a, b, expected) in enumerate([
        ("failed", "failed", 0), ("failed", "failed", 1), ("verified", "failed", 0),
        ("failed", "failed", 1), ("verified", "failed", 2), ("verified", "verified", 0),
    ]):
        statuses = [m.CriterionStatus(criterion_id=k, status=v) for k,v in
                    zip(("a","b","other"), (a,b,"verified" if i%2 else "failed"))]
        report = SimpleNamespace(snapshot_hash=str(i), criteria_statuses=statuses)
        progress = repair_progress(order, report, events)
        assert progress["streak"] == expected
        events.append(m.ProjectEvent(project_id="p", actor="dev", event_type="work.rework",
                                     payload=dict(order_id="o", progress=progress)))


def test_reconsidering_an_unchanged_regression_is_not_progress():
    from pm_orchestrator.rework import repair_progress

    order = SimpleNamespace(project_id="p", order_id="o", instance_id="dev", criteria_ids=["a"])
    events = []
    for snapshot, status, expected in [
        ("first", "unverified", 0), ("second", "failed", 1), ("second", "verified", 2),
    ]:
        report = SimpleNamespace(snapshot_hash=snapshot,
                                 criteria_statuses=[m.CriterionStatus(criterion_id="a", status=status)])
        progress = repair_progress(order, report, events)
        assert progress["streak"] == expected
        events.append(m.ProjectEvent(project_id="p", actor="dev", event_type="work.rework",
                                     payload=dict(order_id="o", progress=progress)))
