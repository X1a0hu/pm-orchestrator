"""Read-only QA follow-up after a reviewed test was corrected outside the developer order."""

import hashlib
import json
import os
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from pm_orchestrator import models as m, recovery, review_evidence, server
from pm_orchestrator.cli import DemoRunner
from pm_orchestrator.orchestrator import PMOrchestrator
from pm_orchestrator.workspace import WorkspaceManager


URL = "/api/projects/qa-recheck"
TEST = "tests/test_ui.py"
PAGE = "frontend/index.html"
EXTRA_PATHS = ("src/protocol.py", "tests/test_protocol.py")
MULTIPLE = [("focus", "Missing panel focus token=sampleCredential"),
            ("layout", "Clipped panel Bearer secondCredential")]


@pytest.fixture
def blocked(tmp_path, monkeypatch, request):
    calls = []
    reviews = []
    control = SimpleNamespace(outcome="pass", attachments=[])

    class Team(DemoRunner):
        def __init__(self, policy, workspace, harness_config, **kwargs):
            super().__init__("contract", workspace, policy)
            self.harness_config = harness_config

        def close(self):
            pass

        def attach_review_evidence(self, qa, snapshot_hash, bundle):
            bundle.validate(self.workspace, self.harness_config, qa, snapshot_hash)
            control.attachments.append((qa.order_id, snapshot_hash, bundle))

        def discussion(self, pid, role, actor, messages, schema, images, session):
            return schema(reply="UI", plan="Review panel", write_scope=["frontend", "backend", TEST])

        def run_pm_intake(self, **kwargs):
            brief = super().run_pm_intake(**kwargs)
            for member in brief.selected_members:
                if member.role_id == "qa":
                    member.read_only, member.write_scope = True, []
                if member.instance_id == "frontend":
                    member.write_scope.append(TEST)
            return brief

        def run_member_execution(self, **kwargs):
            order = kwargs["work_order"]
            calls.append((order.instance_id, order.rework_count))
            if order.instance_id == "frontend":
                self.workspace.write_file("frontend/version.txt", str(order.rework_count),
                    write_scope=order.write_scope, shared_file_owners={}, instance_id=order.instance_id)
            delivery, evidence = super().run_member_execution(**kwargs)
            if order.role_id != "qa":
                return delivery, evidence
            check, = evidence
            check.spec_version = order.spec_version
            check.check_kind, check.commands, delivery.self_check_commands = "static_inspection", [], []
            check.passed = order.rework_count in (3, 5) and control.outcome in {"pass", "wrong_criterion"}
            if order.rework_count == 2 or (order.rework_count == 3 and control.outcome == "help"):
                for request_id, issue in getattr(request, "param", [("focus", "Missing panel focus")]):
                    delivery.help_requests.append(m.HelpRequest(
                        request_id=request_id, work_order_id=order.order_id, from_instance_id=order.instance_id,
                        suggested_role_id="frontend", needed_capability="implementation",
                        discovered_dependency=issue, blocks_current_order=True))
            if order.rework_count == 3:
                assert not order.write_scope
                assert self.workspace.read_file(TEST) == "corrected"
                assert "host observation" in order.rework_feedback[-1]
                assert not kwargs["approvals"] and not kwargs["approval_requests"]
                if control.outcome == "no_evidence":
                    evidence = []
                if control.outcome == "wrong_criterion":
                    check.criterion_fingerprints = {cid: "changed" for cid in order.criteria_ids}
            if order.rework_count == 5:
                assert not order.write_scope and "Inspect revised panel" in order.rework_feedback
                assert "Repair panel" not in order.rework_feedback
                assert self.workspace.read_file(TEST) == "new regression"
                assert self.workspace.read_file(PAGE) == "short hint"
            return delivery, evidence

        def run_pm_review(self, **kwargs):
            report = super().run_pm_review(**kwargs)
            orders = {o.instance_id: o for o in kwargs["work_orders"]}
            qa = orders["qa"]
            reviews.append(qa.rework_count)
            if qa.rework_count == 4 and control.outcome == "product_defect":
                report.verdict = m.AuditVerdict.CHANGES_REQUESTED
                report.rework_instructions = [m.ReworkInstruction(
                    order_id=o.order_id, instance_id=o.instance_id, reason="Hint clipped",
                    required_changes=[change], evidence_ids=[e.evidence_id for e in kwargs["evidence"]])
                    for o, change in [(orders["frontend"], "Repair panel"), (qa, "Inspect revised panel")]]
                return report
            if qa.rework_count == 5:
                return report
            if qa.rework_count == 3 and control.outcome in {"pass", "no_evidence", "wrong_criterion"}:
                if control.outcome == "no_evidence":
                    report.verdict = m.AuditVerdict.ACCEPTED
                    report.criteria_statuses[0].status = "verified"
                return report
            target = qa
            if (qa.rework_count == 2 and orders["frontend"].rework_count
                    or qa.rework_count >= 3 and control.outcome == "needs_evidence"):
                report.verdict = m.AuditVerdict.BLOCKED
            else:
                report.verdict = m.AuditVerdict.CHANGES_REQUESTED
                if qa.rework_count >= 2:
                    target = orders["frontend"]
            report.rework_instructions = [m.ReworkInstruction(
                order_id=target.order_id, instance_id=target.instance_id, reason="Panel reset",
                required_changes=["Verify panel"], evidence_ids=[e.evidence_id for e in kwargs["evidence"]])]
            return report

    monkeypatch.delenv("PM_AUTH_TOKEN", raising=False)
    monkeypatch.setattr(server, "probe_codex", lambda: SimpleNamespace(available=True, authenticated=True))
    monkeypatch.setattr(server, "codex_sandbox", lambda: True)
    monkeypatch.setattr("pm_orchestrator.harnesses.codex_sandbox", lambda: True)
    monkeypatch.setattr(server, "RoutingAgentRunner", Team)
    path = tmp_path / TEST
    path.parent.mkdir()
    path.write_text("old test")
    (tmp_path / PAGE).parent.mkdir()
    (tmp_path / PAGE).write_text("old hint")
    (tmp_path / "src").mkdir()
    for name in EXTRA_PATHS:
        (tmp_path / name).write_text("old implementation")
    with TestClient(server.create_app(tmp_path)) as client:
        created = client.post("/api/projects", json=dict(mode="live", project_id="qa-recheck",
            user_request="Review panel", harness_config=dict(default_backend="codex"), sync=True))
        created.raise_for_status()
        result = client.post(URL + "/execute", json=dict(plan=created.json()["workflow"]["plan"], rework_limit=2, sync=True))
        result.raise_for_status()
        detail = m.ProjectDetailResponse.model_validate(result.json())
        assert detail.view.status == "blocked" and not detail.resume_available
        assert calls[-2:] == [("qa", 2), ("frontend", 1)]
        qa = next(o for o in detail.view.work_orders if o.role_id == "qa")
        assert qa.status == m.WorkOrderStatus.BLOCKED
        before = hashlib.sha256(path.read_bytes()).hexdigest()
        path.write_text("corrected")
        workspace = WorkspaceManager(tmp_path)
        grant = recovery.QARecheck(project_id=detail.view.project_id,
            batch_seq=detail.view.batch_boundary(detail.events).seq,
            review_id=detail.view.latest_review.review_id, order_id=qa.order_id, previous_tests={TEST: before},
            previous_snapshot=detail.view.current_snapshot, snapshot_hash=workspace.compute_snapshot(),
            observations="host observation")
        assert recovery.pending_qa_recheck(detail, workspace, grant) == qa
        calls.clear()
        reviews.clear()
        yield client, workspace, detail, grant, calls, reviews, control


