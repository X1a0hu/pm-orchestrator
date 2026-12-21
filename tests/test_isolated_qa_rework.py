"""Isolated QA commands can drive ordinary PM repair and retain their original authority."""

import json

import pytest

from pm_orchestrator import handoff, models as m, recovery, rework
from pm_orchestrator.features import FeatureSettings
from pm_orchestrator.interfaces import LLMChatResponse, ToolCallRequest
from pm_orchestrator.orchestrator import create_orchestrator


CHECK = "grep -qx good a.txt"


class Team:
    def __init__(self):
        self.verdict = None
        self.bad_attempts = 1
        self.verification = False
        self.reply = None
        self.issues = []
        self.review_inputs = []
        self.calls = []
        self.report_only = False
        self.dev_tools = []

    def chat_with_tools(self, messages, tools, *, model):
        if len(messages) > 2:
            return LLMChatResponse(model=model)
        order = json.loads(messages[1]["content"])["work_order"]
        actor = order["instance_id"]
        self.calls.append((actor, model))
        if actor == "docs":
            return LLMChatResponse(model=model)
        if actor == "qa":
            assert not order["write_scope"] and order["allowed_environments"] == ["isolated"]
            assert set(order["allowed_tools"]) == {"read_file", "run_command"} and not order.get("answer_for")
            tool = ToolCallRequest("check", "run_command", dict(command=CHECK))
        else:
            count = order["rework_count"]
            text = "good" if count >= self.bad_attempts else f"bad-{count}"
            tool = ToolCallRequest("write", "write_file", dict(relative_path="a.txt", content=text))
            if self.report_only:
                self.dev_tools.append(order["allowed_tools"])
                calls = [tool]
                if "run_command" in order["allowed_tools"]:
                    calls.append(ToolCallRequest("self", "run_command", dict(command="test -f a.txt")))
                return LLMChatResponse(model=model, tool_calls=calls)
        return LLMChatResponse(model=model, tool_calls=[tool])

    def complete_json(self, messages, schema, *, model):
        data = json.loads(messages[1]["content"])
        if schema is m.ReviewReport:
            self.review_inputs.append(data)
            assert model == "reviewer"
            check, = data["evidence"]
            dev = next(o for o in data["work_orders"] if o["instance_id"] == "dev")
            verdict = self.verdict if dev["rework_count"] and self.verdict else "changes_requested"
            repairs = [] if check["passed"] else [dict(order_id=dev["order_id"], instance_id="dev",
                reason="Incorrect line", required_changes=["Use good"], evidence_ids=[check["evidence_id"]])]
            return schema(review_id="pm", project_id="p", spec_version=1, snapshot_hash=data["current_snapshot"],
                summary="checked", verdict="accepted" if check["passed"] else verdict, rework_instructions=repairs,
                criteria_statuses=[dict(criterion_id="A", status="verified" if check["passed"] else "failed")])
        order = data["work_order"]
        failed = order["instance_id"] == "qa" and data["commands"][0]["exit_code"] != 0
        requests = [] if not failed else [dict(request_id=f"check-{len(self.calls)}", work_order_id=order["order_id"],
            from_instance_id="qa", suggested_role_id="dev", needed_capability="implementation",
            discovered_dependency="Incorrect line", blocks_current_order=True)]
        if failed and self.issues:
            requests = [requests[0] | dict(request_id=f"qa-{i}", discovered_dependency=issue,
                                          needed_capability="implementation token=hiddenCapability")
                        for i, issue in enumerate(self.issues, 1)]
        if self.report_only:
            requests = []
        replies = []
        if order["instance_id"] == "docs":
            requests = [dict(request_id="license", work_order_id=order["order_id"], from_instance_id="docs",
                suggested_role_id="dev", needed_capability="source_verification", discovered_dependency="Missing license")]
        if self.verification and order["instance_id"] == "dev" and not order["rework_count"]:
            self.dev = order["order_id"]
            requests = [dict(request_id="verify", work_order_id=self.dev, from_instance_id="dev",
                suggested_role_id="qa", needed_capability="independent_verification", discovered_dependency="Check the line")]
        if failed and self.reply:
            replies = [dict(request_id="other" if self.reply == "wrong" else "verify", work_order_id=self.dev,
                answer="Declined", resolved=False)]
        return schema(summary="checked", criteria_claimed=["A"], verification_passed=not failed, help_requests=requests,
                      help_replies=replies)


@pytest.fixture
def project(tmp_path):
    yield from _project(tmp_path, Team())


