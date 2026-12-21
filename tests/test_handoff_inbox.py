"""Offline, end-to-end tests for the durable help inbox and its attempt history."""

import json
import sqlite3
from threading import Event

import pytest

from pm_orchestrator import handoff, memory, models as m, recovery
from pm_orchestrator.features import FeatureSettings
from pm_orchestrator.harnesses import CodexHarnessRunner
from pm_orchestrator.interfaces import OrchestratorError
from pm_orchestrator.orchestrator import create_orchestrator
from pm_orchestrator.rework import READ_ONLY_TOOLS
from pm_orchestrator.state import StateStore


CONFIG = m.ProjectHarnessConfig(default_backend="codex", default_model="builder")
QUESTION = "请确认分页参数 Q-907 的含义"
ANSWER = "Q-907 代表单页结果上限，确认使用 A-430"


def coordinator(root):
    return create_orchestrator(root, harness_config=CONFIG, features=FeatureSettings.full())


def batch(root, names=("source", "target")):
    pm = coordinator(root)
    snapshot = pm.workspace.compute_snapshot()
    pm.store.create_project("p", "build", snapshot, harness_config=CONFIG)
    brief = m.RequirementBrief(project_id="p", user_request="build", summary="build",
        acceptance_criteria=[dict(id="AC", description="implemented", verifiable_by="qa")],
        selected_members=[dict(role_id="implementer", instance_id=a, rationale="build", write_scope=[a],
                               deliverable_owner_for=["AC"]) for a in names])
    spec = m.UnifiedSpec(project_id="p", version=1, status="locked", summary="build",
        acceptance_criteria=brief.acceptance_criteria,
        clauses=[dict(clause_id="task", owner_instance_id="source", title="build", details="build")])
    pm.store.save_brief(brief)
    pm.store.save_spec(spec)
    plan = m.DraftPlan(revision=1, token="plan", snapshot=snapshot, content="build", write_scope=list(names))
    pm.store.save_workflow("p", m.Workflow(mode="execute", revision=1, plan=plan))
    pm._event("p", "plan.confirmed", revision=1, scope=list(names), snapshot=snapshot)
    pm._create_orders(brief, spec, brief.selected_members)
    return pm, spec


def request(order, *, question=QUESTION, target="target", blocking=True):
    return m.HelpRequest(request_id="ask", from_instance_id=order["instance_id"], work_order_id=order["order_id"],
                         discovered_dependency=question, needed_capability="backend_implementation",
                         suggested_role_id=target, blocks_current_order=blocking)


def unpack(messages):
    return json.loads(messages[1]["content"])["work_order"]


def test_temporary_architect_cannot_read_contents_on_a_list_only_request(tmp_path, monkeypatch):
    (tmp_path / "public").mkdir()
    (tmp_path / "public" / "config.txt").write_text("confidential file content")
    (tmp_path / "private.txt").write_text("outside scope")
    pm, spec = batch(tmp_path, ("source",))
    source, = pm._active_orders("p")
    source.allowed_tools, source.read_scope, source.write_scope = ["list_files"], ["public/**"], []
    pm.store.save_work_order(source)
    h = request(source.model_dump(), target="architect")
    pm._support(spec, source, "architect", QUESTION, review=False, blocking=True, request=h)
    _, provider = pm._active_orders("p")

    def invoke(self, root, messages, schema, writable):
        payload = json.loads(messages[1]["content"])
        assert not writable and not list(root.iterdir())
        assert payload["visible_files"] == ["public/config.txt"]
        assert payload["effective_tools"] == ["list_files"]
        assert "confidential" not in str(messages)
        return schema(summary="File listed", help_replies=[m.HelpReply(
            request_id=h.request_id, work_order_id=source.order_id, answer="public/config.txt exists")])

    monkeypatch.setattr(CodexHarnessRunner, "_invoke", invoke)
    with pm.store:
        assert provider.role_id == "architect" and provider.read_scope == source.read_scope
        assert provider.allowed_tools == ["list_files"] and not provider.write_scope
        assert pm._execute(spec, provider)
        source.attempt_id = "next"
        handoff.receive(pm, source)
        assert "public/config.txt exists" in str(source.rework_feedback)
        assert "confidential" not in str(source.rework_feedback)
    pm.runner.close()


