"""An explicit, review-bound repair after QA reports multiple failed dependencies."""

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from pm_orchestrator import models as m, recovery, server
from pm_orchestrator.cli import DemoRunner
from pm_orchestrator.orchestrator import PMOrchestrator


URL = "/api/projects/qa-rework"
OWNERS = ("backend", "frontend")
DEPENDENCY = "Missing provider licensing record"


@pytest.fixture
def team(monkeypatch, with_docs):
    calls = []

    class Team(DemoRunner):
        def __init__(self, policy, workspace, harness_config, **kwargs):
            super().__init__("contract", workspace, policy)
            self.harness_config = harness_config

        def close(self):
            pass

        def discussion(self, pid, role, actor, messages, schema, images, session):
            scope = [*OWNERS, "docs"] if with_docs else list(OWNERS)
            return schema(reply="MVP", plan="List items", write_scope=scope)

        def run_pm_intake(self, **kwargs):
            brief = super().run_pm_intake(**kwargs)
            qa = next(a for a in brief.selected_members if a.role_id == "qa")
            qa.read_only, qa.write_scope = True, []
            if with_docs:
                brief.selected_members.append(m.RoleAssignment(
                    instance_id="writer", role_id="docs", rationale="Document testing",
                    write_scope=["docs/guide.md"], deliverable_owner_for=["AC1"]))
            return brief

        def run_member_execution(self, **kwargs):
            order = kwargs["work_order"]
            calls.append((order.instance_id, order.rework_count))
            if order.role_id == "implementer":
                self.workspace.write_file(
                    f"{order.instance_id}/revision.txt", str(order.rework_count),
                    write_scope=order.write_scope, shared_file_owners={}, instance_id=order.instance_id)
                return super().run_member_execution(**kwargs)

            if order.role_id == "docs":
                content = "Draft"
                if order.rework_count == 2:
                    assert "Explain skipped browser tests" in order.rework_feedback
                    assert self.workspace.read_file("docs/guide.md") == "Draft"
                    content = "Browser tests require Playwright"
                self.workspace.write_file("docs/guide.md", content, write_scope=order.write_scope,
                                          shared_file_owners={}, instance_id=order.instance_id)
                delivery, evidence = super().run_member_execution(**kwargs)
                # Only the initial handoff reports the missing attestation. Updating
                # the local guide must preserve it even if the writer omits it.
                if order.rework_count == 1:
                    delivery.help_requests.append(m.HelpRequest(
                        request_id="license", work_order_id=order.order_id, from_instance_id=order.instance_id,
                        suggested_role_id="backend", needed_capability="source_verification",
                        discovered_dependency=DEPENDENCY, blocks_current_order=True))
                    delivery.unresolved_issues.append(DEPENDENCY)
                return delivery, evidence

            assert order.role_id == "qa" and not order.write_scope and "run_command" not in order.allowed_tools
            delivery, evidence = super().run_member_execution(**kwargs)
            check, = evidence
            check.spec_version = order.spec_version
            if self.workspace.read_file("backend/revision.txt") == "3":
                check.passed = False
                check.commands[0].exit_code = 1
                check.summary = "Both endpoints failed validation"
                for owner in OWNERS:
                    delivery.help_requests.append(m.HelpRequest(
                        request_id=f"QA-{owner}", work_order_id=order.order_id,
                        from_instance_id=order.instance_id, suggested_role_id=owner,
                        needed_capability="implementation", discovered_dependency=f"Fix {owner}",
                        blocks_current_order=True))
            return delivery, evidence

        def run_pm_review(self, **kwargs):
            report = super().run_pm_review(**kwargs)
            owners = [o for o in kwargs["work_orders"] if o.instance_id in OWNERS]
            count = owners[0].rework_count
            if count >= 4:
                return report
            check, = kwargs["evidence"]
            report.verdict = m.AuditVerdict.BLOCKED if count == 3 else m.AuditVerdict.CHANGES_REQUESTED
            report.rework_instructions = [
                m.ReworkInstruction(order_id=o.order_id, instance_id=o.instance_id, reason=f"Fix {o.instance_id}",
                                    required_changes=["Handle an empty response"], evidence_ids=[check.evidence_id])
                for o in owners]
            if with_docs and count in {0, 3}:
                writer = next(o for o in kwargs["work_orders"] if o.role_id == "docs")
                report.rework_instructions.append(m.ReworkInstruction(
                    order_id=writer.order_id, instance_id=writer.instance_id, reason="Guide incomplete",
                    required_changes=["Explain skipped browser tests" if count == 3 else "Document sources"]))
            return report

    monkeypatch.delenv("PM_AUTH_TOKEN", raising=False)
    monkeypatch.setattr(server, "probe_codex", lambda: SimpleNamespace(available=True, authenticated=True))
    monkeypatch.setattr(server, "codex_sandbox", lambda: True)
    monkeypatch.setattr("pm_orchestrator.harnesses.codex_sandbox", lambda: True)
    monkeypatch.setattr(server, "RoutingAgentRunner", Team)
    return calls