def _project(tmp_path, team, *, two_writers=False):
    config = m.ProjectHarnessConfig(default_model="writer", role_bindings={
        k: dict(backend="custom_api", model="reviewer") for k in ("qa", "pm")})
    pm = create_orchestrator(tmp_path, llm=team, harness_config=config, features=FeatureSettings.full())
    snapshot = pm.workspace.compute_snapshot()
    with pm.store as store:
        store.create_project("p", "write good", snapshot, harness_config=config, workspace_path=str(tmp_path))
        paths = ["a.txt", "b.txt"] if two_writers else ["a.txt"]
        plan = m.DraftPlan(revision=1, token="approved", snapshot=snapshot, content="write good", write_scope=paths)
        store.save_workflow("p", m.Workflow(mode="execute", revision=1, plan=plan, rework_limit=1))
        pm._event("p", "plan.confirmed", revision=1, scope=plan.write_scope, snapshot=snapshot, lightweight=False)
        pm.workspace.authorized_scope = plan.write_scope
        brief = m.RequirementBrief(project_id="p", summary="write", user_request="write good", selected_members=[
            dict(instance_id="dev", role_id="implementer", rationale="write", write_scope=["a.txt"],
                 deliverable_owner_for=["A"]),
            dict(instance_id="qa", role_id="qa", rationale="check", allowed_tools=["read_file", "run_command"],
                 allowed_environments=["isolated"])],
            acceptance_criteria=[dict(id="A", description="line is good", verifiable_by="qa")])
        if two_writers:
            brief.selected_members.insert(1, m.RoleAssignment(instance_id="dev2", role_id="implementer", rationale="second",
                write_scope=["b.txt"], deliverable_owner_for=["B"]))
            brief.acceptance_criteria.append(m.AcceptanceCriterion(id="B", description="line is ok", verifiable_by="qa"))
        spec = m.UnifiedSpec(project_id="p", status="locked", version=1, summary="write",
            clauses=[dict(clause_id="c", owner_instance_id="dev", title="write", details="write good")],
            acceptance_criteria=brief.acceptance_criteria)
        store.save_brief(brief)
        store.save_spec(spec)
        pm._create_orders(brief, spec, brief.selected_members)
        yield pm, brief, spec, team
    pm.runner.close()


@pytest.mark.parametrize("allowed", [True, False])
def test_extra_attempt_keeps_original_tools_after_review_limit_only(project, allowed):
    pm, brief, spec, team = project
    team.report_only, team.bad_attempts = True, 2
    dev, _ = pm._active_orders("p")
    dev.allowed_commands, dev.allowed_environments = ["test -f a.txt"] if allowed else [], ["isolated"]
    if not allowed:
        dev.allowed_tools.remove("run_command")
    pm.store.save_work_order(dev)
    pm._advance(brief, spec)
    before = pm.store.get_project_detail("p")
    paused, qa = before.view.work_orders
    assert paused.status == "blocked" and paused.blocked_reason.startswith("达到返工上限")
    assert qa.status == "awaiting_review" and not before.help_exchanges
    extra = recovery.ExtraRework(review_id=before.view.latest_review.review_id, snapshot_hash=before.view.current_snapshot,
                                 order_ids=[dev.order_id])
    assert recovery.pending_rework(before, extra.snapshot_hash, extra)
    for change in ("extra_tool", "wrong_finish", "approval", "command", "environment", "open_grant", "interrupted",
                   "scope", "removed_receipt", "reviewed_attempt"):
        wrong = before.model_copy(deep=True)
        writer = wrong.view.work_orders[0]
        grant = next(g for g in wrong.grants if g.attempt_id == writer.attempt_id)
        if change == "extra_tool":
            writer.allowed_tools.append("deploy_release" if allowed else "run_command")
        elif change == "wrong_finish":
            finished = next(e for e in reversed(wrong.events) if e.actor == "dev" and e.event_type == "work.finished")
            finished.payload["attempt_id"] = "other"
        elif change == "command":
            writer.allowed_commands = None
        elif change == "environment":
            writer.allowed_environments.append("production")
        elif change == "open_grant":
            grant.revoked_at = ""
        elif change == "interrupted":
            grant.reason = "blocked"
        elif change == "scope":
            writer.read_scope = ["a.txt"]
        elif change == "removed_receipt":
            wrong.grants.remove(grant)
        elif change == "reviewed_attempt":
            wrong.view.latest_review.reviewed_attempts[dev.order_id] = "other"
        else:
            wrong.approval_requests.append(m.ApprovalRequest(approval_id="op", project_id="p", work_order_id=dev.order_id,
                requested_by="dev", operation="release", target_environment="production", artifact_version=extra.snapshot_hash,
                diff_summary="publish", impact="release", rollback_plan="restore", expires_at="2030-01-01", status="rejected"))
        assert not recovery.pending_rework(wrong, extra.snapshot_hash, extra), change
    recovery.resume(pm, "p", extra=extra)
    after = pm.store.get_project_detail("p")
    assert after.view.code_accepted and ["run_command" in tools for tools in team.dev_tools] == [allowed] * 3
    assert all(tools == dev.allowed_tools for tools in team.dev_tools)
    grants = [g for g in after.grants if g.order_id == dev.order_id]
    assert len({g.attempt_id for g in grants}) == 3 and all(g.revoked_at and g.allowed_commands == dev.allowed_commands
        and g.allowed_environments == ["isolated"] and g.write_scope == ["a.txt"] for g in grants)
    commands = next(d for d in reversed(after.deliverables) if d.order_id == dev.order_id).self_check_commands
    if allowed:
        command, = commands
        assert command.sandboxed and command.exit_code == 0 and command.attempt_id == grants[-1].attempt_id
    else:
        assert not commands
    assert not after.approval_requests and not after.external_operations


