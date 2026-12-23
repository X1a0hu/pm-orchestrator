"""Check PM assignments and prepare plan previews before issuing any task grants."""

from __future__ import annotations

import hashlib
import json
import re

from pm_orchestrator import memory, models as m
from pm_orchestrator.features import FeatureSettings
from pm_orchestrator.handoff import _shared_read_scope
from pm_orchestrator.interfaces import OrchestratorError, PolicyViolationError
from pm_orchestrator.orchestrator import _WRITE_TOOLS, _assignment_tools, _is_verifier, _overlaps, _scope_roots
from pm_orchestrator.policy import review_paths
from pm_orchestrator.registry import RoleRegistry
from pm_orchestrator.verification import review_risks
from pm_orchestrator.workspace import _sensitive, in_scope, normalize_relative


_READ = {'list_files', 'read_file', 'diff_file', 'search_files'}
_EDIT = {'write_file', 'edit_file'}
_ID = re.compile(r'[\w-][\w.-]{0,79}')
_NEEDS_INTAKE = re.compile(r'契约|核心流程|重构|(?:修改|变更|调整)接口|接口(?:修改|变更|调整)|'
                           r'\b(?:refactor(?:ing)?|shared contract|core flow|breaking change)\b', re.IGNORECASE)
_LOCAL_CHECK = re.compile(r'(?:node (?:--input-type=module --check <|--check) (?P<js>[\w./-]+\.[cm]?js)|'
                          r'(?:python3? -m )?pytest(?: -[qvxs]+)* (?P<test>[\w./-]+\.py))')


# Only fixed diagnostics go back to intake or into the event stream. In particular,
# never copy a rejected tool name, command or private task guidance into either.
INTAKE_FEEDBACK = {
    'team': '使用有效且不重复的成员实例，至少安排一名可写入的开发者。',
    'tools': '开发成员没有有效的写入工具。编辑已有文件使用 read_file 和 edit_file，新建使用 write_file，不能填 apply_patch。',
    'scope': '开发成员没有可交付的文件。让 write_scope 落在已确认范围内，read_scope 覆盖分配的文件。',
    'read': '修改已有文件需要 read_file 和覆盖目标文件的 read_scope。',
    'create': 'edit_file 只能修改已有文件。新文件需要 write_file。',
    'commands': '已列出自测命令，但角色和成员授权的交集中没有 run_command。',
    'self_check': '本轮需要开发自测。安排可在 isolated 环境运行检查的成员，列出可执行的自测命令。',
    'environment': '自测必须在 isolated 环境执行，allowed_environments 应为 ["isolated"]。',
}


def blocked_assignment(detail: m.ProjectDetailResponse) -> str:
    """Explain old, empty read-only dispatches without converting them into permission to retry."""
    view, brief, plan = detail.view, detail.brief, detail.workflow.plan
    if (detail.mode != 'live' or detail.workflow.mode != 'execute' or not brief or not plan
            or view.status != 'blocked' or detail.candidate_changed or view.pending_approvals
            or view.current_snapshot != plan.snapshot or view.code_accepted or detail.running):
        return ''
    batch, orders = view.current_batch(detail.events)
    if not batch or len(orders) != 1 or batch.payload.get('batch_base_snapshot') != plan.snapshot:
        return ''
    order, = orders
    if (order.phase != m.Phase.EXECUTION or order.status != m.WorkOrderStatus.BLOCKED
            or order.spec_version != view.current_spec_version
            or order.answer_for or order.write_scope or order.rework_count
            or not _WRITE_TOOLS.isdisjoint(order.allowed_tools)
            or any(d.changed_files or d.self_check_commands for d in detail.deliverables if d.order_id == order.order_id)
            or any(op.work_order_id == order.order_id for op in [*detail.approval_requests, *detail.external_operations])):
        return ''
    if any(a.instance_id == order.instance_id and a.role_id == order.role_id and not a.read_only
           and a.write_scope and 'apply_patch' in (a.allowed_tools or []) for a in brief.selected_members):
        return ('上次派工的编辑工具名不匹配，开发成员只拿到只读权限。'
                '没有写回文件，也没有宿主自测结果。旧工单已停止，继续工作需要确认新的派工。')
    return ''


def sandbox_assignment(pm, brief: m.RequirementBrief, plan: m.DraftPlan, files: set[str]) -> m.RequirementBrief | None:
    """Translate a repeated native patch proposal before any authority is issued.

    This is a new, host-checked proposal for known existing targets, never a
    change to an approved preview, work order, operation or running lease.
    """
    members = list(brief.selected_members)
    writers = [i for i, actor in enumerate(members) if actor.role_id != 'qa']
    if plan.dispatch_preview or len(writers) != 1 or len(members) > 2:
        return None
    index, = writers
    # _prepare_team may have attached an independent verifier. Preserve it
    # in place, including its route, checks and scope. Never repair two writers.
    if len(members) == 2:
        qa = members[1 - index]
        if (not pm.features.qa_enabled or not pm.features.work_orders_enabled
                or not _is_verifier(pm.registry.get(qa.role_id)) or qa.write_scope or qa.deliverable_owner_for
                or not qa.allowed_tools or set(qa.allowed_tools) - _READ - {'run_command'}
                or qa.allowed_environments != ['isolated']):
            return None
    replacement = sandbox_writer(members[index], plan, files, pm.runner.harness_config, pm.registry,
                                 pm.policy, pm.workspace)
    if not replacement:
        return None
    members[index] = replacement
    return brief.model_copy(update={'selected_members': members})