@pytest.mark.parametrize("outcome", ["pass", "failed", "help", "no_evidence", "wrong_criterion"])
def test_grant_only_runs_original_qa_and_pm_once(blocked, outcome):
    client, workspace, before, grant, calls, reviews, control = blocked
    control.outcome = outcome
    body = dict(sync=True, qa_recheck=grant.model_dump())
    assert client.post(URL + "/resume", json={"sync": True}).status_code == 409
    result = client.post(URL + "/resume", json=body)
    result.raise_for_status()
    after = m.ProjectDetailResponse.model_validate(result.json())
    assert calls == [("qa", 3)] and reviews == [3]
    assert after.view.current_snapshot == workspace.compute_snapshot() == grant.snapshot_hash
    assert after.view.code_accepted == (outcome == "pass")
    assert after.view.status == ("completed" if outcome == "pass" else "blocked")
    original, = before.help_exchanges
    wait, = after.help_exchanges
    assert original.status == "blocked" and original.reason and not original.target_attempt_id
    if outcome == "pass":
        completed, = [e for e in after.events if e.event_type == "project.completed"]
        assert completed.payload["review_only"] is True
        proof = after.evidence[-1]
        assert wait.status == "resolved" and wait.evidence_ids == [proof.evidence_id]
        assert wait.consumed_by_attempt_id == proof.attempt_id != original.source_attempt_id
        assert wait.snapshot_hash == grant.snapshot_hash and not wait.answer and not wait.target_attempt_id
        resolved, = [e for e in after.events if e.event_type == "help.resolved"]
        assert resolved.payload["resolution"] == "qa_recheck" and resolved.payload["reason"] == original.reason
    else:
        assert wait == original
    if outcome == "no_evidence":
        assert after.view.latest_review.criteria_statuses[0].status == "unverified"
    if outcome == "help":
        assert after.deliverables[-1].help_requests
    assert len(after.view.work_orders) == len(before.view.work_orders)
    old = {o.order_id: o for o in before.view.work_orders}
    for order in after.view.work_orders:
        prior = old[order.order_id]
        assert (order.allowed_tools, order.write_scope) == (prior.allowed_tools, prior.write_scope)
        if order.role_id == "qa":
            assert order.order_id == grant.order_id
            assert order.max_reworks == order.rework_count == 3
        else:
            assert order.rework_count == prior.rework_count and order.max_reworks == prior.max_reworks
    assert all(e.stale for e in after.evidence if e.snapshot_hash != grant.snapshot_hash)
    resume, = [e for e in after.events if e.event_type == "project.resumed"]
    assert resume.payload["phase"] == "qa_recheck" and resume.payload["order_ids"] == [grant.order_id]
    assert resume.payload["qa_waits"] == {original.target_order_id: dict(request_id=original.request.request_id,
                                                                    source_attempt_id=original.source_attempt_id)}
    assert resume.payload["previous_tests"] == grant.previous_tests
    assert "host observation" not in str(resume.payload)
    assert client.post(URL + "/resume", json=body).status_code == 409
    assert not after.resume_available
    assert client.post(URL + "/resume", json={"sync": True}).status_code == 409
    assert calls == [("qa", 3)]