class TwoWriters:
    def __init__(self):
        self.case = "pass"
        self.calls, self.writers = [], {}
        self.b_repairs = 1

    def chat_with_tools(self, messages, tools, *, model):
        if len(messages) > 2:
            return LLMChatResponse(model=model)
        order = json.loads(messages[1]["content"])["work_order"]
        actor = order["instance_id"]
        self.calls.append(actor)
        if actor != "qa":
            self.writers[actor] = order["order_id"]
            value = ("good" if order["rework_count"] else "bad") if actor == "dev" else "ok"
            if self.case == "alternating" and actor == "dev2" and order["rework_count"]:
                value = "updated" if order["rework_count"] >= self.b_repairs else "partial"
            calls = [ToolCallRequest("write", "write_file", dict(relative_path=order["write_scope"][0], content=value))]
        else:
            calls = [ToolCallRequest("a", "run_command", dict(command=CHECK, criteria_ids=["A"]))]
            if self.case != "missing" or self.calls.count("qa") > 1:
                bad = (self.case, self.calls.count("qa")) in {("failed_b", 1), ("retry_fails", 2)}
                check = "grep -qx bad b.txt" if bad else "grep -qx ok b.txt"
                if self.case == "alternating" and self.calls.count("qa") > 1:
                    check = "grep -qx updated b.txt"
                calls.append(ToolCallRequest("b", "run_command", dict(command=check, criteria_ids=["B"])))
        return LLMChatResponse(model=model, tool_calls=calls)

    def complete_json(self, messages, schema, *, model):
        data = json.loads(messages[1]["content"])
        if schema is m.ReviewReport:
            cid = "B" if self.case == "alternating" and self.calls.count("qa") > 1 else "A"
            target = "dev2" if cid == "B" else "dev"
            check = next(e for e in data["evidence"] if cid in e["criteria_ids"])
            failed = not check["passed"]
            repairs = [dict(order_id=self.writers[target], instance_id=target, reason=f"bad {cid}",
                       required_changes=[f"Fix {cid}"], evidence_ids=[check["evidence_id"]])] if failed else []
            return schema(review_id="pm", project_id="p", spec_version=1, snapshot_hash=data["current_snapshot"],
                summary="checked", verdict="changes_requested" if failed else "accepted", rework_instructions=repairs,
                criteria_statuses=[dict(criterion_id=key, status="failed" if failed and key == cid else "verified")
                                   for key in ("A", "B")])
        order = data["work_order"]
        actor = order["instance_id"]
        requests, replies, passed = [], [], True
        if actor != "qa" and not order["rework_count"]:
            requests.append(dict(request_id=f"verify-{actor}", work_order_id=order["order_id"], from_instance_id=actor,
                suggested_role_id="qa", needed_capability="independent_verification", discovered_dependency="Check"))
        elif actor == "qa" and data["commands"][0]["exit_code"]:
            passed = self.case != "aggregate"
            requests.append(dict(request_id="fix-dev", work_order_id=order["order_id"], from_instance_id="qa",
                suggested_role_id="dev", needed_capability="implementation", discovered_dependency="Fix A"))
            if self.case == "refusal":
                replies = [dict(request_id=f"verify-{a}", work_order_id=self.writers[a], answer="Checked" if a == "dev"
                                else "Declined", resolved=a == "dev") for a in ("dev", "dev2")]
        elif actor == "qa" and self.case == "alternating" and data["commands"][1]["exit_code"]:
            requests.append(dict(request_id=f"fix-dev2-{len(self.calls)}", work_order_id=order["order_id"], from_instance_id="qa",
                suggested_role_id="dev2", needed_capability="implementation", discovered_dependency="Fix B"))
        return schema(summary="checked", criteria_claimed=order["criteria_ids"], verification_passed=passed,
                      help_requests=requests, help_replies=replies)


