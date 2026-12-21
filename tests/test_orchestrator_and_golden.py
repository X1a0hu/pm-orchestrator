"""Five end-to-end workflows against isolated, in-memory protocol implementations."""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from fnmatch import fnmatchcase

import pytest

from pm_orchestrator import models as m
from pm_orchestrator.cli import DEMO_REQUESTS, DemoRunner
from pm_orchestrator.interfaces import ApprovalRequiredError, OrchestratorError, PolicyViolationError
from pm_orchestrator.orchestrator import PMOrchestrator
from pm_orchestrator.registry import RoleRegistry


class MemoryStore:
    def workflow(self, project_id):
        return m.Workflow()

    def __init__(self):
        self.projects, self.briefs, self.specs, self.orders = {}, {}, {}, {}
        self.proposals, self.reviews, self.deliveries = defaultdict(list), defaultdict(list), defaultdict(list)
        self.evidence, self.reports, self.requests = {}, {}, {}
        self.decisions, self.operations, self.events = defaultdict(list), {}, defaultdict(list)
        self.operation_history = []
        self.exchanges = {}

    def create_project(self, project_id, user_request, initial_snapshot):
        assert project_id not in self.projects
        self.projects[project_id] = m.ProjectSnapshotView(project_id=project_id, user_request=user_request,
                                                            status="created", current_snapshot=initial_snapshot)

    def update_project_status(self, project_id, *, status=None, current_snapshot=None,
                              code_accepted=None, deployed_to_production=None):
        updates = dict(status=status, current_snapshot=current_snapshot, code_accepted=code_accepted,
                       deployed_to_production=deployed_to_production)
        for name, value in updates.items():
            if value is not None:
                setattr(self.projects[project_id], name, value)

    def get_project_view(self, project_id):
        view = deepcopy(self.projects[project_id])
        spec = self.get_latest_spec(project_id)
        view.current_spec_version = spec.version if spec else 0
        view.latest_review = self.get_latest_review(project_id)
        view.work_orders = [o for o in self.list_work_orders(project_id) if not o.answer_for]
        view.pending_approvals = [r for r in self.list_approval_requests(project_id) if r.status == m.ApprovalStatus.PENDING]
        return view

    def save_brief(self, brief):
        self.briefs[brief.project_id] = deepcopy(brief)

    def get_brief(self, project_id):
        return deepcopy(self.briefs.get(project_id))

    def save_proposal(self, project_id, proposal):
        self.proposals[project_id].append(deepcopy(proposal))

    def list_proposals(self, project_id, round_number=None):
        return deepcopy([p for p in self.proposals[project_id] if round_number in (None, p.round_number)])

    def save_spec(self, spec):
        self.specs[spec.project_id, spec.version] = deepcopy(spec)

    def get_latest_spec(self, project_id):
        return deepcopy(max((s for (p, _), s in self.specs.items() if p == project_id), key=lambda s: s.version, default=None))

    def save_spec_review(self, project_id, review):
        self.reviews[project_id, review.spec_version].append(deepcopy(review))

    def list_spec_reviews(self, project_id, spec_version):
        return deepcopy(self.reviews[project_id, spec_version])

    def save_work_order(self, order):
        self.orders[order.order_id] = deepcopy(order)

    def get_work_order(self, order_id):
        return deepcopy(self.orders.get(order_id))

    def list_work_orders(self, project_id):
        return deepcopy([o for o in self.orders.values() if o.project_id == project_id])

    def save_help_exchange(self, exchange, *orders):
        self.exchanges[exchange.project_id, exchange.request.work_order_id, exchange.request.request_id] = deepcopy(exchange)
        for order in orders:
            self.save_work_order(order)

    def list_help_exchanges(self, project_id):
        return deepcopy([x for x in self.exchanges.values() if x.project_id == project_id])

    def save_deliverable(self, project_id, deliverable):
        self.deliveries[project_id].append(deepcopy(deliverable))

    def list_deliverables(self, project_id, order_id=None):
        return deepcopy([d for d in self.deliveries[project_id] if order_id in (None, d.order_id)])

    def save_evidence(self, evidence):
        self.evidence[evidence.evidence_id] = deepcopy(evidence)

    def list_evidence(self, project_id, *, only_fresh=False, snapshot_hash=None):
        return deepcopy([e for e in self.evidence.values() if e.project_id == project_id and (not only_fresh or not e.stale)
                         and snapshot_hash in (None, e.snapshot_hash)])

    def invalidate_evidence_for_snapshot(self, project_id, new_snapshot_hash, affected_criteria_ids=None):
        expired = [e for e in self.list_evidence(project_id, only_fresh=True) if e.snapshot_hash != new_snapshot_hash
                   and (affected_criteria_ids is None or set(e.criteria_ids).intersection(affected_criteria_ids))]
        for e in expired:
            self.evidence[e.evidence_id].stale = True
        return len(expired)

    def save_review_report(self, report):
        self.reports[report.project_id] = deepcopy(report)

    def get_latest_review(self, project_id):
        return deepcopy(self.reports.get(project_id))

    def save_approval_request(self, request):
        self.requests[request.approval_id] = deepcopy(request)

    def list_approval_requests(self, project_id):
        return deepcopy([r for r in self.requests.values() if r.project_id == project_id])

    def save_approval_decision(self, project_id, decision):
        self.decisions[project_id].append(deepcopy(decision))
        self.requests[decision.approval_id].status = m.ApprovalStatus.APPROVED if decision.approved else m.ApprovalStatus.REJECTED

    def list_approval_decisions(self, project_id):
        return deepcopy(self.decisions[project_id])

    def save_external_operation(self, record):
        self.operations[record.op_id] = deepcopy(record)
        self.operation_history.append(record.status)

    def update_external_operation_status(self, op_id, status, external_ref=""):
        self.operations[op_id].status = status
        self.operations[op_id].external_ref = external_ref
        self.operation_history.append(status)

    def list_external_operations(self, project_id):
        return deepcopy([op for op in self.operations.values() if op.project_id == project_id])

    def append_event(self, event):
        row = event.model_copy(update={"seq": len(self.events[event.project_id]) + 1}, deep=True)
        self.events[event.project_id].append(row)
        return deepcopy(row)

    def list_events(self, project_id):
        return deepcopy(self.events[project_id])