@pytest.mark.parametrize("blocked", [MULTIPLE], indirect=True)
@pytest.mark.parametrize("outcome", ["pass", "failed"])
def test_same_owner_recheck_restores_every_redacted_request_or_none(blocked, outcome):
    client, workspace, detail, grant, _, _, control = blocked
    control.outcome = outcome
    first, second = detail.help_exchanges
    assert first.target_order_id == second.target_order_id
    assert first.source_attempt_id == second.source_attempt_id
    assert "sampleCredential" not in detail.model_dump_json() and "secondCredential" not in detail.model_dump_json()
    assert all("[已隐藏]" in i.request.discovered_dependency for i in detail.help_exchanges)
    # Earlier builds persisted the raw delivery but redacted the question and blocking reason.
    legacy = detail.model_copy(deep=True)
    delivery = next(d for d in reversed(legacy.deliverables) if d.order_id == grant.order_id)
    for h, (_, issue) in zip(delivery.help_requests, MULTIPLE, strict=True):
        h.discovered_dependency = issue
    assert recovery.pending_qa_recheck(legacy, workspace, grant)
    delivery.help_requests[0].discovered_dependency = "Changed contract token=sampleCredential"
    assert recovery.pending_qa_recheck(legacy, workspace, grant) is None
    for change in ("missing", "duplicate", "wrong target", "wrong attempt", "refusal", "route"):
        wrong = detail.model_copy(deep=True)
        item, other = wrong.help_exchanges
        if change == "missing":
            wrong.help_exchanges.remove(item)
        elif change == "duplicate":
            item.request.request_id = other.request.request_id
        elif change == "wrong target":
            item.target_order_id = "other"
        elif change == "wrong attempt":
            item.source_attempt_id = "other"
        elif change == "refusal":
            item.reason = "declined"
        else:
            route = next(e for e in wrong.events if e.event_type == "help.routed" and e.payload["request_id"] == "focus")
            route.payload["request_id"] = "layout"
        assert recovery.pending_qa_recheck(wrong, workspace, grant) is None, change
    result = client.post(URL + "/resume", json=dict(sync=True, qa_recheck=grant.model_dump())).raise_for_status()
    after = m.ProjectDetailResponse.model_validate(result.json())
    marker, = [e for e in after.events if e.event_type == "project.resumed"]
    assert marker.payload["qa_waits"] == {first.target_order_id: [dict(request_id=rid, source_attempt_id=first.source_attempt_id)
                                                               for rid, _ in MULTIPLE]}
    assert after.view.code_accepted == (outcome == "pass")
    if outcome == "pass":
        proof = after.evidence[-1]
        assert len(after.help_exchanges) == 2 and all(i.status == "resolved" and i.evidence_ids == [proof.evidence_id]
            and i.consumed_by_attempt_id == proof.attempt_id for i in after.help_exchanges)
        assert [e.payload["request_id"] for e in after.events if e.event_type == "help.resolved"] == ["focus", "layout"]
    else:
        assert after.help_exchanges == detail.help_exchanges