@pytest.fixture
def two_writers(tmp_path):
    yield from _project(tmp_path, TwoWriters(), two_writers=True)


@pytest.mark.parametrize("b_repairs", [1, 2])
def test_partial_repair_can_switch_owners_while_preserving_original_requests(two_writers, b_repairs):
    pm, brief, spec, team = two_writers
    team.case, team.b_repairs = "alternating", b_repairs
    pm._advance(brief, spec)
    if b_repairs == 2:
        paused = pm.store.get_project_detail("p")
        extra = recovery.ExtraRework(review_id=paused.view.latest_review.review_id,
            snapshot_hash=paused.view.current_snapshot, order_ids=[team.writers["dev2"]])
        recovery.resume(pm, "p", extra=extra)
    after = pm.store.get_project_detail("p")
    assert team.calls == ["dev", "dev2", "qa", "dev", "qa"] + ["dev2", "qa"] * b_repairs
    owner = next(o for o in after.view.work_orders if o.instance_id == "dev")
    reopened = [e for e in after.events if e.event_type == "help.reopened" and e.payload["request_id"] == "verify-dev"
                and e.payload.get("unchanged_evidence_ids")]
    assert [e.payload["owner_attempt_id"] for e in reopened] == [owner.attempt_id] * b_repairs
    for req in after.help_exchanges:
        assert req.status == "resolved", req.request.request_id
        if req.verification:
            first = next(d for d in after.deliverables if d.order_id == req.request.work_order_id)
            assert req.source_attempt_id == first.attempt_id
            assert req.target_attempt_id == after.evidence[-1].attempt_id
            assert req.evidence_ids == [after.evidence[-1].evidence_id]
    assert after.view.code_accepted


@pytest.mark.parametrize("case", ["pass", "resume", "aggregate", "refusal", "missing", "failed_b", "retry_fails",
                                  "old_attempt", "other_qa", "other_issue", "stale_b", "scope", "rejected"])
def test_partial_qa_repair_rechecks_other_verification_without_replaying_its_owner(two_writers, case, monkeypatch):
    pm, brief, spec, team = two_writers
    team.case = case
    if case in {"pass", "aggregate", "refusal", "missing", "failed_b", "retry_fails"}:
        pm._advance(brief, spec)
    else:
        with monkeypatch.context() as pause:
            pause.setattr(pm, "_schedule_rework", lambda *args: False)
            pm._advance(brief, spec)
        verify = next(i for i in pm.store.list_help_exchanges("p") if i.request.request_id == "verify-dev2")
        if case == "old_attempt":
            verify.source_attempt_id = "unrelated"
        elif case == "other_qa":
            verify.target_instance_id = "another"
        elif case == "other_issue":
            verify.request.discovered_dependency = "Different check"
        elif case == "rejected":
            handoff.reject(pm, verify, "Declined")
        elif case == "stale_b":
            proof = next(e for e in pm.store.list_evidence("p") if "B" in e.criteria_ids)
            proof.stale = True
            pm.store.save_evidence(proof)
        elif case == "scope":
            writer = pm.store.get_work_order(verify.request.work_order_id)
            writer.read_scope = ["b.txt"]
            pm.store.save_work_order(writer)
        if case in {"old_attempt", "other_qa", "other_issue"}:
            pm.store.save_help_exchange(verify)
        recovery.resume(pm, "p")
    after = pm.store.get_project_detail("p")
    assert team.calls.count("dev2") == 1 and team.calls[-2:] == ["dev", "qa"]
    exchanges = {i.request.request_id: i for i in after.help_exchanges}
    assert exchanges["fix-dev"].status == exchanges["verify-dev"].status == "resolved"
    other = exchanges["verify-dev2"]
    matched = case in {"pass", "aggregate", "resume"}
    assert after.view.code_accepted == matched
    events = [e for e in after.events if e.event_type == "help.reopened" and e.payload["request_id"] == "verify-dev2"]
    if matched:
        assert len(events) == 1 and events[0].actor == "pm"
        assert events[0].payload["repair_order_id"] == team.writers["dev"]
        assert events[0].payload["unchanged_evidence_ids"] == [next(e.evidence_id for e in after.evidence
            if "B" in e.criteria_ids and e.stale)]
        assert other.status == "resolved" and other.target_attempt_id == after.evidence[-1].attempt_id
        assert other.evidence_ids == [after.evidence[-1].evidence_id]
        assert other.source_attempt_id == next(d.attempt_id for d in after.deliverables if d.instance_id == "dev2")
        assert other.snapshot_hash == after.view.current_snapshot
    elif case == "retry_fails":
        assert len(events) == 1 and other.status != "resolved"
        assert other.target_attempt_id == after.evidence[-1].attempt_id and not after.evidence[-1].passed
    else:
        assert other.status == "blocked" and not events