def grant(detail):
    return recovery.ExtraRework(
        review_id=detail.view.latest_review.review_id, snapshot_hash=detail.view.current_snapshot,
        order_ids=[o.order_id for o in detail.view.work_orders if o.instance_id in OWNERS])


def assert_limit_recovery(detail, extra):
    target, other = extra.order_ids
    single = extra.model_copy(update={"order_ids": [target]})
    plan = recovery.pending_rework(detail, extra.snapshot_hash, single)
    assert plan and set(plan.repairs) == {target} and set(plan.exhausted) == {other}
    assert not recovery.pending_rework(detail, "changed", single)
    for order in detail.view.work_orders:
        if order.order_id in extra.order_ids:
            assert order.rework_count == order.max_reworks == 2
            assert order.status == m.WorkOrderStatus.BLOCKED
            assert order.blocked_reason.startswith("达到返工上限：")

    for change in ("missing", "actor", "reason", "delivery"):
        invalid = detail.model_copy(deep=True)
        events = [e for e in invalid.events if e.payload.get("order_id") == target]
        block = next(e for e in reversed(events) if e.event_type == "work.blocked")
        if change == "missing":
            invalid.events.remove(block)
        elif change == "actor":
            block.actor = "someone-else"
        elif change == "reason":
            order = next(o for o in invalid.view.work_orders if o.order_id == target)
            order.blocked_reason = block.payload["reason"] = "拒绝越权写入"
        else:
            finished = next(e for e in reversed(events) if e.event_type == "work.finished")
            finished.payload["status"] = "blocked"
        assert recovery.pending_rework(invalid, extra.snapshot_hash, single) is None, change