def test_recheck_needs_review_identity_scope_and_manifest(blocked, tmp_path):
    client, workspace, detail, grant, calls, reviews, _ = blocked
    for change in [dict(project_id="other"), dict(batch_seq=1), dict(review_id="other"),
                   dict(order_id=detail.view.work_orders[0].order_id), dict(previous_snapshot="a"*64),
                   dict(snapshot_hash=grant.previous_snapshot), dict(previous_tests={TEST: "b"*64}),
                   dict(observations="  ")]:
        body = dict(sync=True, qa_recheck=grant.model_dump() | change)
        assert client.post(URL + "/resume", json=body).status_code == 409
    extra = dict(review_id=grant.review_id, snapshot_hash=grant.snapshot_hash, order_ids=[grant.order_id])
    assert client.post(URL + "/resume", json=dict(
        sync=True, qa_recheck=grant.model_dump(), extra_rework=extra)).status_code == 409
    for change in ["archived", "review", "later", "input", "writable", "tools", "credit", "scope", "pending",
                   "request_id", "attempt", "started", "finished", "delivery", "target", "refusal", "criteria"]:
        state = detail.model_copy(deep=True)
        qa = next(o for o in state.view.work_orders if o.role_id == "qa")
        author = next(o for o in state.view.work_orders if o.instance_id == "frontend")
        if change == "archived":
            state.session_state = "archived"
        elif change == "review":
            state.view.latest_review.rework_instructions[0].instance_id = author.instance_id
        elif change == "later":
            state.events.append(m.ProjectEvent(project_id=grant.project_id, seq=state.events[-1].seq + 1,
                                               actor="pm", event_type="project.stopped"))
        elif change == "input":
            state.awaiting_input = True
        elif change == "writable":
            qa.write_scope = ["tests"]
        elif change == "tools":
            qa.allowed_tools.append("run_command")
        elif change == "credit":
            qa.rework_count -= 1
        elif change == "scope":
            author.write_scope.remove(TEST)
        elif change == "pending":
            author.status = m.WorkOrderStatus.PENDING
        elif change == "request_id":
            state.help_exchanges[0].request.request_id = "different"
        elif change == "attempt":
            state.help_exchanges[0].source_attempt_id = "another"
        elif change in {"started", "finished"}:
            event = next(e for e in reversed(state.events) if e.event_type == f"work.{change}"
                         and e.payload.get("order_id") == qa.order_id)
            event.payload["attempt_id" if change == "started" else "snapshot"] = "other"
        elif change == "delivery":
            last = next(d for d in reversed(state.deliverables) if d.order_id == qa.order_id)
            state.deliverables.append(last.model_copy(update={"attempt_id": "newer"}))
        elif change == "target":
            state.help_exchanges[0].target_order_id = next(o.order_id for o in state.view.work_orders if o.instance_id == "backend")
        elif change == "refusal":
            state.help_exchanges[0].reason = "provider declined"
        elif change == "criteria":
            state.help_exchanges[0].criteria_ids = []
        assert recovery.pending_qa_recheck(state, workspace, grant) is None, change
    source = tmp_path / "frontend/result.txt"
    prior = hashlib.sha256(source.read_bytes()).hexdigest()
    source.write_text("changed")
    for tests in [grant.previous_tests, grant.previous_tests | {"frontend/result.txt": prior}]:
        changed = dict(snapshot_hash=workspace.compute_snapshot(), previous_tests=tests)
        assert client.post(URL + "/resume", json=dict(sync=True,
            qa_recheck=grant.model_dump() | changed)).status_code == 409
    assert not calls and not reviews


def test_read_only_chat_keeps_review_but_execution_events_invalidate_it(blocked):
    client, workspace, _, grant, calls, reviews, _ = blocked
    response = client.post(URL + "/turn", json={"mode": "chat", "text": "还缺哪些验证？", "sync": True})
    response.raise_for_status()
    detail = m.ProjectDetailResponse.model_validate(response.json())
    assert detail.events[-1].event_type == "conversation.completed"
    assert recovery.pending_qa_recheck(detail, workspace, grant)
    for kind, payload in [
        ("harness.activity", {"lane": "execution"}),
        ("conversation.started", {"mode": "plan", "follow_up": False}),
        ("queue.changed", {"action": "pause"}),  # PM cannot forge a host queue event.
        ("review.invalidated", {}),
        ("work.finished", {}),
        ("unknown", {}),
    ]:
        event = m.ProjectEvent(project_id=grant.project_id, seq=detail.events[-1].seq + 1,
                               actor="pm", event_type=kind, payload=payload)
        changed = detail.model_copy(update={"events": [*detail.events, event]})
        assert recovery.pending_qa_recheck(changed, workspace, grant) is None, kind
    queued = dict(queue_action="add", mode="chat", text="wait here", queued_id="q" * 16,
                  workspace=detail.workspace_path, created_at=detail.created_at)
    client.post(URL + "/queue", json=queued).raise_for_status()
    result = client.post(URL + "/resume", json={"sync": True, "qa_recheck": grant.model_dump()}).raise_for_status().json()
    assert result["pending_turns"][0]["paused"] and result["view"]["code_accepted"]
    assert calls == [("qa", 3)] and reviews == [3]


def test_rechecks_snapshot_after_admission(blocked, tmp_path, monkeypatch):
    client, _, _, grant, calls, reviews, _ = blocked
    resume = recovery.resume

    def on_locked(pm, pid, **kwargs):
        (tmp_path / TEST).write_text("drift")
        return resume(pm, pid, **kwargs)

    monkeypatch.setattr(recovery, "resume", on_locked)
    result = client.post(URL + "/resume", json=dict(sync=True, qa_recheck=grant.model_dump()))
    assert result.status_code == 409
    assert not calls and not reviews
    state = m.ProjectDetailResponse.model_validate(client.get(URL).json())
    assert not any(e.event_type == "project.resumed" for e in state.events)
    assert state.view.current_snapshot == grant.previous_snapshot and not state.view.code_accepted


@pytest.fixture
def host_manifest(blocked, tmp_path, tmp_path_factory, monkeypatch):
    if os.name != "posix":
        pytest.skip("Host approval storage requires POSIX directory descriptors")
    _, workspace, _, grant, *_ = blocked
    host = tmp_path_factory.mktemp("pm-host")
    monkeypatch.setattr(recovery, "_HOST_ROOT", host)
    monkeypatch.setattr(review_evidence, "_HOST_ROOT", host)
    monitor = host / ".pm-agent/monitor"
    monitor.mkdir(mode=0o700, parents=True)
    changes = {}
    for name in EXTRA_PATHS:
        path = tmp_path / name
        before = hashlib.sha256(path.read_bytes()).hexdigest()
        path.write_text("updated " + name)
        changes[name] = dict(before=before, after=hashlib.sha256(path.read_bytes()).hexdigest())
    grant.snapshot_hash = workspace.compute_snapshot()
    manifest = grant.model_dump(include=set(recovery._ReviewIdentity.model_fields))
    manifest.update(files=changes, workspace_path=workspace.root_path)

    def install(data):
        raw = json.dumps(data).encode()
        grant.host_approval = hashlib.sha256(raw).hexdigest()
        path = monitor / f"qa-recheck-{grant.host_approval}.json"
        path.write_bytes(raw)
        path.chmod(0o600)
        return path

    return manifest, install


