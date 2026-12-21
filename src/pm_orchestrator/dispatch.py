"""Turn a small, unambiguous planning reply into a reviewable dispatch. No tools run here."""

from __future__ import annotations

import hashlib
import json
import re

from pm_orchestrator import memory, models as m
from pm_orchestrator.features import FeatureSettings
from pm_orchestrator.handoff import _shared_read_scope
from pm_orchestrator.interfaces import OrchestratorError, PolicyViolationError
from pm_orchestrator.orchestrator import _is_verifier, _overlaps, _scope_roots
from pm_orchestrator.policy import review_paths
from pm_orchestrator.registry import RoleRegistry
from pm_orchestrator.verification import review_risks
from pm_orchestrator.workspace import _sensitive, normalize_relative


_READ = {'list_files', 'read_file', 'diff_file', 'search_files'}
_EDIT = {'write_file', 'edit_file'}
_ID = re.compile(r'[\w-][\w.-]{0,79}')
_NEEDS_INTAKE = re.compile(r'契约|核心流程|重构|(?:修改|变更|调整)接口|接口(?:修改|变更|调整)|'
                           r'\b(?:refactor(?:ing)?|shared contract|core flow|breaking change)\b', re.IGNORECASE)


def context_key(config: m.ProjectHarnessConfig, features: FeatureSettings, registry: RoleRegistry) -> str:
    """The preview is specific to these presets, role definitions and acceptance rules."""
    values = [config.model_dump(exclude={'max_consultants'}), features.model_dump(),
              [r.model_dump() for r in registry.list_roles()]]
    return hashlib.sha256(json.dumps(values, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def _safe_scope(scopes: list[str]) -> bool:
    for scope in scopes:
        if len(scope) > 512 or _sensitive(scope) or {'.git', '.pm-agent'}.intersection(scope.casefold().split('/')):
            return False
        try:
            if normalize_relative(scope, pattern=True) != scope:
                return False
        except PolicyViolationError:
            return False
    return True


def _limit_tools(pm, member: m.RoleAssignment, verifier: bool) -> bool:
    """Intersect with the role before showing a preview. Actual grants are issued again at execution."""
    role = pm.registry.get(member.role_id)
    phase = m.Phase.VERIFICATION if verifier else m.Phase.EXECUTION
    tools = _READ.copy()
    if not verifier:
        tools.update(_EDIT)
    if member.allowed_environments is not None and set(member.allowed_environments) != {'isolated'}:
        return False
    read_only = member.read_only or (verifier and not role.default_write_scope)
    if member.allowed_commands and not read_only:
        if len(member.allowed_commands) > 8 or any(
            not s.isprintable() or not s.strip() or len(s) > 500 or pm.policy.is_sensitive_command(s)
            for s in member.allowed_commands
        ):
            return False
        tools.add('run_command')
    if member.allowed_tools is not None:
        tools.intersection_update(member.allowed_tools)
    member.allowed_tools = [t for t in pm.policy.resolve_effective_tools(role, phase) if t in tools]
    if 'run_command' not in member.allowed_tools:
        member.allowed_commands = []
    if member.allowed_environments is None:
        member.allowed_environments = ['isolated']
    return bool(member.allowed_tools and (verifier or _EDIT.intersection(member.allowed_tools)))


def prepare(pm, pid: str, flow: m.Workflow, proposal: m.DispatchProposal) -> m.DispatchPreview | None:
    """Admit only directly assignable work. Anything ambiguous uses ordinary PM intake."""
    plan = flow.plan
    features = pm.features
    raw = proposal.model_dump_json()
    if (not plan or len(raw) > 24000 or memory.redact(raw) != raw or not proposal.summary.strip()
            or m.ChangeIntent.REFACTOR in (flow.change_intent, proposal.change_intent)
            or set(proposal.risk_signals) - {m.RiskCategory.UI_CHANGE}
            or _NEEDS_INTAKE.search(plan.content + '\n' + raw)
            or review_risks(plan.write_scope, plan.content + '\n' + raw)
            or review_paths(plan.write_scope).triggered_roles):
        return None
    proposal = proposal.model_copy(deep=True)
    members = proposal.selected_members
    ids = [c.id for c in proposal.acceptance_criteria]
    if (len(ids) != len(set(ids)) or not any(c.mandatory for c in proposal.acceptance_criteria)
            or any(not _ID.fullmatch(c.id) or not c.description.strip() or len(c.description) > 1000
                   for c in proposal.acceptance_criteria)):
        return None
    needs_qa = features.qa_enabled and features.work_orders_enabled
    qa = [a for a in members if a.role_id == 'qa']
    if len(qa) != int(needs_qa):
        return None
    seen = {'pm', 'review', 'system', 'user'}
    assigned = {}
    roots = []
    for member in members:
        actor, role = member.instance_id, member.role_id
        if (not _ID.fullmatch(actor) or actor.casefold() in seen or not pm.registry.has(role)
                or (pm.registry.has(actor, include_disabled=True) and actor != role)
                or not member.rationale.strip() or len(member.rationale) > 1000
                or not _safe_scope(member.read_scope or []) or not _safe_scope(member.write_scope)):
            return None
        seen.add(actor.casefold())
        if role == 'qa':
            if (not _is_verifier(pm.registry.get(role)) or member.write_scope or member.deliverable_owner_for
                    or set(member.review_focus) - set(ids)):
                return None
        else:
            if (role not in {'implementer', 'ui', 'docs'} or member.read_only or not member.write_scope
                    or not member.deliverable_owner_for or member.review_focus
                    or set(member.write_scope) - set(_shared_read_scope(member.write_scope, plan.write_scope))
                    or set(member.write_scope) - set(_shared_read_scope(member.write_scope, member.read_scope))
                    or review_paths(member.write_scope).triggered_roles):
                return None
            current = _scope_roots(member)
            if not all(current) or _overlaps(current, roots):
                return None
            roots.extend(current)
            for cid in member.deliverable_owner_for:
                if cid in assigned:
                    return None
                assigned[cid] = member
        if not _limit_tools(pm, member, role == 'qa'):
            return None
    if set(assigned) != set(ids):
        return None
    for criterion in proposal.acceptance_criteria:
        verifier = qa[0] if needs_qa else assigned[criterion.id]
        if criterion.verifiable_by not in (verifier.instance_id, verifier.role_id):
            return None
    config = pm.runner.harness_config
    resolve = getattr(pm.runner, 'effective_binding', config.resolve)
    routes = []
    for member in members:
        args = member.role_id, member.instance_id, member.routing_tier
        binding = resolve(*args)
        routes.append(m.DispatchRoute(instance_id=member.instance_id, binding=binding, source=config.route_source(*args)))
    return m.DispatchPreview(proposal=proposal, routes=routes, context_key=context_key(config, features, pm.registry),
                             decision_refs={i.item_id: i.version for i in memory.confirmed_decisions(pm.store, pid, flow)})


def as_brief(pid: str, plan: m.DraftPlan, approved: str) -> m.RequirementBrief:
    if not plan.dispatch_preview:
        raise OrchestratorError('此计划没有可复用的派工预览')
    return m.RequirementBrief(project_id=pid, user_request=approved, **plan.dispatch_preview.proposal.model_dump())