class MemoryWorkspace:
    root_path = "memory://test"

    def __init__(self):
        self.files = {}

    def compute_snapshot(self):
        return hashlib.sha256(json.dumps(self.files, sort_keys=True).encode()).hexdigest()

    def list_files(self, glob_pattern="**/*"):
        return [p for p in self.files if glob_pattern == "**/*" or fnmatchcase(p, glob_pattern)]

    def read_file(self, relative_path):
        return self.files[relative_path]

    def write_file(self, relative_path, content, *, write_scope, shared_file_owners=None, instance_id=None):
        if not any(fnmatchcase(relative_path, pattern) for pattern in write_scope):
            raise PolicyViolationError(relative_path)
        self.files[relative_path] = content
        return relative_path

    def capture_file_hashes(self):
        return {p: hashlib.sha256(text.encode()).hexdigest() for p, text in self.files.items()}

    def diff_since_snapshot(self, base_files):
        now = self.capture_file_hashes()
        return [p for p in now.keys() | base_files.keys() if now.get(p) != base_files.get(p)]

    def run_command(self, command, *, project_id, work_order, role, policy, target_environment="isolated",
                    artifact_version="", timeout_seconds=30, approvals=None, approval_requests=None):
        raise AssertionError("Offline scenarios must never launch a process")