def sandbox_writer(member: m.RoleAssignment, plan: m.DraftPlan, files: set[str],
                   config: m.ProjectHarnessConfig, registry: RoleRegistry, policy, workspace) -> m.RoleAssignment | None:
    """Check an edit-only assignment using the same rules for a preview and an actual dispatch."""
    tools = set(member.allowed_tools or [])
    if (plan.dispatch_preview or member.role_id not in {'implementer', 'ui'} or member.read_only
            or not registry.has(member.role_id)
            or 'read_file' not in tools or not {'apply_patch', 'edit_file'}.intersection(tools)
            or tools - _READ - {'apply_patch', 'edit_file', 'run_command'}
            or not member.write_scope or not set(member.write_scope) <= set(plan.write_scope) & files
            or any(char in p for p in member.write_scope for char in '*?[')
            or not _safe_scope(member.write_scope) or not _safe_scope(member.read_scope or [])):
        return None
    route = config.resolve(member.role_id, member.instance_id, member.routing_tier)
    if route.backend not in {m.HarnessBackend.CODEX, m.HarnessBackend.ANTIGRAVITY}:
        return None
    if member.read_scope is not None and not all(in_scope(p, member.read_scope) for p in member.write_scope):
        return None
    role = registry.get(member.role_id)
    if not {'edit_file', 'read_file'} <= set(policy.resolve_effective_tools(role, m.Phase.EXECUTION)):
        return None

    # Only literal, project-local tests may be proposed again in the isolated
    # environment. No shell strings, deployments or arbitrary target changes.
    if member.allowed_environments not in (None, ['isolated'], ['local']):
        return None
    checks = []
    if 'run_command' in tools:
        if not member.allowed_commands or len(member.allowed_commands) > 8:
            return None
        for command in member.allowed_commands:
            match = _LOCAL_CHECK.fullmatch(command)
            if not match or policy.is_sensitive_command(command):
                return None
            target = match.group('js') or match.group('test')
            if target.startswith('-') or target not in member.write_scope:
                return None
            if command.startswith('node --check ') and target.endswith('.js'):
                # Plan the module check before issuing the exact command list.
                # The target grammar above excludes shell syntax and whitespace.
                try:
                    text = workspace.read_file(target, end_line=120)
                except (OSError, OrchestratorError):
                    return None
                if re.search(r'(?m)^\s*(?:import|export)\s', text):
                    command = f'node --input-type=module --check < {target}'
            checks.append(command)
    return member.model_copy(update={
        'allowed_tools': list(dict.fromkeys('edit_file' if name == 'apply_patch' else name
                                            for name in member.allowed_tools)),
        'allowed_environments': ['isolated'],
        'allowed_commands': checks,
    })


def _candidate_targets(left: list[str], right: list[str] | None) -> list[str]:
    """Include concrete paths matching a glob, even before a new file exists. Never used as a grant."""
    shared = _shared_read_scope(left, right)
    if right is None:
        return shared
    for rules, other in ((left, right), (right, left)):
        for rule in rules:
            if rule not in shared and not any(c in rule for c in '*?[') and rule != '.' and in_scope(rule, other):
                shared.append(rule)
    return shared


def _scope_issue(scope, read_scope, approved, files, tools):
    """Check feasibility, without changing the scope enforced on actual writes."""
    shared = _candidate_targets(scope, approved)
    if read_scope == [] or any(p in files and not in_scope(p, approved) for p in scope):
        return 'scope'
    explicit = [p for p in shared if p in files]
    if read_scope is not None and any(not in_scope(p, read_scope) for p in explicit):
        return 'read'
    visible = _candidate_targets(shared, read_scope)
    if visible and 'read_file' in tools and 'write_file' in tools:
        return None
    existing = bool(explicit) or any(in_scope(p, scope) and in_scope(p, approved)
                                     and (read_scope is None or in_scope(p, read_scope)) for p in files)
    if not existing and not visible:
        return 'scope'
    if existing and 'read_file' not in tools:
        return 'read'
    if not existing and 'edit_file' in tools and 'write_file' not in tools:
        return 'create'
    return None


def intake_issues(pm, brief: m.RequirementBrief, plan: m.DraftPlan, files: set[str]) -> list[str]:
    """Check an uncommitted PM proposal. Never change grants or run a worker to probe them."""
    return assignment_issues(brief, plan, files, pm.registry, pm.policy, pm.features)


def assignment_issues(brief: m.RequirementBrief, plan: m.DraftPlan, files: set[str], registry: RoleRegistry,
                      policy, features: FeatureSettings) -> list[str]:
    issues = []
    for member in brief.selected_members:
        role = registry.get(member.role_id)
        scope = member.write_scope or role.default_write_scope
        if (member.read_only or m.Phase.EXECUTION not in role.phases or not scope
                or (role.id == 'devops' and m.Phase.RELEASE in role.phases)):
            continue
        tools = _assignment_tools(policy, role, m.Phase.EXECUTION, member)
        if _WRITE_TOOLS.isdisjoint(tools):
            issues.append('tools')
        if member.allowed_commands and 'run_command' not in tools:
            issues.append('commands')
        elif features.lightweight_execution and 'run_command' not in tools:
            issues.append('self_check')
        if ('run_command' in tools and member.allowed_environments is not None
                and 'isolated' not in member.allowed_environments):
            issues.append('environment')

        try:
            if issue := _scope_issue(scope, member.read_scope, plan.write_scope, files, tools):
                issues.append(issue)
        except PolicyViolationError:
            issues.append('scope')
    return list(dict.fromkeys(issues))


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