def test_approved_host_diff_attached_without_granting_tools(blocked, host_manifest):
    client, _, detail, grant, calls, reviews, _ = blocked
    manifest, install = host_manifest
    assert client.post(URL + "/resume", json=dict(sync=True, qa_recheck=grant.model_dump())).status_code == 409
    install(manifest)
    result = client.post(URL + "/resume", json=dict(sync=True, qa_recheck=grant.model_dump()))
    result.raise_for_status()
    after = m.ProjectDetailResponse.model_validate(result.json())
    assert calls == [("qa", 3)] and reviews == [3] and after.view.code_accepted
    event, = [e for e in after.events if e.event_type == "project.resumed"]
    assert event.payload["host_approval"] == grant.host_approval
    assert event.payload["host_changes"] == manifest["files"]
    qa = next(o for o in after.view.work_orders if o.role_id == "qa")
    assert json.loads(qa.rework_feedback[-2].split("\n", 1)[1]) == manifest["files"]
    assert after.workflow.plan.write_scope == detail.workflow.plan.write_scope
    for prior, current in zip(detail.view.work_orders, after.view.work_orders, strict=True):
        assert current.write_scope == prior.write_scope and current.allowed_tools == prior.allowed_tools


def test_rejects_unbound_or_untrusted_manifests(blocked, host_manifest, tmp_path, monkeypatch):
    client, workspace, detail, grant, calls, reviews, _ = blocked
    manifest, install = host_manifest
    changes = manifest["files"]
    for item in [dict(project_id="other"), dict(order_id="other"), dict(review_id="other"),
                 dict(batch_seq=999), dict(workspace_path=str(tmp_path.parent)),
                 dict(previous_snapshot="1"*64), dict(snapshot_hash="2"*64),
                 dict(files={EXTRA_PATHS[0]: changes[EXTRA_PATHS[0]]}),
                 dict(files=changes | {TEST: changes[EXTRA_PATHS[0]]}),
                 *[dict(files=changes | {EXTRA_PATHS[0]: changes[EXTRA_PATHS[0]] | {key: "3"*64}})
                   for key in ("before", "after")]]:
        install(manifest | item)
        assert recovery.pending_qa_recheck(detail, workspace, grant) is None
    path = install(manifest)
    raw = path.read_bytes()
    path.write_bytes(raw + b" ")
    assert recovery.pending_qa_recheck(detail, workspace, grant) is None
    path.write_bytes(raw)
    path.chmod(0o644)
    assert recovery.pending_qa_recheck(detail, workspace, grant) is None
    path.chmod(0o600)
    copy = tmp_path / ".pm-agent/monitor" / path.name
    copy.parent.mkdir(mode=0o700)
    path.rename(copy)
    assert client.post(URL + "/resume", json=dict(sync=True, qa_recheck=grant.model_dump())).status_code == 409
    path.symlink_to(copy)
    assert recovery.pending_qa_recheck(detail, workspace, grant) is None
    path.unlink()
    path.hardlink_to(copy)
    assert recovery.pending_qa_recheck(detail, workspace, grant) is None
    path.unlink()
    path.parent.rename(path.parent.with_name("previous-manifests"))
    path.parent.symlink_to(copy.parent, target_is_directory=True)
    assert recovery.pending_qa_recheck(detail, workspace, grant) is None
    monkeypatch.setattr(recovery, "_HOST_ROOT", tmp_path)
    assert recovery.pending_qa_recheck(detail, workspace, grant) is None
    assert not calls and not reviews


def test_revocation_before_execution_denies_host_changes(blocked, host_manifest, monkeypatch):
    client, _, _, grant, calls, reviews, _ = blocked
    manifest, install = host_manifest
    path = install(manifest)
    resume = recovery.resume

    def revoke(pm, pid, **kwargs):
        path.unlink()
        return resume(pm, pid, **kwargs)

    monkeypatch.setattr(recovery, "resume", revoke)
    assert client.post(URL + "/resume", json=dict(sync=True, qa_recheck=grant.model_dump())).status_code == 409
    assert not calls and not reviews


