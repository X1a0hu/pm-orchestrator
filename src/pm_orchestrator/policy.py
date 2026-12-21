"""Project policy for role tools, human approvals, and diff-based review routing."""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from uuid import uuid4
from threading import RLock

from pydantic import Field

from pm_orchestrator.interfaces import ApprovalRequiredError, PolicyViolationError
from pm_orchestrator.models import (
    ApprovalDecision, ApprovalRequest, ApprovalStatus, DiffRoutingFinding, Phase, RoleManifest,
    StrictModel, TaskGrant, WorkOrder, WorkOrderStatus,
)
from pm_orchestrator.workspace import foreign_owned, in_scope, normalize_relative


_READ = ('list_files', 'read_file', 'search_files', 'diff_file')
_EDIT = ('write_file', 'edit_file')
_BUILD = (*_READ, *_EDIT, 'run_command')
_REFACTOR_FS = ('move_file', 'delete_file')
_RELEASE = (*_READ, 'run_command', 'deploy_release')
_TOOLS_BY_PHASE = {
    Phase.INTAKE: _READ, Phase.PLANNING: _READ, Phase.REVIEW: _READ,
    Phase.EXECUTION: (*_BUILD, *_REFACTOR_FS), Phase.VERIFICATION: _BUILD, Phase.RELEASE: _RELEASE,
}
_ENVIRONMENTS = ('isolated', 'local', 'dev', 'development', 'test', 'staging', 'production', 'prod')
_PRODUCTION = {'prod', 'production'}
_APPROVAL_TOOLS = {*_BUILD, *_REFACTOR_FS, 'deploy_release'}
_RISKY_SHELL = re.compile(
    r'\b(?:kubectl|terraform|helm|aws|gcloud|az)(?:\.exe)?\b|deploy|secret|password|token|'
    r'\b(?:printenv|env|setenv|kubeconfig|credentials|environ|environmentvariables?)\b|\.pm-agent\b|'
    r'(?:^|[\\/\s])\.(?:aws|kube|azure|ssh|gnupg|config[\\/]gcloud)(?:[\\/\s]|$)|'
    r'\b(?:drop|truncate)\s+(?:table|schema|database)\b|\bdelete\s+from\b|'
    r'\brm\s+(?:-[^\s;&|]+\s+)*-[^\s;&|]*[rf]\b|\bremove-item\b[^\n;&|]*-recurse\b|'
    r'\b(?:set|set.exe)\s*(?:[&|;>]|$)|prod_|api[_-]?key', re.IGNORECASE,
)


class ProjectPolicyConfig(StrictModel):
    # Controls discovery of an unassigned production release tool. Even when enabled,
    # executing it requires a work order and a matching, live human decision.
    allow_production_deploy: bool = False
    grant_ttl_minutes: int = Field(default=45, ge=1, le=1440)
    approval_ttl_minutes: int = Field(default=30, gt=0)
    sensitive_env_prefixes: list[str] = Field(default_factory=lambda: [
        'PROD_', 'AWS_', 'AZURE_', 'GCP_', 'GOOGLE_APPLICATION_CREDENTIALS', 'KUBECONFIG',
        'GITHUB_TOKEN', 'OPENAI_API_KEY',
    ])
    allowed_tools_by_phase: dict[Phase, list[str]] = Field(default_factory=lambda: {
        phase: list(tools) for phase, tools in _TOOLS_BY_PHASE.items()
    })
    allowed_tools_by_environment: dict[str, list[str]] = Field(default_factory=lambda: {
        env: [*_BUILD, *_REFACTOR_FS, 'deploy_release'] for env in _ENVIRONMENTS
    })


def _expires_after(request: ApprovalRequest, now: datetime) -> bool:
    try:
        expires = datetime.fromisoformat(request.expires_at)
        return expires > now
    except (ValueError, TypeError):
        return False