@pytest.mark.parametrize("kind,shared", [
    ("read_scope", False), ("list_only", False), ("source_command", False), ("same_files", True),
    ("subset", True), ("same_commands", True), ("late", False), ("temporary", False),
])
def test_question_visibility_depends_on_senders_original_file_access(tmp_path, kind, shared):
    pm, spec = batch(tmp_path, ("source",) if kind == "temporary" else ("source", "target"))
    with pm.store:
        source, *others = pm._active_orders("p")
        source.allowed_tools = ["list_files", "read_file", "run_command"]
        if kind in {"source_command", "same_commands", "temporary"}:
            source.allowed_tools.remove("read_file")
        if kind == "subset":
            source.read_scope = ["public/api/**"]
        pm._start_order(spec, source, source.base_snapshot)
        try:
            if others:
                target, = others
                target.allowed_tools = ["list_files", "read_file"]
                if kind in {"list_only", "source_command", "same_commands"}:
                    target.allowed_tools.remove("read_file")
                if kind == "same_commands":
                    target.allowed_tools.append("run_command")
                if kind in {"read_scope", "subset", "late"}:
                    target.read_scope = ["public/**"]
                if kind == "late":
                    target.status = m.WorkOrderStatus.AWAITING_REVIEW
                pm.store.save_work_order(target)
            h = request(source.model_dump(), target="architect" if kind == "temporary" else "target")
            pm._support(spec, source, h.suggested_role_id, QUESTION, review=False, blocking=True, request=h)
        finally:
            pm._close_grant(source)
        item, = pm.store.list_help_exchanges("p")
        assert item.request.discovered_dependency == QUESTION
        provider = pm.store.get_work_order(item.target_order_id)
        if kind == "late":
            _, provider = handoff.pending(pm, spec, pm._active_orders("p"))
        else:
            assert (QUESTION in str(provider.rework_feedback)) == shared
        assert QUESTION not in provider.goal
        if kind == "temporary":
            provider.goal = QUESTION  # A temporary order persisted before inbox-only questions.
        # Even if the sender's current permissions would allow the transfer,
        # the earlier request still came from a more privileged invocation.
        source.allowed_tools, source.read_scope = ["list_files"], []
        pm.store.save_work_order(source)
        provider.rework_feedback.extend([handoff._question(item), handoff._question(item, include_text=False)])
        provider.attempt_id = "provider-attempt"
        handoff.receive(pm, provider)
        note, = provider.rework_feedback
        assert (QUESTION in note) == shared
        assert QUESTION not in provider.goal
        assert source.order_id in note and h.request_id in note and source.criteria_ids[0] in note
        assert ("授权外" in note) != shared
    pm.runner.close()


def test_narrower_recipient_cannot_replay_a_previously_visible_reply(tmp_path):
    pm, spec = batch(tmp_path)
    with pm.store:
        source, target = pm._active_orders("p")
        h = request(source.model_dump())
        pm._support(spec, source, target.instance_id, QUESTION, review=False, blocking=True, request=h)
        target = pm.store.get_work_order(target.order_id)
        pm._start_order(spec, target, target.base_snapshot)
        try:
            report = m.Deliverable(order_id=target.order_id, attempt_id=target.attempt_id,
                instance_id=target.instance_id, role_id=target.role_id, spec_version=target.spec_version,
                base_snapshot=target.base_snapshot, result_snapshot=target.base_snapshot, summary=ANSWER)
            handoff.complete(pm, spec, target, report, [])
        finally:
            pm._close_grant(target)
        item, = pm.store.list_help_exchanges("p")
        assert item.status == "replied" and item.answer == ANSWER
        source.rework_feedback = [handoff._reply_note(item)]
        source.allowed_tools = target.allowed_tools = ["list_files"]
        pm.store.save_work_order(target)
        source.attempt_id = "rework"
        handoff.receive(pm, source)
        assert not source.rework_feedback
        item, = pm.store.list_help_exchanges("p")
        assert item.status == "blocked" and not item.consumed_by_attempt_id
    pm.runner.close()


@pytest.mark.parametrize("role,tools", [("architect", []), ("qa", ["run_command"]), ("devops", ["deploy_release"])])
def test_temporary_help_never_defaults_an_empty_file_grant_to_all_tools(tmp_path, role, tools):
    pm, spec = batch(tmp_path, ("source",))
    with pm.store:
        source, = pm._active_orders("p")
        source.allowed_tools, source.read_scope = [], []
        pm.store.save_work_order(source)
        h = request(source.model_dump(), target=role, question="deploy release" if role == "devops" else QUESTION)
        pm._support(spec, source, role, h.discovered_dependency, review=False, blocking=True, request=h)
        _, provider = pm._active_orders("p")
        assert provider.allowed_tools == tools and provider.read_scope == [] and provider.write_scope == []
        assert (provider.status == "blocked") == (not tools)
        if role == "qa":
            assert provider.allowed_environments == ["isolated"]
    pm.runner.close()


@pytest.mark.parametrize("invalid", ["public/../private", r"public\..\private", "/private", r"C:\private",
                                     "public/a.", "public/\x00", "", None, 42])
def test_malformed_read_rules_never_become_shared_permissions(invalid):
    for other in (None, ["public/**"], ["."], [invalid]):
        assert handoff._shared_read_scope([invalid], other) == []
        assert handoff._shared_read_scope(other, [invalid]) == []
    assert handoff._shared_read_scope(["public", invalid], ["public"]) == []