@pytest.mark.parametrize("verdict", [None, "changes_requested", "blocked"])
def test_repair_and_extra_rework_use_real_failed_command_and_reverify(project, verdict):
    pm, brief, spec, team = project
    team.verdict = verdict
    team.bad_attempts = 2 if verdict else 1
    pm._advance(brief, spec)
    if verdict:
        before = pm.store.get_project_detail("p")
        dev, qa = before.view.work_orders
        report = before.view.latest_review
        assert dev.rework_count == dev.max_reworks == 1 and qa.status == "blocked"
        assert report.verdict == verdict and not recovery.pending_rework(before, report.snapshot_hash)
        assert recovery.available_rework(before, report.snapshot_hash) == [dev.order_id]
        extra = recovery.ExtraRework(review_id=report.review_id, snapshot_hash=report.snapshot_hash,
                                     order_ids=[dev.order_id])
        plan = recovery.pending_rework(before, report.snapshot_hash, extra)
        assert plan.reverify == {qa.order_id} and set(plan.repairs) == {dev.order_id}
        recovery.resume(pm, "p", extra=extra)
    after = pm.store.get_project_detail("p")
    assert after.view.code_accepted and pm.workspace.read_file("a.txt") == "good"
    rounds = 3 if verdict else 2
    assert team.calls == [("dev", "writer"), ("qa", "reviewer")] * rounds
    assert len(after.help_exchanges) == rounds - 1 and all(i.status == "resolved" for i in after.help_exchanges)
    assert len(after.evidence) == rounds and all(e.stale for e in after.evidence[:-1])
    assert after.evidence[-1].passed and after.evidence[-1].snapshot_hash == after.view.current_snapshot
    for evidence in after.evidence:
        receipt, = evidence.commands
        assert receipt.command == CHECK and receipt.sandboxed and receipt.environment == "isolated"
        assert receipt.attempt_id == evidence.attempt_id and receipt.exit_code == int(not evidence.passed)
        grant, = [g for g in after.grants if g.attempt_id == receipt.attempt_id]
        assert not grant.write_scope and grant.allowed_environments == ["isolated"] and grant.revoked_at
    if verdict:
        assert recovery.pending_rework(after, report.snapshot_hash, extra) is None


INVALID_AUTHORITY = [dict(allowed_environments=value) for value in (None, [], ["local"], ["isolated", "production"])] + [
    dict(write_scope=["a.txt"]), dict(allowed_tools=[]), dict(allowed_commands=[]),
    dict(allowed_tools=["run_command", "write_file"]), dict(allowed_tools=["run_command", "deploy_release"]),
    dict(answer_for="another"), dict(role_id="security"), dict(phase=m.Phase.EXECUTION)]