class PolicyEngine:
    def __init__(self, config: ProjectPolicyConfig | None = None) -> None:
        self.config = config or ProjectPolicyConfig()
        self._lock = RLock()
        self._grants: dict[str, TaskGrant] = {}
        self._require_grants = False
        self._used_approvals: set[str] = set()

    def require_task_grants(self) -> None:
        """Bind this engine to a coordinator. Unsigned standalone calls are no longer valid."""
        with self._lock:
            self._require_grants = True

    def issue(self, order: WorkOrder) -> TaskGrant:
        """The in-process lease is authoritative. Stored grants are only an audit history."""
        if order.status != WorkOrderStatus.IN_PROGRESS:
            raise PolicyViolationError('仅执行中的任务可获得临时授权')
        with self._lock:
            if order.order_id in self._grants:
                raise PolicyViolationError('已有生效的工单授权')
            order.attempt_id = 'attempt-' + uuid4().hex
            now = datetime.now(timezone.utc)
            grant = TaskGrant(**order.model_dump(include=TaskGrant.model_fields.keys() & WorkOrder.model_fields.keys()),
                issued_snapshot=order.base_snapshot, issued_at=now.isoformat(), expires_at=(now + timedelta(minutes=self.config.grant_ttl_minutes)).isoformat())
            self._require_grants = True
            self._grants[order.order_id] = grant
            return grant.model_copy(deep=True)

    def revoke(self, order: WorkOrder, reason: str) -> TaskGrant | None:
        with self._lock:
            grant = self._grants.get(order.order_id)
            if not grant or grant.attempt_id != order.attempt_id:
                return None
            del self._grants[order.order_id]
            grant.revoked_at = datetime.now(timezone.utc).isoformat()
            grant.reason = reason
            return grant

    def check_grant(self, order: WorkOrder, tool: str | None = None, *, now: datetime | None = None) -> None:
        with self._lock:
            if not self._require_grants and not order.attempt_id:
                return  # Standalone library usage only, never on a coordinator's policy.
            grant = self._grants.get(order.order_id)
            if (not grant or order.status != WorkOrderStatus.IN_PROGRESS or
                    datetime.fromisoformat(grant.expires_at) <= (now or datetime.now(timezone.utc)) or
                    any(getattr(order, k) != getattr(grant, k) for k in TaskGrant.model_fields.keys() & WorkOrder.model_fields.keys())
                    or tool and tool not in grant.allowed_tools):
                raise PolicyViolationError('工单授权已失效或与当前执行轮次不符')

    def rebase_grant(self, order: WorkOrder, snapshot: str) -> None:
        # Only the coordinator may rebase a disjoint parallel stage, immediately before promotion.
        with self._lock:
            self.check_grant(order)
            if order.attempt_id:
                self._grants[order.order_id].base_snapshot = snapshot
            order.base_snapshot = snapshot

    def resolve_effective_tools(self, role: RoleManifest, phase: Phase, work_order: WorkOrder | None = None,
                                environment: str = 'isolated') -> list[str]:
        if phase not in role.phases or (work_order and work_order.role_id != role.id):
            return []
        env = environment.strip().lower()
        allowed = set(self.config.allowed_tools_by_phase.get(phase, ()))
        allowed.intersection_update(self.config.allowed_tools_by_environment.get(env, ()))
        if phase != Phase.EXECUTION:
            allowed.difference_update(_REFACTOR_FS)
        if phase in {Phase.INTAKE, Phase.PLANNING, Phase.REVIEW}:
            allowed.intersection_update(_READ)
        if work_order and (work_order.allowed_tools or work_order.attempt_id):
            allowed.intersection_update(work_order.allowed_tools)
        if env in _PRODUCTION and work_order is None and not self.config.allow_production_deploy:
            allowed.discard('deploy_release')
        return [tool for tool in dict.fromkeys(role.requested_tools_by_phase.get(phase, [])) if tool in allowed]

    def validate_approval(self, request: ApprovalRequest, decision: ApprovalDecision, *, now: datetime | None = None) -> bool:
        instant = now or datetime.now(timezone.utc)
        return (
            decision.approved and request.approval_id == decision.approval_id
            and request.operation == decision.operation and request.artifact_version == decision.artifact_version
            and request.status in (ApprovalStatus.PENDING, ApprovalStatus.APPROVED) and _expires_after(request, instant)
        )

    def is_sensitive_command(self, operation: str, target_environment: str = 'isolated') -> bool:
        return bool(target_environment.strip().lower() in _PRODUCTION or _RISKY_SHELL.search(operation)
                    or any(p and p.casefold() in operation.casefold() for p in self.config.sensitive_env_prefixes))

    def check_operation(
        self, *, project_id: str, work_order: WorkOrder, role: RoleManifest, tool_name: str, operation: str,
        target_environment: str, artifact_version: str, diff_summary: str = '', impact: str = '', rollback_plan: str = '',
        approvals: list[ApprovalDecision] | None = None, approval_requests: list[ApprovalRequest] | None = None,
        phase: Phase | None = None,
    ) -> None:
        self.check_grant(work_order, tool_name)
        if work_order.allowed_commands is not None and tool_name == 'run_command' and operation not in work_order.allowed_commands:
            raise PolicyViolationError('工单未授权该命令')
        if work_order.phase and phase and phase != work_order.phase:
            raise PolicyViolationError('工单阶段与本次授权不符')
        if work_order.project_id != project_id or work_order.role_id != role.id:
            raise PolicyViolationError('Work order does not belong to this project and role')
        phase = phase or work_order.phase
        if phase is None:
            # The protocol's work-order entry point executes builds, QA checks, or releases.
            if tool_name == 'deploy_release' and Phase.RELEASE in role.phases:
                phase = Phase.RELEASE
            else:
                phase = next((p for p in (Phase.EXECUTION, Phase.VERIFICATION, Phase.RELEASE) if p in role.phases),
                             role.phases[0])
        env = target_environment.strip().lower()
        if work_order.allowed_environments is not None and env not in work_order.allowed_environments:
            raise PolicyViolationError('工单未授权该目标环境')
        if tool_name not in self.resolve_effective_tools(role, phase, work_order, env):
            raise PolicyViolationError(f'{role.id} cannot use {tool_name} during {phase} in {env}')
        shell_risk = tool_name == 'run_command' and self.is_sensitive_command(operation, env)
        if env not in _PRODUCTION and tool_name != 'deploy_release' and not shell_risk:
            return
        if not operation.strip() or not artifact_version.strip():
            raise PolicyViolationError('A high-risk operation must name the operation and artifact version')
        now = datetime.now(timezone.utc)
        decisions = {d.approval_id: d for d in approvals or []}
        pending = None
        for request in approval_requests or []:
            # New IDs also bind the entry point, preventing a shell from reusing a
            # deploy-tool grant for an identically spelled operation. Existing opaque
            # request IDs still use the binding provided by the published contracts.
            request_tool, separator, _ = request.approval_id.partition(':')
            if separator and request_tool in _APPROVAL_TOOLS and request_tool != tool_name:
                continue
            if (request.project_id != project_id or request.work_order_id != work_order.order_id
                    or request.requested_by != work_order.instance_id or request.operation != operation
                    or request.artifact_version != artifact_version or request.target_environment.strip().lower() != env):
                continue
            decision = decisions.get(request.approval_id)
            if decision and self.validate_approval(request, decision, now=now):
                with self._lock:
                    if request.approval_id in self._used_approvals:
                        raise PolicyViolationError('本次审批已使用，不得重复执行')
                    self._used_approvals.add(request.approval_id)
                return
            if not decision and request.status == ApprovalStatus.PENDING and _expires_after(request, now):
                pending = request
        if pending is None:
            pending = ApprovalRequest(
                approval_id=f'{tool_name}:{uuid4().hex}', project_id=project_id, work_order_id=work_order.order_id,
                requested_by=work_order.instance_id, operation=operation, target_environment=env,
                artifact_version=artifact_version, diff_summary=diff_summary or f'{work_order.title} ({artifact_version})',
                impact=impact or f'{tool_name} requested for {env}', rollback_plan=rollback_plan or '待审批人核实回滚方案',
                created_at=now.isoformat(), expires_at=(now + timedelta(minutes=self.config.approval_ttl_minutes)).isoformat(),
            )
        raise ApprovalRequiredError(pending)

    def audit_diff_for_routing(self, *, changed_files: list[str], write_scope: list[str], shared_file_owners: dict[str, str],
                               instance_id: str, contract_paths: list[str] | None = None) -> DiffRoutingFinding:
        paths = sorted({normalize_relative(p) for p in changed_files})
        finding = review_paths(paths, contract_paths)
        for path in paths:
            if not in_scope(path, write_scope):
                finding.out_of_scope_files.append(path)
                finding.reasons.append(f'超出工单写入范围: {path}')
            if foreign_owned(path, shared_file_owners, instance_id):
                finding.touched_shared_files.append(path)
                finding.reasons.append(f'其他成员负责的共享文件: {path}')
        return finding