@pytest.mark.parametrize("source_scope,target_scope,expected", [
    (["public/**"], None, ["public/**"]), (None, ["shared"], ["shared"]),
    (["public/**"], ["public/api/**", "private/**"], ["public/api/**"]),
    (["public/api/**", "docs/one.md"], ["public", "private/**"], ["public/api/**"]),
    (["shared/**", "a/**"], ["shared/**", "b/**"], ["shared/**"]),
    (["public/*.md"], ["public/**/private.*"], []), ([], None, []),
])
def test_late_answer_intersects_grants_and_isolates_earlier_notes(tmp_path, source_scope, target_scope, expected):
    pm, spec = batch(tmp_path)
    with pm.store:
        source, target = pm._active_orders("p")
        source.allowed_tools, source.read_scope = ["list_files"], source_scope
        target.status, target.read_scope = m.WorkOrderStatus.AWAITING_REVIEW, target_scope
        source.routing_tier = "deep"
        target.routing_tier, target.task_guidance, target.routing_reason = "fast", "prior task", "prior reason"
        pm.store.save_work_order(source)
        pm.store.save_work_order(target)
        h = request(source.model_dump())
        pm._support(spec, source, target.instance_id, QUESTION, review=False, blocking=True, request=h)
        _, answer = handoff.pending(pm, spec, pm._active_orders("p"))
        assert answer.answer_for == target.order_id and answer.instance_id == target.instance_id
        assert answer.routing_tier == "fast" and not answer.task_guidance and not answer.routing_reason
        assert answer.read_scope == expected and answer.allowed_tools == ["list_files"]
        assert not answer.write_scope and answer.allowed_commands == answer.allowed_environments == []
        _, resumed = handoff.pending(pm, spec, pm._active_orders("p"))
        assert resumed == answer
        earlier = answer.model_copy(update={"allowed_tools": ["list_files", "read_file"], "read_scope": None})
        report = m.Deliverable(order_id=answer.order_id, instance_id=answer.instance_id, role_id=answer.role_id,
            spec_version=answer.spec_version, base_snapshot=answer.base_snapshot, result_snapshot=answer.base_snapshot,
            summary="confidential prior answer")
        memory.remember_execution(pm.store, earlier, report)
        pm._start_order(spec, answer, answer.base_snapshot)
        try:
            assert "confidential" not in str(answer.context_notes)
            report.summary, report.attempt_id = ANSWER, answer.attempt_id
            handoff.complete(pm, spec, answer, report, [])
            source.attempt_id = "next"
            handoff.receive(pm, source)
            assert ANSWER in str(source.rework_feedback)
        finally:
            pm._close_grant(answer)
    pm.runner.close()


@pytest.mark.parametrize("change", [{"allowed_tools": ["list_files", "read_file"]}, {"read_scope": None},
                                     {"allowed_commands": None}, {"allowed_environments": None},
                                     {"routing_tier": "deep"}, {"task_guidance": "prior task"},
                                     {"routing_reason": "prior reason"}])
def test_answer_created_before_permission_change_is_not_replayed(tmp_path, change):
    pm, spec = batch(tmp_path)
    with pm.store:
        source, target = pm._active_orders("p")
        source.allowed_tools, source.read_scope = ["list_files"], ["public/**"]
        target.status = m.WorkOrderStatus.AWAITING_REVIEW
        pm.store.save_work_order(source)
        pm.store.save_work_order(target)
        h = request(source.model_dump())
        pm._support(spec, source, target.instance_id, QUESTION, review=False, blocking=True, request=h)
        _, answer = handoff.pending(pm, spec, pm._active_orders("p"))
        pm.store.save_work_order(answer.model_copy(update=change))
        _, resumed = handoff.pending(pm, spec, pm._active_orders("p"))
        item, = pm.store.list_help_exchanges("p")
        assert not resumed and item.status == "blocked" and "权限不匹配" in item.reason
        assert len(pm.store.get_project_detail("p").answer_orders) == 1
    pm.runner.close()