@pytest.mark.parametrize("with_docs", [False, True], ids=["qa", "qa-and-docs"])
def test_new_qa_review_requires_fresh_grant_for_all_failed_dependencies(tmp_path, team, with_docs):
    with TestClient(server.create_app(tmp_path)) as client:
        created = client.post("/api/projects", json=dict(mode="live", project_id="qa-rework",
            user_request="List items", harness_config=dict(default_backend="codex"), sync=True))
        created.raise_for_status()
        result = client.post(URL + "/execute", json=dict(plan=created.json()["workflow"]["plan"], rework_limit=2, sync=True))
        result.raise_for_status()
        stopped = m.ProjectDetailResponse.model_validate(result.json())
        first = grant(stopped)
        assert not stopped.resume_available
        assert client.post(URL + "/resume", json={"sync": True}).status_code == 409
        assert_limit_recovery(stopped, first)
        result = client.post(URL + "/resume", json=dict(sync=True, extra_rework=first.model_dump()))
        result.raise_for_status()
        before = m.ProjectDetailResponse.model_validate(result.json())
        extra = grant(before)
        assert first.order_ids == extra.order_ids and first.snapshot_hash != extra.snapshot_hash
        assert first.review_id != extra.review_id and before.view.latest_review.verdict == m.AuditVerdict.BLOCKED
        qa = next(o for o in before.view.work_orders if o.role_id == "qa")
        assert qa.status == m.WorkOrderStatus.BLOCKED
        assert len(before.deliverables[-1].help_requests) == 2
        waits = {x.request.request_id: x for x in before.help_exchanges if x.request.work_order_id == qa.order_id}
        assert set(waits) == {"QA-backend", "QA-frontend"}
        assert all(item.status == "blocked" and item.reason for item in waits.values())
        if with_docs:
            docs = next(o for o in before.view.work_orders if o.role_id == "docs")
            assert docs.status == m.WorkOrderStatus.BLOCKED and docs.rework_count == 1
            assert DEPENDENCY in docs.blocked_reason
        failed, = [e for e in before.evidence if not e.stale]
        assert not failed.passed and failed.snapshot_hash == extra.snapshot_hash

    with TestClient(server.create_app(tmp_path)) as client:
        prior_calls = team.copy()
        assert client.post(URL + "/resume", json={"sync": True}).status_code == 409
        for invalid in [first.model_dump(), extra.model_dump() | {"review_id": first.review_id},
                        extra.model_dump() | {"snapshot_hash": first.snapshot_hash},
                        extra.model_dump() | {"order_ids": extra.order_ids[:1]},
                        extra.model_dump() | {"order_ids": [extra.order_ids[0], qa.order_id]}]:
            assert client.post(URL + "/resume", json=dict(sync=True, extra_rework=invalid)).status_code == 409
        assert team == prior_calls
        assert recovery.pending_rework(before, extra.snapshot_hash, extra)
        stale = before.model_copy(deep=True)
        next(e for e in stale.evidence if e.evidence_id == failed.evidence_id).stale = True
        assert recovery.pending_rework(stale, extra.snapshot_hash, extra) is None
        wrong_evidence = before.model_copy(deep=True)
        wrong_evidence.view.latest_review.rework_instructions[0].evidence_ids = ["unrelated"]
        assert recovery.pending_rework(wrong_evidence, extra.snapshot_hash, extra) is None
        forged = before.model_copy(deep=True)
        route = next(e for e in reversed(forged.events) if e.event_type == "help.routed")
        route.payload.update(target_order_id=extra.order_ids[0], target_instance_id=OWNERS[0])
        assert recovery.pending_rework(forged, extra.snapshot_hash, extra) is None

        body = dict(sync=True, extra_rework=extra.model_dump())
        result = client.post(URL + "/resume", json=body)
        result.raise_for_status()
        after = m.ProjectDetailResponse.model_validate(result.json())
        reopened = [e for e in after.events if e.event_type == "help.reopened"]
        assert len(reopened) == 2 and all(e.actor == "pm" for e in reopened)
        for event in reopened:
            item = waits[event.payload["request_id"]]
            assert event.payload["reason"] == item.reason
            assert event.payload["target_order_id"] == item.target_order_id
            assert event.payload["source_attempt_id"] == item.source_attempt_id
        assert all(x.status == "resolved" and "独立复验" in x.answer for x in after.help_exchanges
                   if x.request.work_order_id == qa.order_id)
        expected = [("backend", 4), ("frontend", 4)]
        if with_docs:
            expected.append(("writer", 2))
            assert (tmp_path / "docs/guide.md").read_text() == "Browser tests require Playwright"
            delivered = next(d for d in reversed(after.deliverables) if d.role_id == "docs")
            assert DEPENDENCY in delivered.unresolved_issues
            assert delivered.help_requests == next(d for d in reversed(before.deliverables)
                                                    if d.role_id == "docs").help_requests
            assert after.view.status == "blocked" and not after.view.code_accepted
            assert next(x for x in after.help_exchanges if x.request.request_id == "license").status == "blocked"
        assert team[len(prior_calls):] == [*expected, ("qa", 0)]
        for order in after.view.work_orders:
            if order.instance_id in OWNERS:
                assert order.max_reworks == order.rework_count == 4
                assert order.write_scope == [f"{order.instance_id}/**"]
            elif order.role_id == "docs":
                assert order.rework_count == order.max_reworks == 2
                assert order.status == m.WorkOrderStatus.BLOCKED and DEPENDENCY in order.blocked_reason
            else:
                assert not order.write_scope and "run_command" not in order.allowed_tools
        assert after.view.current_snapshot != extra.snapshot_hash
        assert next(e for e in after.evidence if e.evidence_id == failed.evidence_id).stale
        current, = [e for e in after.evidence if not e.stale]
        assert current.passed and current.produced_by == qa.instance_id
        assert current.snapshot_hash == after.view.current_snapshot
        assert client.post(URL + "/resume", json=body).status_code == 409