def test_resume_binds_isolated_qa_authority_attempt_and_receipts(project, monkeypatch):
    pm, brief, spec, _ = project
    qa = pm._active_orders("p")[-1]
    qa.allowed_commands, qa.read_scope = [CHECK], ["a.txt"]
    pm.store.save_work_order(qa)
    with monkeypatch.context() as pause:
        pause.setattr(pm, "_schedule_rework", lambda *args: False)
        pm._advance(brief, spec)
    before = pm.store.get_project_detail("p")
    dev, qa = before.view.work_orders
    snapshot = before.view.current_snapshot
    pending = recovery.pending_rework(before, snapshot)
    assert pending.reverify == {qa.order_id} and set(pending.repairs) == {dev.order_id}
    for change in [*INVALID_AUTHORITY, dict(allowed_commands=["pytest"]), dict(attempt_id="another"),
                   dict(allowed_commands=None), dict(allowed_commands=[CHECK, "echo omitted"]), dict(read_scope=None),
                   dict(allowed_tools=[*qa.allowed_tools, "diff_file"])]:
        wrong = before.model_copy(deep=True)
        wrong.view.work_orders[1] = qa.model_copy(update=change)
        assert not recovery.pending_rework(wrong, snapshot), change
    for change in [dict(attempt_id="other"), dict(revoked_at=""), dict(reason="interrupted")]:
        wrong = before.model_copy(deep=True)
        wrong.grants[-1] = wrong.grants[-1].model_copy(update=change)
        assert not recovery.pending_rework(wrong, snapshot), change
    for change in [dict(sandboxed=False), dict(environment="dev"), dict(attempt_id="prior"),
                   dict(snapshot_hash="wrong"), dict(verification_eligible=False), dict(criteria_ids=["other"])]:
        wrong = before.model_copy(deep=True)
        receipt = wrong.evidence[-1].commands[0].model_copy(update=change)
        wrong.evidence[-1].commands = wrong.deliverables[-1].self_check_commands = [receipt]
        assert not recovery.pending_rework(wrong, snapshot), change
    for event, field in [("work.started", "attempt_id"), ("work.finished", "snapshot"), ("help.routed", "request_id")]:
        wrong = before.model_copy(deep=True)
        next(e for e in wrong.events if e.actor == "qa" and e.event_type == event).payload[field] = "other"
        assert not recovery.pending_rework(wrong, snapshot), event
    for change in [dict(stale=True), dict(inconclusive=True), dict(order_id="other"), dict(attempt_id="old"),
                   dict(model_identity=None), dict(artifact_version="old"), dict(commands=[])]:
        wrong = before.model_copy(deep=True)
        wrong.evidence[-1] = wrong.evidence[-1].model_copy(update=change)
        assert not recovery.pending_rework(wrong, snapshot), change
    wrong = before.model_copy(deep=True)
    wrong.view.latest_review.rework_instructions[0].evidence_ids = ["other"]
    assert not recovery.pending_rework(wrong, snapshot)
    recovery.resume(pm, "p")
    assert pm.get_status("p").code_accepted


def test_late_verification_reuses_exact_qa_order_with_new_attempt(project):
    pm, _, spec, team = project
    team.bad_attempts = 0
    dev, qa = pm._dispatch_ready(spec)
    assert qa.status == m.WorkOrderStatus.AWAITING_REVIEW
    request = m.HelpRequest(request_id="confirm", work_order_id=dev.order_id, from_instance_id=dev.instance_id,
        suggested_role_id="qa", needed_capability="independent_verification", discovered_dependency="Check the line")
    pm._support(spec, dev, "qa", request.discovered_dependency, review=False, blocking=True, request=request)
    assert pm.store.get_work_order(qa.order_id).status == m.WorkOrderStatus.PENDING
    pm._dispatch_ready(spec)
    after = pm.store.get_project_detail("p")
    current = after.view.work_orders[-1]
    assert current.order_id == qa.order_id and current.attempt_id != qa.attempt_id
    assert team.calls == [("dev", "writer"), ("qa", "reviewer"), ("qa", "reviewer")]
    item, = after.help_exchanges
    assert not after.answer_orders and item.status == "resolved" and item.target_attempt_id == current.attempt_id
    assert item.evidence_ids == [after.evidence[-1].evidence_id] and len(after.evidence) == 2
    assert after.evidence[-1].commands[0].sandboxed


def test_late_verification_cannot_replay_a_broader_assignment(project):
    pm, _, spec, _ = project
    dev, qa = pm._active_orders("p")
    dev.status = qa.status = m.WorkOrderStatus.AWAITING_REVIEW
    pm.store.save_work_order(dev)
    for i, change in enumerate(INVALID_AUTHORITY):
        target = qa.model_copy(update=change)
        pm.store.save_work_order(target)
        request = m.HelpRequest(request_id=f"confirm-{i}", work_order_id=dev.order_id, from_instance_id="dev",
            suggested_role_id="qa", needed_capability="independent_verification", discovered_dependency="Check the line")
        item = handoff.open_request(pm, dev, request)
        handoff.route(pm, item, dev, target, verification=True, already_waited=False)
        assert pm.store.get_work_order(qa.order_id) == target, change