@pytest.mark.parametrize("timing", ["before", "during", "after"])
def test_scheduler_delivers_received_answer_in_all_three_timings(tmp_path, monkeypatch, timing):
    pm, spec = batch(tmp_path, ("target", "source") if timing == "after" else ("source", "target"))
    if timing != "during":
        monkeypatch.setattr(pm.runner, "can_stage", lambda order: False)
    started, routed = Event(), Event()
    pm.store.add_event_listener(lambda e: routed.set() if e.event_type == "help.routed" else None)
    prompts = {"source": [], "target": []}

    def invoke(self, root, messages, schema, writable):
        order = unpack(messages)
        prompts[self.actor].append(order)
        if self.actor == "target":
            if writable:
                started.set()
                if timing == "during":
                    assert routed.wait(5)
                if timing != "before":
                    assert QUESTION not in str(order)
                    return schema(summary="Earlier result, unrelated to this question")
            else:
                assert order["answer_for"] == prompts["target"][0]["order_id"]
                assert not order["write_scope"] and set(order["allowed_tools"]) <= READ_ONLY_TOOLS
            assert QUESTION in str(order)
            return schema(summary=ANSWER)
        if len(prompts["source"]) == 1:
            if timing == "during":
                assert started.wait(5)
            h = request(order)
            return schema(summary="Awaiting help", help_requests=[h, h])
        assert ANSWER in str(order) and "Earlier result" not in str(order)
        return schema(summary="Final delivery", criteria_claimed=["AC"])

    monkeypatch.setattr(CodexHarnessRunner, "_invoke", invoke)
    with pm.store:
        pm._dispatch_ready(spec)
        pm._dispatch_ready(spec)
        detail = pm.store.get_project_detail("p")
        assert len(prompts["source"]) == 2
        assert len(prompts["target"]) == (1 if timing == "before" else 2)
        assert len(detail.answer_orders) == (0 if timing == "before" else 1)
        assert len(detail.view.work_orders) == 2
        exchange, = detail.help_exchanges
        assert exchange.answer == ANSWER and exchange.status == "resolved"
        assert exchange.target_attempt_id == prompts["target"][-1]["attempt_id"]
        assert exchange.source_attempt_id == prompts["source"][0]["attempt_id"]
        assert exchange.consumed_by_attempt_id == prompts["source"][1]["attempt_id"]
        assert [e.event_type for e in detail.events if e.event_type.startswith("help.")] == [
            "help.requested", "help.routed", "help.received", "help.replied", "help.resolved"]
        submissions = [d for d in detail.deliverables if d.instance_id == "source"]
        assert [d.summary for d in submissions] == ["Awaiting help", "Final delivery"]
        assert submissions[0].result_snapshot == submissions[1].result_snapshot
        assert submissions[0].attempt_id != submissions[1].attempt_id
        assert all(g.revoked_at for g in detail.grants)
        for order in detail.view.work_orders:
            order.rework_feedback.append("unrelated new work")
            handoff.receive(pm, order)
            assert order.rework_feedback == ["unrelated new work"]
    pm.runner.close()


@pytest.mark.parametrize("kind", ["wrong_order", "wrong_request", "refused", "duplicate", "unresolved", "empty"])
def test_malformed_or_negative_reply_never_unblocks_source(tmp_path, monkeypatch, kind):
    pm, spec = batch(tmp_path)
    monkeypatch.setattr(pm.runner, "can_stage", lambda order: False)
    source, provider = pm._active_orders("p")
    calls = []

    def invoke(self, root, messages, schema, writable):
        order = unpack(messages)
        calls.append(self.actor)
        if self.actor == "source":
            return schema(summary="Need help", help_requests=[request(order)])
        if order["rework_count"]:
            assert order["rework_feedback"] == ["unrelated repair"]
            return schema(summary="New work", help_replies=[m.HelpReply(
                request_id="ask", work_order_id=source.order_id, answer="not a response to the old question")])
        if kind == "unresolved":
            return schema(summary="Waiting", unresolved_issues=["Missing credentials"])
        reply = m.HelpReply(request_id="wrong" if kind == "wrong_request" else "ask",
                            work_order_id=provider.order_id if kind == "wrong_order" else source.order_id,
                            resolved=kind != "refused", answer="  " if kind == "empty" else ANSWER)
        return schema(summary="No answer here", help_replies=[reply] * (2 if kind == "duplicate" else 1))

    monkeypatch.setattr(CodexHarnessRunner, "_invoke", invoke)
    with pm.store:
        orders = pm._dispatch_ready(spec)
        assert calls == ["source", "target"]
        assert orders[0].status == "blocked" and orders[1].status == "awaiting_review"
        assert handoff.unanswered(pm.store, orders) == ["ask"]
        item, = pm.store.list_help_exchanges("p")
        assert item.status == "blocked" and item.reason
        assert not item.consumed_by_attempt_id
        if kind == "refused":
            target = pm.store.get_work_order(provider.order_id)
            target.rework_feedback.append("unrelated repair")
            target.status, target.rework_count = m.WorkOrderStatus.REWORK, 1
            pm.store.save_work_order(target)
            pm._dispatch_ready(spec)
            assert calls == ["source", "target", "target"]
            assert pm.store.list_help_exchanges("p") == [item]
            assert len([e for e in pm.store.list_events("p") if e.event_type == "help.received"]) == 1
            assert handoff.unanswered(pm.store, pm._active_orders("p")) == ["ask"]
    pm.runner.close()