@pytest.mark.parametrize("with_docs", [False])
def test_pm_can_return_a_failed_submitted_qa_check_only_with_explicit_grant(tmp_path, team, monkeypatch):
    class SubmittedQA(server.RoutingAgentRunner):
        def run_member_execution(self, **kwargs):
            delivery, evidence = super().run_member_execution(**kwargs)
            if delivery.role_id == "qa" and self.workspace.read_file("frontend/revision.txt") == "1":
                # The suite passed, but QA identified a missing validation case.
                evidence[0].passed = False
            return delivery, evidence

        def run_pm_review(self, **kwargs):
            report = DemoRunner.run_pm_review(self, **kwargs)
            target = next(o for o in kwargs["work_orders"] if o.instance_id == "frontend")
            if target.rework_count < 2:
                report.verdict = (m.AuditVerdict.BLOCKED if target.rework_count
                                  else m.AuditVerdict.CHANGES_REQUESTED)
                report.criteria_statuses[0].status = "failed"
                report.rework_instructions = [m.ReworkInstruction(
                    order_id=target.order_id, instance_id=target.instance_id, reason="Invalid result",
                    required_changes=["Validate amount"], evidence_ids=[kwargs["evidence"][-1].evidence_id])]
            return report

    monkeypatch.setattr(server, "RoutingAgentRunner", SubmittedQA)
    with TestClient(server.create_app(tmp_path)) as client:
        created = client.post("/api/projects", json=dict(mode="live", project_id="qa-rework",
            user_request="List items", harness_config=dict(default_backend="codex"), sync=True))
        plan = created.raise_for_status().json()["workflow"]["plan"]
        result = client.post(URL + "/execute", json=dict(plan=plan, rework_limit=1, sync=True))
        before = m.ProjectDetailResponse.model_validate(result.raise_for_status().json())
        review = before.view.latest_review
        assert review.verdict == m.AuditVerdict.BLOCKED and not before.resume_available
        assert all(o.status == m.WorkOrderStatus.AWAITING_REVIEW for o in before.view.work_orders)
        target = review.rework_instructions[0].order_id
        assert before.extra_rework_order_ids == [target]
        assert client.post(URL + "/resume", json={"sync": True}).status_code == 409
        for change in ("dependency", "criterion", "evidence", "stale", "commands", "actor"):
            invalid = before.model_copy(deep=True)
            if change == "dependency":
                next(o for o in invalid.view.work_orders if o.role_id == "qa").dependencies.remove(target)
            elif change == "criterion":
                invalid.view.latest_review.criteria_statuses[0].evidence_ids = []
            elif change == "evidence":
                invalid.view.latest_review.rework_instructions[0].evidence_ids = ["unrelated"]
            elif change == "stale":
                invalid.evidence[-1].stale = True
            elif change == "commands":
                invalid.evidence[-1].commands = []
            else:
                invalid.deliverables[-1].instance_id = "other"
            assert not recovery.available_rework(invalid, review.snapshot_hash), change
        start = len(team)
        extra = dict(review_id=review.review_id, snapshot_hash=review.snapshot_hash, order_ids=[target])
        after = client.post(URL + "/resume", json=dict(sync=True, extra_rework=extra)).raise_for_status().json()
        assert team[start:] == [("frontend", 2), ("qa", 0)]
        assert after["view"]["code_accepted"] and not after["extra_rework_order_ids"]