def test_isolated_qa_checks_can_run_while_documents_wait_but_cannot_waive_that_wait(project):
    pm, brief, spec, team = project
    team.bad_attempts = 0
    dev, qa = pm._active_orders("p")
    docs = pm._order(spec, m.RoleAssignment(instance_id="docs", role_id="docs", rationale="document"),
                     "license", ["A"], m.Phase.EXECUTION, [dev.order_id])
    docs.rework_count = 1
    qa.dependencies.append(docs.order_id)
    pm.store.save_work_order(docs)
    pm.store.save_work_order(qa)
    pm._advance(brief, spec)
    after = pm.store.get_project_detail("p")
    assert team.calls == [("dev", "writer"), ("docs", "writer"), ("qa", "reviewer")]
    assert after.evidence[-1].passed and after.evidence[-1].commands[0].sandboxed
    assert not after.view.code_accepted and after.help_exchanges[0].status == "blocked"
    assert docs.order_id in pm.store.get_work_order(qa.order_id).dependencies
    for change in INVALID_AUTHORITY:
        orders = [qa.model_copy(update=change) if o.order_id == qa.order_id else o for o in after.view.work_orders]
        assert not rework.independent_checks(orders, {dev.order_id}, after.events, after.deliverables), change


@pytest.mark.parametrize("case", ["repair", "refuse", "wrong", "source_attempt", "target_attempt", "other_qa",
                                  "criteria", "refused_afterwards"])
def test_failed_verification_reopens_only_the_authorized_pair_on_resume(project, case, monkeypatch, tmp_path):
    pm, brief, spec, team = project
    team.verification = True
    team.reply = case if case in {"refuse", "wrong"} else None
    with monkeypatch.context() as pause:
        pause.setattr(pm, "_schedule_rework", lambda *args: False)
        pm._advance(brief, spec)
    before = pm.store.get_project_detail("p")
    verify, repair = before.help_exchanges
    assert verify.verification and verify.status == repair.status == "blocked"
    assert verify.target_attempt_id == repair.source_attempt_id == before.evidence[-1].attempt_id
    failure, = [e for e in before.events if e.event_type == "help.unresolved" and e.payload["request_id"] == "verify"]
    assert failure.payload["failure_stage"] == "execution" and failure.payload["reason"] == verify.reason
    if case == "refused_afterwards":
        handoff.reject(pm, verify, "Declined")
    if case in {"source_attempt", "target_attempt", "other_qa", "criteria"}:
        field, value = {"source_attempt": ("source_attempt_id", "another"), "target_attempt": ("target_attempt_id", "old"),
                        "other_qa": ("target_instance_id", "another-qa"), "criteria": ("criteria_ids", ["unknown"])}[case]
        setattr(verify, field, value)
        pm.store.save_help_exchange(verify)
    restarted = create_orchestrator(tmp_path, llm=team, harness_config=before.harness_config, features=FeatureSettings.full())
    with restarted.store:
        recovery.resume(restarted, "p")
    restarted.runner.close()
    after = pm.store.get_project_detail("p")
    current, checked = after.help_exchanges
    assert checked.status == "resolved" and not checked.verification
    assert after.evidence[-1].passed and after.evidence[0].stale and pm.workspace.read_file("a.txt") == "good"
    reopened = [e for e in after.events if e.event_type == "help.reopened" and e.payload["request_id"] == "verify"]
    if case == "repair":
        assert current.status == "resolved" and after.view.code_accepted
        assert current.source_attempt_id == verify.source_attempt_id
        assert current.target_attempt_id == after.evidence[-1].attempt_id != verify.target_attempt_id
        assert current.evidence_ids == [after.evidence[-1].evidence_id]
        event, = reopened
        assert event.actor == "pm" and event.payload["reason"] == verify.reason
        assert event.payload["attempt_id"] == verify.target_attempt_id
        assert event.payload["evidence_ids"] == [before.evidence[-1].evidence_id]
        assert failure in after.events and event.seq > failure.seq
    else:
        assert not reopened and current == verify and not after.view.code_accepted