def test_two_sources_can_use_the_same_request_id_without_crossing_answers(tmp_path, monkeypatch):
    pm, spec = batch(tmp_path, ("source", "other", "target"))
    monkeypatch.setattr(pm.runner, "can_stage", lambda order: False)
    source, other, _ = pm._active_orders("p")
    seen = set()

    def invoke(self, root, messages, schema, writable):
        order = unpack(messages)
        if self.actor == "target":
            return schema(summary="Different answers", help_replies=[m.HelpReply(
                request_id="ask", work_order_id=o.order_id, answer=f"to-{o.instance_id}") for o in (source, other)])
        if self.actor not in seen:
            seen.add(self.actor)
            return schema(summary="Need help", help_requests=[request(order)])
        assert ("to-source" in str(order)) == (self.actor == "source")
        assert ("to-other" in str(order)) == (self.actor == "other")
        return schema(summary="Complete")

    monkeypatch.setattr(CodexHarnessRunner, "_invoke", invoke)
    with pm.store:
        pm._dispatch_ready(spec)
        assert [(x.answer, x.status) for x in pm.store.list_help_exchanges("p")] == [
            ("to-source", "resolved"), ("to-other", "resolved")]
    pm.runner.close()


@pytest.mark.parametrize("checkpoint", ["routed", "answer_created", "answer_pending", "replied"])
def test_reopen_resumes_the_exact_handoff_once(tmp_path, monkeypatch, checkpoint):
    pm, spec = batch(tmp_path, ("target", "source"))
    calls = []

    def invoke(self, root, messages, schema, writable):
        order = unpack(messages)
        calls.append((self.actor, writable))
        if self.actor == "target":
            if writable:
                return schema(summary="Initial provider delivery")
            return schema(summary=ANSWER)
        if ANSWER not in str(order):
            return schema(summary="Need help", help_requests=[request(order)])
        return schema(summary="Done")

    monkeypatch.setattr(CodexHarnessRunner, "_invoke", invoke)
    with pm.store:
        target, source = pm._active_orders("p")
        pm._execute(spec, target)
        pm._execute(spec, source)
        if checkpoint != "routed":
            _, reply = handoff.pending(pm, spec, pm._active_orders("p"))
            assert reply and reply.answer_for == target.order_id
            if checkpoint == "answer_created":
                # Persist the state between creating the answer task and linking it.
                item, = pm.store.list_help_exchanges("p")
                item.answer_order_id = ""
                pm.store.save_help_exchange(item)
            if checkpoint == "replied":
                pm._execute(spec, reply)
        pm._event("p", "project.stopped", "system")
        pm.store.update_project_status("p", status="stopped")
    pm.runner.close()
    pm = coordinator(tmp_path)
    with pm.store:
        detail = pm.store.get_project_detail("p")
        snapshot = pm.workspace.compute_snapshot()
        assert [o.order_id for o in recovery.resume_orders(detail, snapshot)] == [source.order_id]
        assert not recovery.resume_orders(detail, "changed")
        for key in ("target_instance_id", "source_attempt_id", "target_order_id"):
            altered = detail.model_copy(deep=True)
            setattr(altered.help_exchanges[0], key, "unrelated")
            assert not recovery.resume_orders(altered, snapshot)
        altered = detail.model_copy(deep=True)
        next(o for o in altered.view.work_orders if o.order_id == source.order_id).write_scope.append("other")
        assert not recovery.resume_orders(altered, snapshot)
        if detail.answer_orders and checkpoint != "answer_created":
            altered = detail.model_copy(deep=True)
            altered.answer_orders[0].allowed_tools.append("run_command")
            assert not recovery.resume_orders(altered, snapshot)
        pm._dispatch_ready(spec)
        after = pm.store.get_project_detail("p")
        assert len(after.answer_orders) == 1 and len(after.help_exchanges) == 1
        assert after.help_exchanges[0].status == "resolved"
        assert calls == [("target", True), ("source", True), ("target", False), ("source", True)]
    pm.runner.close()


def test_migration_preserves_legacy_deliveries_across_idempotent_opens(tmp_path):
    db_path = tmp_path / "state.db"
    legacy = m.Deliverable(order_id="o", instance_id="dev", role_id="implementer", spec_version=1,
                           base_snapshot="v1", result_snapshot="v1", summary="legacy")
    with StateStore(db_path) as store:
        store.create_project("p", "build", "v1")
    with sqlite3.connect(db_path) as db:
        db.executescript("""DROP TABLE deliverables;
            CREATE TABLE deliverables (project_id TEXT NOT NULL REFERENCES projects, data TEXT NOT NULL,
            order_id TEXT AS (json_extract(data,'$.order_id')), result_snapshot TEXT AS (json_extract(data,'$.result_snapshot')),
            spec_version INTEGER AS (json_extract(data,'$.spec_version')),
            UNIQUE(project_id, order_id, spec_version, result_snapshot));""")
        db.execute("INSERT INTO deliverables(project_id, data) VALUES(?,?)", ("p", legacy.model_dump_json()))
    db.close()
    with StateStore(db_path) as store:
        store.save_deliverable("p", legacy)
        for attempt in ("a", "b", "b"):
            store.save_deliverable("p", legacy.model_copy(update={"attempt_id": attempt, "summary": attempt}))
        with pytest.raises(OrchestratorError, match="不允许覆盖"):
            store.save_deliverable("p", legacy.model_copy(update={"attempt_id": "a", "summary": "other"}))
    with StateStore(db_path) as store:
        assert [d.summary for d in store.list_deliverables("p", "o")] == ["legacy", "a", "b"]