@pytest.mark.parametrize("with_docs,resume", [(False, False), (False, True)], ids=["automatic", "saved"])
def test_static_qa_request_repairs_only_its_provider_before_readonly_recheck(tmp_path, monkeypatch, team, resume):
    tools = []

    class StaticQA(server.RoutingAgentRunner):
        def run_member_execution(self, **kwargs):
            order = kwargs["work_order"]
            delivery, evidence = super().run_member_execution(**kwargs)
            if order.role_id == "qa":
                tools.append(order.allowed_tools.copy())
                check, = evidence
                check.check_kind, check.commands = "static_inspection", []
                if len(tools) == 1:
                    check.passed = False
                    delivery.help_requests.append(m.HelpRequest(
                        request_id="focus", work_order_id=order.order_id, from_instance_id=order.instance_id,
                        suggested_role_id="frontend", needed_capability="implementation",
                        discovered_dependency="Lost focus", blocks_current_order=True))
                else:
                    assert "Recheck focus" in order.rework_feedback
                    assert self.workspace.read_file("frontend/revision.txt") == "1"
            return delivery, evidence

        def run_pm_review(self, **kwargs):
            report = DemoRunner.run_pm_review(self, **kwargs)
            check, = kwargs["evidence"]
            if not check.passed:
                report.verdict = m.AuditVerdict.CHANGES_REQUESTED
                report.rework_instructions = [
                    m.ReworkInstruction(order_id=o.order_id, instance_id=o.instance_id, reason="Lost focus",
                        required_changes=["Recheck focus" if o.role_id == "qa" else "Restore focus"],
                        evidence_ids=[check.evidence_id])
                    for o in kwargs["work_orders"] if o.instance_id in {"frontend", "qa"}]
            return report

    monkeypatch.setattr(server, "RoutingAgentRunner", StaticQA)
    with TestClient(server.create_app(tmp_path)) as client:
        created = client.post("/api/projects", json=dict(mode="live", project_id="qa-rework",
            user_request="List items", harness_config=dict(default_backend="codex"), sync=True))
        created.raise_for_status()
        with monkeypatch.context() as old:
            if resume:
                old.setattr(PMOrchestrator, "_schedule_rework", lambda *args: False)
            result = client.post(URL + "/execute", json=dict(plan=created.json()["workflow"]["plan"], rework_limit=2, sync=True))
            result.raise_for_status()
    if resume:
        with TestClient(server.create_app(tmp_path)) as client:
            before = m.ProjectDetailResponse.model_validate(client.get(URL).json())
            snapshot = before.view.current_snapshot
            assert recovery.pending_rework(before, snapshot)
            provider, qa = before.view.latest_review.rework_instructions
            provider_only = before.model_copy(deep=True)
            provider_only.view.latest_review.rework_instructions = [provider]
            plan = recovery.pending_rework(provider_only, snapshot)
            assert set(plan.repairs) == {provider.order_id} and plan.reverify == {qa.order_id}
            missing = before.model_copy(deep=True)
            missing.view.latest_review.rework_instructions = [qa]
            assert recovery.pending_rework(missing, snapshot) is None
            capped = provider_only.model_copy(deep=True)
            target = next(o for o in capped.view.work_orders if o.order_id == provider.order_id)
            target.rework_count = target.max_reworks
            extra = recovery.ExtraRework(review_id=capped.view.latest_review.review_id,
                                          snapshot_hash=snapshot, order_ids=[provider.order_id])
            assert recovery.pending_rework(capped, snapshot) is None
            assert recovery.available_rework(capped, snapshot) == [provider.order_id]
            plan = recovery.pending_rework(capped, snapshot, extra)
            assert set(plan.repairs) == {provider.order_id} and plan.reverify == {qa.order_id}
            for change in ("writable", "snapshot", "route", "evidence"):
                invalid = capped.model_copy(deep=True)
                if change == "writable":
                    orders = {o.order_id: o for o in invalid.view.work_orders}
                    orders[qa.order_id].allowed_tools.append("run_command")
                elif change == "snapshot":
                    invalid.evidence[0].snapshot_hash = "other"
                elif change == "evidence":
                    invalid.view.latest_review.rework_instructions[0].evidence_ids = ["unrelated"]
                else:
                    route = next(e for e in reversed(invalid.events) if e.event_type == "help.routed")
                    route.payload["target_order_id"] = "other"
                assert recovery.pending_rework(invalid, snapshot, extra) is None, change
                assert not recovery.available_rework(invalid, snapshot), change
            unrelated = before.model_copy(deep=True)
            unrelated.view.latest_review.rework_instructions[0].evidence_ids = ["unrelated"]
            assert recovery.pending_rework(unrelated, snapshot) is None
            before.evidence[0].stale = True
            assert recovery.pending_rework(before, snapshot) is None
            result = client.post(URL + "/resume", json={"sync": True})
            result.raise_for_status()
    after = m.ProjectDetailResponse.model_validate(result.json())
    assert after.view.code_accepted and after.view.status == "completed"
    assert team == [("backend", 0), ("frontend", 0), ("qa", 0), ("frontend", 1), ("qa", 1)]
    assert len(tools) == 2 and tools[0] == tools[1] and tools[0]
    failed, passed = after.evidence
    assert failed.stale and passed.passed and not passed.stale
    assert failed.snapshot_hash != passed.snapshot_hash == after.view.current_snapshot