def test_second_failed_verification_stays_bound_to_original_request_on_extra_rework(project):
    pm, brief, spec, team = project
    team.verification, team.bad_attempts, team.verdict = True, 2, "blocked"
    pm._advance(brief, spec)
    before = pm.store.get_project_detail("p")
    assert before.view.status == "blocked" and len(before.evidence) == 2
    original, dev2 = [d for d in before.deliverables if d.instance_id == "dev"]
    verify = before.help_exchanges[0]
    assert verify.source_attempt_id == original.attempt_id != dev2.attempt_id
    extra = recovery.ExtraRework(review_id=before.view.latest_review.review_id, snapshot_hash=before.view.current_snapshot,
                                 order_ids=[original.order_id])
    recovery.resume(pm, "p", extra=extra)
    after = pm.store.get_project_detail("p")
    assert after.view.code_accepted and all(h.status == "resolved" for h in after.help_exchanges)
    assert after.help_exchanges[0].source_attempt_id == original.attempt_id
    reopened = [e for e in after.events if e.event_type == "help.reopened" and e.payload["request_id"] == "verify"]
    assert [e.payload["evidence_ids"] for e in reopened] == [[e.evidence_id] for e in before.evidence]
    assert [e.payload["attempt_id"] for e in reopened] == [e.attempt_id for e in before.evidence]


def test_multiple_questions_for_one_owner_keep_distinct_routes_and_hide_credentials(project, monkeypatch):
    pm, brief, spec, team = project
    team.issues = ["First issue token=hiddenFirst", "Second issue Bearer hiddenSecond"]
    with monkeypatch.context() as pause:
        pause.setattr(pm, "_schedule_rework", lambda *args: False)
        pm._advance(brief, spec)
    before = pm.store.get_project_detail("p")
    dev, qa = before.view.work_orders
    assert [i.request.request_id for i in before.help_exchanges] == ["qa-1", "qa-2"]
    assert all(i.target_order_id == dev.order_id and i.status == "blocked" for i in before.help_exchanges)
    for secret in ["hiddenFirst", "hiddenSecond", "hiddenCapability"]:
        assert secret not in before.model_dump_json() and secret not in str(team.review_inputs)
    legacy = before.model_copy(deep=True)
    for req, text in zip(legacy.deliverables[-1].help_requests, team.issues, strict=True):
        req.discovered_dependency, req.needed_capability = text, "implementation token=hiddenCapability"
    plan = recovery.pending_rework(legacy, legacy.view.current_snapshot)
    assert plan.reverify == {qa.order_id} and set(plan.repairs) == {dev.order_id}
    for change in ("missing", "wrong_issue", "wrong_request", "duplicate"):
        wrong = legacy.model_copy(deep=True)
        reqs = wrong.deliverables[-1].help_requests
        if change == "missing":
            reqs.pop()
        elif change == "wrong_issue":
            reqs[1].discovered_dependency = "Other issue Bearer hiddenSecond"
        elif change == "wrong_request":
            reqs[0].request_id = "unrelated"
        else:
            reqs[1].request_id = reqs[0].request_id
        assert not recovery.pending_rework(wrong, wrong.view.current_snapshot), change
    recovery.resume(pm, "p")
    after = pm.store.get_project_detail("p")
    assert after.view.code_accepted and all(i.status == "resolved" for i in after.help_exchanges)
    for action in ("reopened", "received", "replied", "resolved"):
        assert {e.payload["request_id"] for e in after.events if e.event_type == f"help.{action}"} == {"qa-1", "qa-2"}
    assert team.calls == [("dev", "writer"), ("qa", "reviewer")] * 2
    assert "hiddenFirst" not in after.model_dump_json() and "hiddenSecond" not in str(team.review_inputs)


@pytest.mark.parametrize("designated", ["qa", "dev"])
def test_same_pair_reopens_only_the_failed_criteria_assigned_to_this_qa(project, designated):
    pm, brief, spec, team = project
    team.verification = True
    dev, qa = pm._active_orders("p")
    spec.acceptance_criteria[0].verifiable_by = designated
    spec.acceptance_criteria.append(m.AcceptanceCriterion(id="B", description="Security review",
                                                       verifiable_by="security", mandatory=False))
    dev.criteria_ids.append("B")
    pm.store.save_work_order(dev)
    pm.store.save_spec(spec)
    pm._advance(brief, spec)
    after = pm.store.get_project_detail("p")
    verify, repair = after.help_exchanges
    assert verify.criteria_ids == ["A", "B"] and qa.criteria_ids == ["A"]
    assert repair.status == "resolved"
    assert (verify.status == "resolved") == after.view.code_accepted == (designated == "qa")
    assert any(e.event_type == "help.reopened" and e.payload["request_id"] == "verify"
               for e in after.events) == (designated == "qa")