@pytest.mark.parametrize("kind", ["missing", "stale", "mismatch", "failed", "pass", "other_failure",
                                   "inconclusive", "artifact", "unclaimed", "fingerprint", "wrong_model",
                                   "wrong_verifier", "restricted_diagnostic", "restricted_reply", "restricted_failed",
                                   "restricted_refused", "restricted_mismatch", "restricted_empty", "conflicting"])
def test_blocking_downstream_verification_needs_matching_evidence(tmp_path, kind):
    pm, spec = batch(tmp_path, ("source",))
    with pm.store:
        source, = pm._active_orders("p")
        source.status = m.WorkOrderStatus.AWAITING_REVIEW
        pm.store.save_work_order(source)
        criteria = list(source.criteria_ids)
        if kind == "wrong_verifier":
            spec.acceptance_criteria[0].verifiable_by = "qa-b"
        if kind == "restricted_diagnostic":
            source.read_scope = ["public/**"]
            pm.store.save_work_order(source)
        elif kind.startswith("restricted_"):
            source.allowed_tools = ["list_files"]
            pm.store.save_work_order(source)
        if kind == "other_failure":
            spec.acceptance_criteria.append(m.AcceptanceCriterion(id="B", description="another", verifiable_by="qa"))
            criteria.append("B")
        qa = pm._order(spec, m.RoleAssignment(instance_id="qa-a", role_id="qa", rationale="verify"),
                       "verify", criteria, m.Phase.VERIFICATION, [source.order_id])
        h = request(source.model_dump(), target="qa-a")
        pm._support(spec, source, "qa-a", QUESTION, review=False, blocking=True, request=h)
        snapshot = pm.workspace.compute_snapshot()
        pm._start_order(spec, qa, snapshot)
        try:
            delivery = m.Deliverable(order_id=qa.order_id, attempt_id=qa.attempt_id, instance_id=qa.instance_id,
                                     role_id=qa.role_id, spec_version=spec.version, base_snapshot=snapshot,
                                     result_snapshot=snapshot, summary="QA report")
            proof = m.VerificationEvidence(project_id="p", evidence_id="proof", role_id=qa.role_id,
                order_id=qa.order_id, attempt_id="another" if kind == "mismatch" else qa.attempt_id,
                produced_by=qa.instance_id, snapshot_hash=snapshot, spec_version=spec.version, artifact_version=snapshot,
                criteria_ids=["AC"], passed=True, stale=kind == "stale", summary="check",
                commands=[dict(command="check", exit_code=int(kind in {"failed", "restricted_failed"}), snapshot_hash=snapshot)])
            identity = m.ModelIdentity(backend="codex", model="reviewer", source="binding")
            delivery.model_identity = identity
            delivery.criteria_claimed = [] if kind == "unclaimed" else ["AC"]
            proof.model_identity = None if kind == "wrong_model" else identity
            proof.criterion_fingerprints = {"AC": "old" if kind == "fingerprint" else
                                            m.criterion_fingerprint(spec.acceptance_criteria[0])}
            if kind == "artifact":
                proof.artifact_version = "old"
            proof.inconclusive = kind == "inconclusive"
            proof.commands[0].criteria_ids = ["AC"]
            if kind == "other_failure":
                proof.commands.append(m.CommandExecutionRecord(command="another check", exit_code=1,
                                                                 snapshot_hash=snapshot, criteria_ids=["B"]))
            for cmd in proof.commands:
                cmd.attempt_id, cmd.sandboxed = qa.attempt_id, True
            delivery.self_check_commands = proof.commands
            proofs = [] if kind == "missing" else [proof]
            if kind == "restricted_diagnostic":
                delivery.unresolved_issues = ["confidential diagnostic"]
            elif kind.startswith("restricted_"):
                delivery.help_replies = [m.HelpReply(request_id="other" if kind == "restricted_mismatch" else "ask",
                    work_order_id=source.order_id, resolved=kind != "restricted_refused",
                    answer=" " if kind == "restricted_empty" else "confidential QA command output")]
            if kind == "conflicting":
                proofs.append(proof.model_copy(update={"passed": False, "evidence_id": "negative"}))
            handoff.complete(pm, spec, qa, delivery, proofs)
            item, = pm.store.list_help_exchanges("p")
            passed = kind in {"pass", "other_failure", "restricted_reply"}
            if kind == "restricted_diagnostic":
                assert item.status == "blocked" and "confidential" not in str(item)
            if kind.startswith("restricted_"):
                handoff.receive(pm, source)
                events = [e for e in pm.store.list_events("p") if e.event_type.startswith("help.")]
                assert "confidential" not in str((item, source.rework_feedback, events))
                if kind in {"restricted_reply", "restricted_failed"}:
                    assert "核验记录" in item.answer
                else:
                    assert item.status == "blocked"
            usable = passed or kind.startswith("restricted_") or kind in {"failed", "inconclusive", "wrong_verifier"}
            expected = ["proof", "negative"] if kind == "conflicting" else ["proof"] if usable else []
            assert item.evidence_ids == expected
            assert (item.status == "resolved") == passed
            assert handoff.unanswered(pm.store, [source, qa]) == ([] if passed else ["ask"])
        finally:
            pm._close_grant(qa)
    pm.runner.close()


