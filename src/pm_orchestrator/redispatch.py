"""A new confirmation for a legacy, read-only attempt with an unchanged candidate."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass

from pm_orchestrator import delivery, dispatch, memory
from pm_orchestrator import models as m
from pm_orchestrator.cross_review import (
    ReviewBlocked,
    model_key,
    review_candidates,
    verified_audit,
)
from pm_orchestrator.features import FeatureSettings
from pm_orchestrator.harnesses import (
    CustomAPIConfigStore,
    resolved_model,
    selected_backend,
)
from pm_orchestrator.orchestrator import _is_verifier
from pm_orchestrator.policy import PolicyEngine, review_paths
from pm_orchestrator.recovery import _matches_plan, _resumable_spec
from pm_orchestrator.registry import RoleRegistry
from pm_orchestrator.verification import review_risks
from pm_orchestrator.workspace import WorkspaceManager


@dataclass(frozen=True)
class Proposal:
    offer: m.RedispatchOffer
    brief: m.RequirementBrief
    backends: set[m.HarnessBackend]
    config: m.ProjectHarnessConfig


def _pin_routes(config, writer, workspace, config_store) -> m.ProjectHarnessConfig:
    """Freeze the models for this action, without changing the saved session defaults."""
    pinned = config.model_copy(deep=True)
    defaults = {}

    def name(binding):
        if (binding.model or '').strip():
            return binding.model.strip()
        if binding.backend not in defaults:
            defaults[binding.backend] = resolved_model(binding, workspace.root_path, config_store)
        return defaults[binding.backend]

    pinned.default_model = name(config.default_binding())
    for role in {'pm', 'review', 'qa', writer.role_id, writer.instance_id}:
        if binding := pinned.role_bindings.get(role):
            binding.model = name(binding)
    if binding := pinned.tier_bindings.get(writer.routing_tier):
        binding.model = name(binding)
    return pinned


def _empty_attempt(detail: m.ProjectDetailResponse, snapshot: str) -> bool:
    """Check durable evidence, never infer an empty attempt from a chat message."""
    view, plan, brief = detail.view, detail.workflow.plan, detail.brief
    spec = _resumable_spec(detail, snapshot, m.SpecStatus.LOCKED)
    if (not spec or not dispatch.blocked_assignment(detail) or plan.dispatch_preview or not plan.token
            or plan.revision < 1 or not plan.content.strip() or not detail.created_at or not detail.workspace_path
            or spec.contracts or spec.contract_paths or spec.shared_file_owners or spec.preservation_contract
            or detail.resume_available or detail.pending_turns or detail.workspace_busy or view.deployed_to_production
            or detail.approval_requests or detail.approval_decisions or detail.external_operations
            or detail.answer_orders or detail.help_exchanges or detail.baseline_runs or detail.evidence or detail.delivery
            or len(view.work_orders) != 1 or len(brief.selected_members) != 1 or brief.open_questions
            or len(detail.grants) != 1 or len(detail.deliverables) != 1 or spec.acceptance_criteria != brief.acceptance_criteria):
        return False
    order, grant, result = view.work_orders[0], detail.grants[0], detail.deliverables[0]
    review = view.latest_review
    if (not review or review.verdict != m.AuditVerdict.BLOCKED or review.code_accepted or review.deployed_to_production
            or review.execution_complete or review.rework_instructions or review.author_models
            or review.spec_version != spec.version or review.project_id != view.project_id
            or review.snapshot_hash != snapshot or review.reviewed_attempts != {order.order_id: order.attempt_id}
            or sorted(row.criterion_id for row in review.criteria_statuses) != sorted(order.criteria_ids)
            or any(row.status != 'unverified' or row.evidence_ids or row.assurance != 'none' for row in review.criteria_statuses)
            or order.project_id != view.project_id or not order.attempt_id or grant.issued_snapshot != snapshot
            or order.dependencies or order.contract_ids or result.criteria_claimed or result.help_replies
            or order.base_snapshot != snapshot or result.base_snapshot != snapshot or result.result_snapshot != snapshot
            or result.order_id != order.order_id or result.attempt_id != order.attempt_id
            or result.instance_id != order.instance_id or result.role_id != order.role_id or result.spec_version != spec.version):
        return False
    batch, _ = view.current_batch(detail.events)
    confirmed = next((e for e in reversed(detail.events) if e.event_type == 'plan.confirmed'), None)
    if (not confirmed or confirmed.actor != 'pm' or not _matches_plan(confirmed, plan)
            or confirmed.project_id != view.project_id or batch.project_id != view.project_id
            or not confirmed.seq < batch.seq or batch.actor != 'pm' or batch.payload.get('previous_orders') != []
            or confirmed.payload.get('lightweight') is not True or confirmed.payload.get('rework_limit') != 0):
        return False
    base = batch.payload.get('batch_base_files')
    if (not isinstance(base, dict) or not all(isinstance(k, str) and isinstance(v, str) and v.isascii()
                                             for k, v in base.items()) or WorkspaceManager.snapshot_for(base) != snapshot):
        return False
    audit = verified_audit(detail, batch, order, result, status=m.WorkOrderStatus.BLOCKED)
    receipts = [e for e in detail.events if e.seq > batch.seq and e.event_type in {
        'work.started', 'diff.audited', 'work.finished', 'project.reviewed'}]
    if not audit or [e.event_type for e in receipts] != ['work.started', 'diff.audited', 'work.finished', 'project.reviewed']:
        return False
    last = receipts[-1]
    return (last.actor == 'pm' and last.project_id == view.project_id and last.payload.get('snapshot') == snapshot
            and last.payload.get('review_id') == review.review_id and last.payload.get('verdict') == 'blocked'
            and last.payload.get('reviewed_attempts') == review.reviewed_attempts and last.payload.get('lightweight') is True
            and last.payload.get('code_accepted') is False and last.payload.get('deployed_to_production') is False)


def prepare(detail: m.ProjectDetailResponse, workspace: WorkspaceManager, snapshot: str,
            flags: FeatureSettings, registry: RoleRegistry, store, *, config_store=None) -> Proposal | None:
    """Bind the preview to the current settings, original plan and the one closed attempt."""
    if (not flags.work_orders_enabled or not flags.qa_enabled or not registry.has('qa')
            or not _empty_attempt(detail, snapshot)):
        return None
    plan, brief, config = detail.workflow.plan, detail.brief, detail.harness_config
    member = brief.selected_members[0]
    order = detail.view.work_orders[0]
    ids = [c.id for c in brief.acceptance_criteria]
    verifiers = {member.instance_id.casefold(), member.role_id.casefold(), 'qa'}
    if (not dispatch._ID.fullmatch(member.instance_id) or member.instance_id.casefold() in {'pm', 'qa', 'review', 'user', 'system'}
            or (registry.has(member.instance_id, include_disabled=True) and member.instance_id != member.role_id)
            or set(brief.risk_signals) - {m.RiskCategory.UI_CHANGE, m.RiskCategory.CORE_FLOW}
            or review_risks(plan.write_scope, plan.content) or set(review_paths(plan.write_scope).triggered_roles) - {'qa'}
            or detail.workflow.change_intent not in {None, m.ChangeIntent.AUTO, brief.change_intent}
            or len(set(plan.write_scope)) != len(plan.write_scope) or member.routing_tier != order.routing_tier
            or set(member.allowed_tools or []) != {'apply_patch', *order.allowed_tools}
            or member.allowed_commands and 'run_command' not in order.allowed_tools
            or set(member.write_scope) != set(plan.write_scope) or member.read_scope != order.read_scope
            or member.allowed_commands != order.allowed_commands or member.allowed_environments != order.allowed_environments
            or len(ids) != len(set(ids)) or sorted(ids) != sorted(order.criteria_ids) or not any(c.mandatory for c in brief.acceptance_criteria)
            or any(not dispatch._ID.fullmatch(c.id) or not c.description.strip() for c in brief.acceptance_criteria)
            or any(c.verifiable_by.strip().casefold() not in verifiers for c in brief.acceptance_criteria)
            or detail.auto_delivery_enabled and not all(delivery.allowed(p) for p in plan.write_scope)):
        return None
    # Reusing a revision with a different set of decisions would change the task.
    next_flow = detail.workflow.model_copy(update={'mode': 'plan', 'revision': plan.revision + 1})
    decisions = {i.item_id: i.version for i in memory.confirmed_decisions(store, detail.view.project_id, next_flow)}
    if decisions != detail.workflow.decision_refs:
        return None
    policy = PolicyEngine()
    files = set(workspace.list_files())
    writer = dispatch.sandbox_writer(member, plan, files, config, registry, policy, workspace)
    qa_role = registry.get('qa')
    qa_tools = ['list_files', 'read_file', 'diff_file', 'search_files', 'run_command']
    # _order strips commands from manifests restricted to passive inspection.
    # This QA keeps the command tool but never receives a file mutation tool.
    if (not writer or not _is_verifier(qa_role) or not qa_role.default_write_scope
            or not set(qa_tools) <= set(policy.resolve_effective_tools(qa_role, m.Phase.VERIFICATION))):
        return None
    # A scoped development copy may lack Python imports. QA independently
    # chooses its checks on the full filtered candidate, never a worker's shell string.
    tests = [c.rsplit(' ', 1)[-1] for c in writer.allowed_commands if not c.startswith('node ')]
    guidance = '独立检查变更，运行回归检查，逐项记录真实结果。通过 proposed_verification_commands 提交隔离验证命令。'
    if tests:
        guidance += '请覆盖以下测试文件并报告结果：' + '、'.join(tests)
    if len(guidance) > 1200:
        return None
    if writer.read_scope is not None:
        writer.allowed_commands = [c for c in writer.allowed_commands if c.startswith('node ')]
    writer.deliverable_owner_for = ids
    writer.review_focus = []
    writer.task_guidance = ('仅编辑现有目标文件。按本次工单提交授权的隔离自测，完整回归交给独立 QA。'
                            if writer.allowed_commands else '仅编辑现有目标文件。所有命令检查交给独立 QA。')
    qa = m.RoleAssignment(role_id='qa', instance_id='qa', review_focus=ids, allowed_tools=qa_tools,
                          allowed_environments=['isolated'], rationale='在完整隔离副本中独立核验所有原验收项。',
                          task_guidance=guidance)
    config = _pin_routes(config, writer, workspace, config_store or CustomAPIConfigStore(workspace.root_path))
    author = config.resolve(writer.role_id, writer.instance_id, writer.routing_tier)
    author_key = model_key(author.model or '')
    if not author_key:
        raise ReviewBlocked('无法确认开发成员的默认模型。请在会话模型设置里为开发成员明确选择模型。')

    def independent(primary=None):
        return next((b for b in review_candidates(config, [qa], primary)
                     if model_key(b.model or '') not in {'', author_key}), None)

    qa_route = config.resolve('qa')
    verifier, reviewer = independent(qa_route), independent()
    if not verifier or not reviewer:
        raise ReviewBlocked('独立复核需要与开发成员不同的模型。请为 QA 或代码终审指定另一个模型。')
    revised = brief.model_copy(update={
        'selected_members': [writer, qa],
        'acceptance_criteria': [c.model_copy(update={'verifiable_by': 'qa'}) for c in brief.acceptance_criteria],
    })
    if dispatch.assignment_issues(revised, plan, files, registry, policy, flags):
        return None
    context = [detail.view.project_id, detail.created_at, detail.workspace_path, detail.auto_delivery_enabled,
               plan.model_dump(), detail.view.latest_review.review_id, order.attempt_id, revised.model_dump(),
               decisions, detail.harness_config.model_dump(), dispatch.context_key(config, flags, registry)]
    key = hashlib.sha256(json.dumps(context, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    offer = m.RedispatchOffer(key=key, writer_model=author.model, qa_model=verifier.model,
                              reviewer_model=reviewer.model, criteria_count=len(ids))
    routes = [author, qa_route, verifier, reviewer, config.resolve('pm')]
    return Proposal(offer, revised, {selected_backend(b) for b in routes}, config)