def review_paths(paths: list[str], contract_paths: list[str] | None = None) -> DiffRoutingFinding:
    """Use the same risk signals for planned scopes and actual changed files."""
    finding = DiffRoutingFinding()
    roles: set[str] = set()
    layers: set[str] = set()
    for path in paths:
        lower = path.casefold()
        parts = set(re.split(r'[/_.-]+', lower))
        if (contract_paths and in_scope(path, contract_paths)) or any(t in lower for t in ('contract', 'schema', 'openapi', 'types')):
            finding.touched_contract_files.append(path)
            roles.add('qa')
            finding.reasons.append(f'接口契约需要验证: {path}')
        if any(t in lower for t in ('auth', 'rbac', 'acl', 'permission', 'secret', 'token', 'security')):
            roles.add('security')
            finding.reasons.append(f'涉及安全或权限: {path}')
        if any(t in lower + '/' for t in ('dockerfile', 'docker-compose', 'deploy/', '.github/', '.env', 'k8s', 'helm', 'terraform')):
            roles.add('devops')
            finding.reasons.append(f'涉及部署环境: {path}')
        layers.update(parts & {'frontend', 'backend'})
        if 'api' in parts or 'migration' in lower:
            roles.add('qa')
            finding.reasons.append(f'API 或数据迁移需要验证: {path}')
    if layers == {'frontend', 'backend'}:
        roles.add('qa')
        finding.reasons.append('前后端同时变更，需要跨模块验证')
    finding.triggered_roles = sorted(roles)
    return finding