@pytest.mark.parametrize("with_docs,resume", [(False, False), (False, True)], ids=["automatic", "saved"])
def test_exhausted_qa_stays_blocked_while_provider_repairs(tmp_path, monkeypatch, team, resume):
    class CappedQA(server.RoutingAgentRunner):
        def run_member_execution(self, **kwargs):
            order = kwargs["work_order"]
            delivery, evidence = super().run_member_execution(**kwargs)
            if order.role_id == "qa":
                check, = evidence
                check.check_kind, check.commands, check.passed = "static_inspection", [], False
                if order.rework_count == order.max_reworks:
                    delivery.help_requests.append(m.HelpRequest(
                        request_id="reset", work_order_id=order.order_id, from_instance_id=order.instance_id,
                        suggested_role_id="frontend", needed_capability="implementation",
                        discovered_dependency="Inactive panel after reset", blocks_current_order=True))
            return delivery, evidence

        def run_pm_review(self, **kwargs):
            report = DemoRunner.run_pm_review(self, **kwargs)
            orders = {o.instance_id: o for o in kwargs["work_orders"]}
            if orders["frontend"].rework_count:
                return report
            qa = orders["qa"]
            owner = qa if qa.rework_count < qa.max_reworks else orders["frontend"]
            report.verdict = m.AuditVerdict.CHANGES_REQUESTED
            report.rework_instructions = [m.ReworkInstruction(
                order_id=owner.order_id, instance_id=owner.instance_id, reason="Panel reset",
                required_changes=["Check reset" if owner is qa else "Fix reset"],
                evidence_ids=[kwargs["evidence"][-1].evidence_id])]
            return report

    monkeypatch.setattr(server, "RoutingAgentRunner", CappedQA)
    schedule = PMOrchestrator._schedule_rework

    def stop_after_finding(self, pid, orders, plan):
        if any(o.role_id == "qa" and o.status == m.WorkOrderStatus.BLOCKED for o in orders):
            return False
        return schedule(self, pid, orders, plan)

    with TestClient(server.create_app(tmp_path)) as client:
        created = client.post("/api/projects", json=dict(mode="live", project_id="qa-rework",
            user_request="List items", harness_config=dict(default_backend="codex"), sync=True))
        created.raise_for_status()
        with monkeypatch.context() as legacy:
            if resume:
                legacy.setattr(PMOrchestrator, "_schedule_rework", stop_after_finding)
            result = client.post(URL + "/execute", json=dict(plan=created.json()["workflow"]["plan"], rework_limit=2, sync=True))
            result.raise_for_status()
        if resume:
            before = m.ProjectDetailResponse.model_validate(client.get(URL).json())
            assert before.resume_available
            snapshot = before.view.current_snapshot
            plan = recovery.pending_rework(before, snapshot)
            repair, = before.view.latest_review.rework_instructions
            assert set(plan.repairs) == {repair.order_id} and not plan.reverify
            assert not recovery.pending_rework(before, "changed")
            for evidence in before.evidence:
                evidence.stale = True
            assert not recovery.pending_rework(before, snapshot)
            result = client.post(URL + "/resume", json={"sync": True})
            result.raise_for_status()
        after = m.ProjectDetailResponse.model_validate(result.json())
        assert team == [("backend", 0), ("frontend", 0), ("qa", 0), ("qa", 1), ("qa", 2), ("frontend", 1)]
        qa = next(o for o in after.view.work_orders if o.role_id == "qa")
        assert qa.rework_count == qa.max_reworks == 2 and qa.status == m.WorkOrderStatus.BLOCKED
        assert "Inactive panel after reset" in qa.blocked_reason
        assert not any(e.event_type == "work.reverify" for e in after.events)
        wait, = after.help_exchanges
        assert wait.status == "blocked" and wait.reason == qa.blocked_reason and not wait.target_attempt_id
        assert not any(e.event_type in {"help.reopened", "help.received"} for e in after.events)
        assert after.evidence and all(e.stale for e in after.evidence)
        assert after.view.status == "blocked" and not after.view.code_accepted
        assert client.post(URL + "/resume", json={"sync": True}).status_code == 409