def test_reused_id_cannot_redirect_a_request_or_replace_text(tmp_path):
    pm, spec = batch(tmp_path)
    with pm.store:
        source, target = pm._active_orders("p")
        for question in (QUESTION, "different"):
            h = request(source.model_dump(), question=question)
            pm._support(spec, source, target.instance_id, question, review=False, blocking=True, request=h)
        item, = pm.store.list_help_exchanges("p")
        assert item.request.discovered_dependency == QUESTION
        assert "求助编号" in pm.store.get_work_order(source.order_id).blocked_reason
        assert len([e for e in pm.store.list_events("p") if e.event_type == "help.routed"]) == 1
    pm.runner.close()


def test_narrow_reader_does_not_receive_general_summary_from_broader_reader(tmp_path, monkeypatch):
    pm, spec = batch(tmp_path)
    monkeypatch.setattr(pm.runner, "can_stage", lambda order: False)
    source, _ = pm._active_orders("p")
    source.read_scope = ["public/**"]
    pm.store.save_work_order(source)
    calls = []

    def invoke(self, root, messages, schema, writable):
        order = unpack(messages)
        calls.append(self.actor)
        if self.actor == "source":
            return schema(summary="Need help", help_requests=[request(order)])
        return schema(summary="Full report including unrelated information")

    monkeypatch.setattr(CodexHarnessRunner, "_invoke", invoke)
    with pm.store:
        pm._dispatch_ready(spec)
        item, = pm.store.list_help_exchanges("p")
        assert calls == ["source", "target"] and item.status == "blocked"
        assert "unrelated" not in item.answer and "unrelated" not in item.reason
    pm.runner.close()


@pytest.mark.parametrize("scope", ["read_file", "run_command", "allowed_commands", "allowed_environments", "read_scope"])
@pytest.mark.parametrize("kind", ["legacy", "explicit", "refused", "failed"])
def test_answers_and_failures_respect_the_requesters_permissions(tmp_path, scope, kind):
    pm, spec = batch(tmp_path)
    with pm.store:
        source, target = pm._active_orders("p")
        source.allowed_tools = ["list_files"]
        target.allowed_tools = ["list_files", "read_file" if scope == "read_file" else "run_command"]
        if scope == "read_scope":
            source.read_scope, target.allowed_tools = ["public/**"], ["list_files"]
        if scope.startswith("allowed_"):
            source.allowed_tools.append("run_command")
            setattr(source, scope, ["isolated" if scope == "allowed_environments" else "pytest -q"])
        pm.store.save_work_order(source)
        pm.store.save_work_order(target)
        h = request(source.model_dump())
        pm._support(spec, source, target.instance_id, QUESTION, review=False, blocking=True, request=h)
        target = pm.store.get_work_order(target.order_id)
        target.attempt_id = "current"
        handoff.receive(pm, target)
        reply = m.HelpReply(request_id=h.request_id, work_order_id=source.order_id, answer="confidential answer",
                            resolved=kind != "refused")
        delivery = m.Deliverable(order_id=target.order_id, instance_id=target.instance_id, role_id=target.role_id,
            spec_version=target.spec_version, attempt_id=target.attempt_id, base_snapshot=target.base_snapshot,
            result_snapshot=target.base_snapshot, summary="confidential report",
            help_replies=[reply] if kind in {"explicit", "refused"} else [],
            unresolved_issues=["confidential diagnostic"] if kind == "legacy" and scope == "run_command" else [])
        if kind == "failed":
            handoff.fail(pm, target, "confidential failure")
        else:
            handoff.complete(pm, spec, target, delivery, [])
        source.attempt_id = "next"
        handoff.receive(pm, source)
        item, = pm.store.list_help_exchanges("p")
        events = [e for e in pm.store.list_events("p") if e.event_type.startswith("help.")]
        assert "confidential" not in str((item, source.rework_feedback, events))
        assert item.status == "blocked" and not item.answer and not source.rework_feedback
        assert events[-1].event_type == "help.unresolved"
        assert events[-1].payload.get("failure_stage") == ("execution" if kind == "failed" else None)
    pm.runner.close()