@pytest.fixture
def missing_attachments(blocked, host_manifest):
    client, workspace, _, grant, calls, reviews, control = blocked
    initial, install = host_manifest
    original_approval = install(initial)
    control.outcome = "needs_evidence"
    result = client.post(URL + "/resume", json=dict(sync=True, qa_recheck=grant.model_dump()))
    result.raise_for_status()
    detail = m.ProjectDetailResponse.model_validate(result.json())
    assert detail.view.status == "blocked" and not detail.resume_available
    marker, = [e for e in detail.events if e.event_type == "project.resumed"]
    grant.review_id = detail.view.latest_review.review_id
    grant.observations = "Authenticated attachment summary"
    monitor = original_approval.parent
    package = monitor / "evidence-01"
    package.mkdir(mode=0o700)
    report = package / "report.md"
    report.write_bytes(b"report")
    report.chmod(0o600)
    sums = package / "SHA256SUMS"
    sums.write_text(hashlib.sha256(report.read_bytes()).hexdigest() + "  report.md\n")
    sums.chmod(0o600)
    approval = grant.model_dump(include=set(recovery._ReviewIdentity.model_fields)) | dict(
        workspace_path=workspace.root_path, prior_resume_seq=marker.seq, host_approval=grant.host_approval,
        observations_sha256=hashlib.sha256(grant.observations.encode()).hexdigest(),
        bundle=dict(package=package.name, manifest_sha256=hashlib.sha256(sums.read_bytes()).hexdigest()))

    def authorize(**updates):
        raw = json.dumps(approval | updates).encode()
        grant.evidence_approval = hashlib.sha256(raw).hexdigest()
        path = monitor / f"qa-recheck-{grant.evidence_approval}.json"
        path.write_bytes(raw)
        path.chmod(0o600)
        return path

    calls.clear()
    reviews.clear()
    return detail, marker, approval, authorize, report


def test_discussion_during_admitted_recheck_preserves_evidence_context(blocked, missing_attachments, monkeypatch):
    client, _, _, grant, calls, reviews, _ = blocked
    detail, _, _, authorize, _ = missing_attachments
    authorize()
    snapshot, review = PMOrchestrator._snapshot, PMOrchestrator._review
    contexts = []

    def interleave_chat(pm, pid, digest):
        snapshot(pm, pid, digest)
        pm._event(pid, "harness.activity", lane="discussion")

    def capture_review(pm, *args, **kwargs):
        contexts.append(kwargs["reinspection"])
        return review(pm, *args, **kwargs)

    monkeypatch.setattr(PMOrchestrator, "_snapshot", interleave_chat)
    monkeypatch.setattr(PMOrchestrator, "_review", capture_review)
    client.post(URL + "/resume", json={"sync": True, "qa_recheck": grant.model_dump()}).raise_for_status()
    (qa, prior, before), = contexts
    assert qa.order_id == grant.order_id
    assert prior == set(detail.view.latest_review.rework_instructions[0].evidence_ids)
    assert before == {e.evidence_id for e in detail.evidence}
    assert calls == [("qa", 4)] and reviews == [4]


def test_separate_evidence_grant_delivers_once_with_unchanged_snapshot(blocked, missing_attachments):
    client, workspace, _, grant, calls, reviews, control = blocked
    detail, marker, approval, authorize, _ = missing_attachments
    assert client.post(URL + "/resume", json={"sync": True}).status_code == 409
    assert recovery.pending_qa_recheck(detail, workspace, grant) is None
    authorize()
    assert recovery.pending_qa_recheck(detail, workspace, grant)
    body = dict(sync=True, qa_recheck=grant.model_dump())
    result = client.post(URL + "/resume", json=body)
    result.raise_for_status()
    after = m.ProjectDetailResponse.model_validate(result.json())
    assert calls == [("qa", 4)] and reviews == [4]
    assert after.view.status == "blocked" and not after.view.code_accepted
    assert workspace.compute_snapshot() == after.view.current_snapshot == grant.snapshot_hash
    assert control.attachments == [(grant.order_id, grant.snapshot_hash,
                                     review_evidence.ReviewEvidence(**approval["bundle"]))]
    second, = [e for e in after.events if e.event_type == "project.resumed" and e.seq > marker.seq]
    assert second.payload["prior_resume_seq"] == marker.seq
    assert second.payload["evidence_approval"] == grant.evidence_approval
    assert second.payload["bundle"] == approval["bundle"]
    assert second.payload["prior_qa_evidence_ids"] == detail.view.latest_review.rework_instructions[0].evidence_ids
    assert after.evidence[-2].stale is False
    assert client.post(URL + "/resume", json=body).status_code == 409
    grant.review_id = after.view.latest_review.review_id
    authorize(review_id=grant.review_id, prior_resume_seq=second.seq)
    assert recovery.pending_qa_recheck(after, workspace, grant) is None
    assert client.post(URL + "/resume", json={"sync": True}).status_code == 409
    assert calls == [("qa", 4)]


def test_rejects_wrong_approval_or_incomplete_prior_recheck(blocked, missing_attachments):
    client, workspace, _, grant, calls, reviews, control = blocked
    detail, _, approval, authorize, report = missing_attachments
    grant.evidence_approval = grant.host_approval
    assert recovery.pending_qa_recheck(detail, workspace, grant) is None
    for invalid in [dict(project_id="other"), dict(prior_resume_seq=2), dict(snapshot_hash="5"*64),
                    dict(host_approval="a"*64), dict(observations_sha256="a"*64),
                    dict(bundle=approval["bundle"] | dict(manifest_sha256="d"*64)),
                    dict(order_id="other"), dict(review_id="other"), dict(batch_seq=1)]:
        authorize(**invalid)
        assert recovery.pending_qa_recheck(detail, workspace, grant) is None
    authorize()
    for field, changed in [("previous_tests", {}), ("host_changes", {}), ("order_ids", []), ("snapshot", "a"*64)]:
        wrong = detail.model_copy(deep=True)
        next(e for e in wrong.events if e.event_type == "project.resumed").payload[field] = changed
        assert recovery.pending_qa_recheck(wrong, workspace, grant) is None
    wrong = detail.model_copy(deep=True)
    marker = next(e for e in wrong.events if e.event_type == "project.resumed")
    next(iter(marker.payload["qa_waits"].values()))["request_id"] = "unrelated"
    assert recovery.pending_qa_recheck(wrong, workspace, grant) is None
    wrong = detail.model_copy(deep=True)
    wrong.view.latest_review.rework_instructions[0].evidence_ids = ["unbound"]
    assert recovery.pending_qa_recheck(wrong, workspace, grant) is None
    report.write_bytes(b"altered")
    assert client.post(URL + "/resume", json=dict(sync=True, qa_recheck=grant.model_dump())).status_code == 409
    assert not calls and not reviews and not control.attachments