class MemoryPolicy:
    def resolve_effective_tools(self, role, phase, work_order=None, environment="isolated"):
        return list(role.requested_tools_by_phase[phase])

    def validate_approval(self, request, decision):
        return (decision.approved and decision.approval_id == request.approval_id and decision.operation == request.operation
                and decision.artifact_version == request.artifact_version
                and datetime.fromisoformat(request.expires_at) > datetime.now(timezone.utc))

    def check_operation(self, *, project_id, work_order, role, tool_name, operation, target_environment,
                        artifact_version, diff_summary="", impact="", rollback_plan="", approvals=None, approval_requests=None):
        assert tool_name in work_order.allowed_tools
        if any(r.operation == operation and r.target_environment == target_environment and r.artifact_version == artifact_version
               and self.validate_approval(r, d) for r in approval_requests or [] for d in approvals or []):
            return
        raise ApprovalRequiredError(m.ApprovalRequest(approval_id="approval-1", project_id=project_id,
            work_order_id=work_order.order_id, requested_by=work_order.instance_id, operation=operation,
            target_environment=target_environment, artifact_version=artifact_version, diff_summary=diff_summary,
            impact=impact, rollback_plan=rollback_plan,
            expires_at=(datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()))

    def audit_diff_for_routing(self, *, changed_files, write_scope, shared_file_owners, instance_id, contract_paths=None):
        return m.DiffRoutingFinding(out_of_scope_files=[p for p in changed_files if not any(fnmatchcase(p, g) for g in write_scope)],
            touched_shared_files=[p for p in changed_files if shared_file_owners.get(p, instance_id) != instance_id],
            triggered_roles=["security"] if any("auth" in p for p in changed_files) else [])


def system(scenario):
    workspace, policy = MemoryWorkspace(), MemoryPolicy()
    runner = DemoRunner(scenario, workspace, policy)
    return PMOrchestrator(RoleRegistry.load_default(), MemoryStore(), policy, workspace, runner)


def start(pm, scenario):
    return pm.start_project(DEMO_REQUESTS[scenario], project_id="p")


def test_button_only_wakes_implementer():
    pm = system("button")
    view = start(pm, "button")
    assert view.status == "completed" and view.code_accepted
    assert [(o.instance_id, o.role_id, o.status) for o in view.work_orders] == [("frontend", "implementer", "accepted")]
    assert [p.instance_id for p in pm.store.list_proposals("p")] == ["frontend"]
    assert pm.store.list_spec_reviews("p", 1) == []
    assert pm.store.get_latest_spec("p").status == "locked"
    assert pm.workspace.read_file("frontend/result.txt") == "保存"


def test_contract_objection_resolved_before_work_and_independent_qa():
    pm = system("contract")
    view = start(pm, "contract")
    assert view.status == "completed" and view.current_spec_version == 2
    objections = [r for r in pm.store.list_spec_reviews("p", 1) if r.clause_feedbacks[0].decision == "object"]
    assert [r.reviewer_instance_id for r in objections] == ["frontend"]
    assert {r.reviewer_instance_id for r in pm.store.list_spec_reviews("p", 2)} == {"backend", "frontend", "qa"}
    spec = pm.store.get_latest_spec("p")
    assert spec.status == "locked" and spec.contracts[0].examples[1].expected_output == {"status": 200, "items": []}
    assert {e.kind for e in spec.contracts[0].examples} == {"normal", "error"}
    events = [e.event_type for e in pm.store.list_events("p")]
    assert events.index("spec.locked") < events.index("work.started")
    qa = next(o for o in view.work_orders if o.role_id == "qa")
    assert set(qa.dependencies) == {o.order_id for o in view.work_orders if o.role_id != "qa"}
    assert [e.role_id for e in pm.store.list_evidence("p", only_fresh=True)] == ["qa"]
    assert view.latest_review.criteria_statuses[0].status == "verified"


def test_support_and_production_approval_survive_new_coordinator():
    pm = system("devops")
    view = start(pm, "devops")
    assert (view.status, view.code_accepted, view.deployed_to_production) == ("waiting_approval", True, False)
    assert len(view.pending_approvals) == 1
    by_role = {o.role_id: o for o in view.work_orders}
    assert by_role["devops"].status == "blocked" and by_role["qa"].status == "awaiting_review"
    assert pm.workspace.read_file("frontend/result.txt")
    assert "frontend" in [e.actor for e in pm.store.list_events("p") if e.event_type == "work.started"]
    pm = PMOrchestrator(pm.registry, pm.store, pm.policy, pm.workspace, pm.runner)
    view = pm.approve_and_resume("p", "approval-1", approved=True, approver="operator")
    assert (view.status, view.code_accepted, view.deployed_to_production) == ("completed", True, True)
    assert pm.store.operation_history == ["pending_dispatch", "dispatched_unknown", "confirmed_succeeded"]
    assert pm.approve_and_resume("p", "approval-1", approved=True, approver="again") == view
    assert len(pm.store.list_external_operations("p")) == 1


def test_release_approval_cannot_override_a_separate_review_blocker(monkeypatch):
    pm = system("devops")
    review = pm.runner.run_pm_review

    def blocked(**kwargs):
        report = review(**kwargs)
        report.code_accepted = True
        report.verdict = m.AuditVerdict.BLOCKED
        report.blocking_reasons = ["授权范围需要重新确认"]
        return report

    monkeypatch.setattr(pm.runner, "run_pm_review", blocked)
    view = start(pm, "devops")
    assert view.status == "waiting_approval" and not view.code_accepted
    with pytest.raises(OrchestratorError, match="尚未通过"):
        pm.approve_and_resume("p", "approval-1", approved=True, approver="operator")
    assert not pm.store.list_external_operations("p")
    assert pm.approve_and_resume("p", "approval-1", approved=False, approver="operator").status == "blocked"


def test_iteration_rechecks_new_snapshot_and_only_dispatches_affected_members():
    pm = system("button")
    previous = start(pm, "button")
    old_id = previous.latest_review.criteria_statuses[0].evidence_ids[0]
    view = pm.iterate("p", "请把按钮文案改为另存为")
    assert view.status == "completed" and view.current_spec_version == 2
    assert view.current_snapshot != previous.current_snapshot
    assert [o.instance_id for o in view.work_orders if o.spec_version == 2] == ["frontend"]
    assert pm.workspace.read_file("frontend/result.txt") == "另存为"
    assert pm.store.evidence[old_id].stale and old_id not in view.latest_review.criteria_statuses[0].evidence_ids
    assert {e.snapshot_hash for e in pm.store.list_evidence("p", only_fresh=True)} == {view.current_snapshot}


def test_rework_targets_only_named_order_and_trips_circuit(monkeypatch):
    pm = system("contract")
    original = pm.runner.run_pm_review

    def reject(**kwargs):
        report = original(**kwargs)
        target = next(o for o in kwargs['work_orders'] if o.instance_id == 'backend')
        report.verdict = m.AuditVerdict.CHANGES_REQUESTED
        report.rework_instructions = [m.ReworkInstruction(order_id=target.order_id, instance_id="backend",
            reason="空列表语义仍有差异", required_changes=["重新验证无结果样例"])]
        return report

    monkeypatch.setattr(pm.runner, 'run_pm_review', reject)
    view = start(pm, "contract")
    orders = {o.instance_id: o for o in view.work_orders}
    assert view.status == "blocked" and not view.code_accepted
    assert orders["backend"].status == "blocked" and orders["backend"].rework_count == orders["backend"].max_reworks
    assert "重新验证无结果样例" in orders["backend"].rework_feedback
    assert orders["frontend"].rework_count == orders["qa"].rework_count == 0
    executions = [e.actor for e in pm.store.list_events("p") if e.event_type == "work.started"]
    assert executions.count('backend') == 3 and executions.count('frontend') == 1
    assert executions.count('qa') == 3


def test_unresolved_objection_stays_blocked_after_last_round(monkeypatch):
    pm = system("contract")
    original = pm.runner.run_member_spec_review

    def object_again(**kwargs):
        review = original(**kwargs)
        if review.reviewer_instance_id == 'frontend':
            review.clause_feedbacks = [m.ClauseFeedback(clause_id="S1", decision="object", basis_or_conflict="权限未定义",
                consequence="用户可见结果不明确", resolution_condition="由产品负责人确认")]
        return review

    monkeypatch.setattr(pm.runner, 'run_member_spec_review', object_again)
    view = start(pm, "contract")
    assert view.status == "waiting_user" and view.current_spec_version == 2
    assert pm.store.get_latest_spec("p").status == "blocked" and not view.work_orders
    assert "产品负责人" in pm.store.get_latest_spec("p").blocked_reason


@pytest.mark.parametrize("invalid", ["reject", "expired", "snapshot"])
def test_invalid_approval_cannot_dispatch(invalid):
    pm = system("devops")
    view = start(pm, "devops")
    request = view.pending_approvals[0]
    if invalid == "expired":
        pm.store.requests[request.approval_id].expires_at = '2000-01-01T00:00:00+00:00'
    if invalid == "snapshot":
        pm.workspace.files['frontend/result.txt'] = 'new content'
    view = pm.approve_and_resume("p", request.approval_id, approved=invalid != "reject", approver="operator")
    assert view.status == "blocked" and not view.deployed_to_production
    assert not pm.store.list_approval_decisions("p")[0].approved
    assert pm.store.list_external_operations("p") == []


def test_pm_cannot_mark_a_missing_qa_measurement_verified(monkeypatch):
    pm = system("contract")
    run = pm.runner.run_member_execution
    review = pm.runner.run_pm_review

    def no_evidence(**kwargs):
        deliverable, _ = run(**kwargs)
        return deliverable, []

    def unsupported_green(**kwargs):
        report = review(**kwargs)
        report.criteria_statuses[0].status = 'verified'
        report.criteria_statuses[0].evidence_ids = ['fabricated']
        report.verdict = m.AuditVerdict.ACCEPTED
        return report

    monkeypatch.setattr(pm.runner, 'run_member_execution', no_evidence)
    monkeypatch.setattr(pm.runner, 'run_pm_review', unsupported_green)
    view = start(pm, "contract")
    assert view.status == "blocked" and not view.code_accepted
    assert view.latest_review.criteria_statuses[0].status == 'unverified'
    assert view.latest_review.criteria_statuses[0].evidence_ids == []


def test_incremental_frontend_change_reuses_unchanged_backend_signature(monkeypatch):
    pm = system("contract")
    assert start(pm, "contract").status == "completed"
    old_evidence = pm.store.list_evidence("p", only_fresh=True)[0]
    run = pm.runner.run_member_execution
    review = pm.runner.run_member_spec_review
    reviewers = []

    def sign(**kwargs):
        reviewers.append(kwargs['assignment'].instance_id)
        return review(**kwargs)

    def change_presentation(**kwargs):
        order = kwargs['work_order']
        if order.instance_id == 'frontend':
            pm.workspace.write_file('frontend/empty-label.txt', '暂无项目', write_scope=order.write_scope)
        return run(**kwargs)

    monkeypatch.setattr(pm.runner, 'run_member_execution', change_presentation)
    monkeypatch.setattr(pm.runner, 'run_member_spec_review', sign)
    view = pm.iterate('p', '接口保持原约定，空列表显示暂无项目')
    assert view.status == 'completed' and view.current_spec_version == 3
    assert reviewers == ['frontend', 'qa']
    assert {o.instance_id for o in view.work_orders if o.spec_version == 3} == {'frontend', 'qa'}
    assert pm.store.evidence[old_evidence.evidence_id].stale
    assert pm.store.list_evidence('p', only_fresh=True)[0].snapshot_hash == view.current_snapshot


def test_missing_release_receipt_requires_reconciliation_and_never_replays(monkeypatch):
    pm = system('devops')
    pending = start(pm, 'devops').pending_approvals[0]
    run = pm.runner.run_member_execution

    def without_receipt(**kwargs):
        deliverable, evidence = run(**kwargs)
        deliverable.self_check_commands.clear()
        return deliverable, evidence

    monkeypatch.setattr(pm.runner, 'run_member_execution', without_receipt)
    view = pm.approve_and_resume('p', pending.approval_id, approved=True, approver='operator')
    assert view.status == 'reconciling_operation' and not view.deployed_to_production
    assert pm.store.list_external_operations('p')[0].status == 'dispatched_unknown'
    assert pm.approve_and_resume('p', pending.approval_id, approved=True, approver='operator') == view


def test_scope_violation_and_missing_security_plugin_block_the_changed_order(monkeypatch):
    pm = system('button')
    pm.registry = RoleRegistry({role.id: role for role in pm.registry.list_roles() if role.id != 'security'})
    run = pm.runner.run_member_execution

    def unexpected_change(**kwargs):
        pm.workspace.files['auth/config'] = 'unexpected'
        return run(**kwargs)

    monkeypatch.setattr(pm.runner, 'run_member_execution', unexpected_change)
    view = start(pm, 'button')
    assert view.status == 'blocked' and not view.code_accepted
    assert view.work_orders[0].status == 'blocked'
    events = [e for e in pm.store.list_events('p') if e.event_type == 'work.blocked']
    assert any('auth/config' in e.payload['reason'] for e in events)
    assert any('security' in e.payload['reason'] and 'AC1' in e.payload['criteria_ids'] for e in events)


def test_uninstalled_initial_role_blocks_intake_before_work(monkeypatch):
    pm = system('button')
    intake = pm.runner.run_pm_intake

    def missing_plugin(**kwargs):
        brief = intake(**kwargs)
        brief.selected_members[0].role_id = 'ui-specialist'
        return brief

    monkeypatch.setattr(pm.runner, 'run_pm_intake', missing_plugin)
    view = start(pm, 'button')
    assert view.status == 'blocked' and not view.work_orders
    event = pm.store.list_events('p')[-1]
    assert event.payload['missing_roles'] == {'ui-specialist': ['AC1']}