def test_an_unrelated_retry_cannot_reopen_a_dependency_waiting_for_pm(tmp_path):
    pm, spec = batch(tmp_path)
    with pm.store:
        source, target = pm._active_orders("p")
        source.status, source.attempt_id = m.WorkOrderStatus.BLOCKED, "qa-old"
        source.dependencies.append(target.order_id)
        pm.store.save_work_order(source)
        h = request(source.model_dump())
        pm._support(spec, source, target.instance_id, QUESTION, review=False, blocking=True, request=h)
        item, = pm.store.list_help_exchanges("p")
        assert item.status == "blocked" and "等待 PM" in item.reason
        target = pm.store.get_work_order(target.order_id)
        assert not target.rework_feedback
        target.rework_feedback = [handoff._question(item), "separate work", handoff._question(item)]
        target.status, target.attempt_id = m.WorkOrderStatus.REWORK, "new"
        handoff.authorize_repairs(pm, [source, target], [target.order_id], [])
        handoff.receive(pm, target)
        assert target.rework_feedback == ["separate work"]
        assert pm.store.list_help_exchanges("p") == [item]
        assert not any(e.event_type in {"help.reopened", "help.received"} for e in pm.store.list_events("p"))
    pm.runner.close()


def test_optional_unanswered_question_does_not_block_an_unrelated_wait(tmp_path):
    pm, spec = batch(tmp_path, ("source", "target", "other"))
    with pm.store:
        source, target, other = pm._active_orders("p")
        h = request(source.model_dump())
        pm._support(spec, source, target.instance_id, QUESTION, review=False, blocking=True, request=h)
        optional = request(source.model_dump(), target="other", blocking=False).model_copy(update={"request_id": "other"})
        pm._support(spec, source, other.instance_id, QUESTION, review=False, blocking=False, request=optional)
        other.status = m.WorkOrderStatus.AWAITING_REVIEW
        pm.store.save_work_order(other)
        handoff.reject(pm, pm.store.list_help_exchanges("p")[1], "Missing optional information")
        waiting, answer = handoff.pending(pm, spec, pm._active_orders("p"))
        assert waiting == {source.order_id} and not answer
        assert pm.store.get_work_order(source.order_id).status == "pending"
    pm.runner.close()


def test_first_question_on_a_build_dependency_is_answered_without_repeating_the_build(tmp_path, monkeypatch):
    pm, spec = batch(tmp_path, ("target", "source"))
    target, source = pm._active_orders("p")
    source.dependencies.append(target.order_id)
    pm.store.save_work_order(source)
    calls = []

    def invoke(self, root, messages, schema, writable):
        order = unpack(messages)
        calls.append((self.actor, writable))
        if self.actor == "target":
            return schema(summary="First build" if writable else ANSWER)
        if ANSWER not in str(order):
            return schema(summary="Need clarification", help_requests=[request(order)])
        return schema(summary="Done")

    monkeypatch.setattr(CodexHarnessRunner, "_invoke", invoke)
    with pm.store:
        pm._dispatch_ready(spec)
        assert calls == [("target", True), ("source", True), ("target", False), ("source", True)]
        assert pm.store.list_help_exchanges("p")[0].status == "resolved"
    pm.runner.close()


def test_pure_read_only_verifier_rechecks_on_original_order(tmp_path):
    pm, spec = batch(tmp_path, ("source",))
    with pm.store:
        source, = pm._active_orders("p")
        source.status = m.WorkOrderStatus.AWAITING_REVIEW
        pm.store.save_work_order(source)
        qa = pm._order(spec, m.RoleAssignment(instance_id="qa-a", role_id="qa", rationale="check"),
                       "verify", source.criteria_ids, m.Phase.VERIFICATION, [source.order_id], read_only=True)
        qa.status = m.WorkOrderStatus.AWAITING_REVIEW
        pm.store.save_work_order(qa)
        h = request(source.model_dump(), target="qa-a")
        pm._support(spec, source, "qa-a", QUESTION, review=False, blocking=True, request=h)
        waiting, answer = handoff.pending(pm, spec, pm._active_orders("p"))
        assert not waiting and not answer and not source.dependencies
        assert pm.store.get_work_order(qa.order_id).status == "pending"
        assert handoff.unanswered(pm.store, [source, qa]) == ["ask"]
    pm.runner.close()