@pytest.mark.parametrize("blocked", [MULTIPLE], indirect=True)
def test_subsequent_grant_rejects_incomplete_bindings_to_one_owner(blocked, missing_attachments):
    _, workspace, _, grant, *_ = blocked
    detail, marker, _, authorize, _ = missing_attachments
    authorize()
    assert recovery.pending_qa_recheck(detail, workspace, grant)
    refs, = marker.payload["qa_waits"].values()
    assert [item["request_id"] for item in refs] == ["focus", "layout"]
    refs.pop(0)
    assert recovery.pending_qa_recheck(detail, workspace, grant) is None


def test_evidence_revocation_in_lane_stops_before_resumption(blocked, missing_attachments, monkeypatch):
    client, _, _, grant, calls, reviews, control = blocked
    detail, _, _, authorize, _ = missing_attachments
    approval = authorize()
    original = recovery.resume

    def revoke(pm, pid, **kwargs):
        approval.unlink()
        return original(pm, pid, **kwargs)

    monkeypatch.setattr(recovery, "resume", revoke)
    assert client.post(URL + "/resume", json=dict(sync=True, qa_recheck=grant.model_dump())).status_code == 409
    assert not calls and not reviews and not control.attachments
    after = m.ProjectDetailResponse.model_validate(client.get(URL).json())
    assert [e.event_type for e in after.events if e.seq > detail.events[-1].seq] == ["project.error"]
    assert after.view.work_orders == detail.view.work_orders


@pytest.fixture
def amended(blocked, host_manifest, missing_attachments, tmp_path):
    client, workspace, _, grant, calls, reviews, control = blocked
    _, install = host_manifest
    _, _, approval, authorize, old = missing_attachments
    authorize()
    control.outcome = "product_defect"
    result = client.post(URL + "/resume", json=dict(sync=True, qa_recheck=grant.model_dump()))
    result.raise_for_status()
    detail = m.ProjectDetailResponse.model_validate(result.json())
    prior = [e for e in detail.events if e.event_type == "project.resumed"][-1]
    assert detail.view.latest_review.verdict == m.AuditVerdict.CHANGES_REQUESTED
    files = workspace._hashes()
    grant.previous_snapshot = grant.snapshot_hash
    grant.previous_tests = {TEST: files[TEST]}
    grant.review_id = detail.view.latest_review.review_id
    grant.observations = "new host observation"
    (tmp_path / PAGE).write_text("short hint")
    (tmp_path / TEST).write_text("new regression")
    grant.snapshot_hash = workspace.compute_snapshot()
    identity = grant.model_dump(include=set(recovery._ReviewIdentity.model_fields))
    install(identity | dict(workspace_path=workspace.root_path,
                            files={PAGE: dict(before=files[PAGE], after=workspace._hashes()[PAGE])}))
    package = old.parent.with_name("evidence-02")
    package.mkdir(mode=0o700)
    report = package / "report.md"
    report.write_bytes(b"new evidence")
    report.chmod(0o600)
    sums = package / "SHA256SUMS"
    sums.write_text(hashlib.sha256(report.read_bytes()).hexdigest() + "  report.md\n")
    sums.chmod(0o600)
    approval.update(identity, previous_tests=grant.previous_tests, host_approval=grant.host_approval,
                    prior_resume_seq=prior.seq, review_seq=detail.events[-1].seq,
                    observations_sha256=hashlib.sha256(grant.observations.encode()).hexdigest(),
                    bundle=dict(package=package.name, manifest_sha256=hashlib.sha256(sums.read_bytes()).hexdigest()))
    calls.clear()
    reviews.clear()
    control.attachments.clear()
    return detail, prior, approval, authorize, report


@pytest.mark.parametrize("outcome", ["pass", "failed"])
def test_new_candidate_uses_only_new_evidence_and_original_qa_once(blocked, amended, outcome):
    client, workspace, _, grant, calls, reviews, control = blocked
    detail, prior, approval, authorize, _ = amended
    control.outcome = outcome
    authorize()
    assert recovery.pending_qa_recheck(detail, workspace, grant)
    client.post(URL + "/turn", json={"mode": "chat", "text": "请解释终审结果", "sync": True}).raise_for_status()
    body = dict(sync=True, qa_recheck=grant.model_dump())
    result = client.post(URL + "/resume", json=body)
    result.raise_for_status()
    after = m.ProjectDetailResponse.model_validate(result.json())
    assert after.view.code_accepted == (outcome == "pass")
    assert after.view.current_snapshot == grant.snapshot_hash
    assert all(e.stale for e in after.evidence if e.snapshot_hash == grant.previous_snapshot)
    for old, order in zip(detail.view.work_orders, after.view.work_orders, strict=True):
        if order.role_id != "qa":
            assert (order.rework_count, order.max_reworks) == (old.rework_count, old.max_reworks)
        else:
            assert order.rework_count == order.max_reworks == 5 and order.order_id == grant.order_id
    marker, = [e for e in after.events if e.seq > prior.seq and e.event_type == "project.resumed"]
    assert marker.payload["review_seq"] == detail.events[-1].seq
    assert marker.payload["prior_resume_seq"] == prior.seq
    assert marker.payload["prior_qa_evidence_ids"] == []
    assert marker.payload["bundle"] == approval["bundle"]
    assert control.attachments == [(grant.order_id, grant.snapshot_hash,
                                     review_evidence.ReviewEvidence(**approval["bundle"]))]
    assert client.post(URL + "/resume", json=body).status_code == 409
    assert client.post(URL + "/resume", json={"sync": True}).status_code == 409
    assert calls == [("qa", 5)] and reviews == [5]


def test_reject_unbound_candidate_after_attachment_review(blocked, amended):
    client, workspace, _, grant, calls, reviews, control = blocked
    detail, prior, approval, authorize, report = amended
    assert recovery.pending_qa_recheck(detail, workspace, grant) is None
    for invalid in [dict(review_seq=prior.seq - 1), dict(prior_resume_seq=prior.seq - 1),
                    dict(host_approval=prior.payload["host_approval"]), dict(previous_tests={TEST: "a"*64}),
                    dict(observations_sha256="b"*64), dict(bundle=prior.payload["bundle"])]:
        authorize(**invalid)
        assert recovery.pending_qa_recheck(detail, workspace, grant) is None
    authorize()
    for field in ["author", "scope", "dependencies", "origin", "qa", "duplicate", "prior", "stale"]:
        state = detail.model_copy(deep=True)
        qa = next(o for o in state.view.work_orders if o.role_id == "qa")
        owner = next(o for o in state.view.work_orders if o.instance_id == "frontend")
        first, second = [e for e in state.events if e.event_type == "project.resumed"]
        if field == "author":
            state.view.latest_review.rework_instructions[0].instance_id = "backend"
        elif field == "scope":
            owner.write_scope = [TEST]
        elif field == "dependencies":
            qa.dependencies = []
        elif field == "origin":
            first.payload["order_ids"] = []
        elif field == "qa":
            next(d for d in reversed(state.deliverables) if d.order_id == qa.order_id).changed_files = [PAGE]
        elif field == "duplicate":
            state.view.latest_review.rework_instructions[0] = state.view.latest_review.rework_instructions[1]
        elif field == "prior":
            second.payload["prior_resume_seq"] = first.seq - 1
        else:
            for evidence in state.evidence:
                evidence.stale = True
        assert recovery.pending_qa_recheck(state, workspace, grant) is None, field
    # A snapshot-based review identifier can be identical across distinct events.
    prior.payload["review_id"] = grant.review_id
    assert recovery.pending_qa_recheck(detail, workspace, grant)
    report.write_text("tampered")
    assert client.post(URL + "/resume", json=dict(sync=True, qa_recheck=grant.model_dump())).status_code == 409
    assert not calls and not reviews and not control.attachments


def test_candidate_handoff_pins_latest_delivery_without_changing_it(blocked, amended):
    _, workspace, _, grant, *_ = blocked
    detail, _, _, authorize, _ = amended
    delivery = next(d for d in reversed(detail.deliverables) if d.instance_id == "frontend")
    delivery.self_check_commands = []
    delivery.unresolved_issues = ["Browser unavailable"]
    delivery.help_requests = [m.HelpRequest(
        request_id="layout", work_order_id=delivery.order_id, from_instance_id=delivery.instance_id,
        suggested_role_id="qa", needed_capability="verification", discovered_dependency="Browser unavailable",
        blocks_current_order=False)]
    digest = review_evidence.VerificationHandoff.fingerprint(delivery)
    authorize(verification_handoff_sha256=digest)
    delivery.unresolved_issues.append("new finding")
    assert recovery.pending_qa_recheck(detail, workspace, grant) is None
    delivery.unresolved_issues.pop()
    pm = Mock(workspace=workspace, runner=Mock(spec=["attach_review_evidence"]))
    pm.store.get_project_detail.return_value = detail
    pm._context.return_value = (detail.brief, detail.specs[-1])
    recovery.resume(pm, grant.project_id, qa_recheck=grant)
    handoff = pm.runner.attach_review_evidence.call_args.kwargs["handoff"]
    assert pm._advance.call_args.kwargs["handoff"] is handoff
    assert pm._event.call_args.kwargs["verification_handoff_sha256"] == handoff.digest == digest
    assert handoff.delivery == delivery and delivery.unresolved_issues == ["Browser unavailable"]
    assert handoff.checks == {}
