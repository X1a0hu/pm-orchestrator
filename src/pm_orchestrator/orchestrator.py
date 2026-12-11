"""Project coordination. The store is written here, never by a member agent."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Callable, Protocol, cast
from uuid import uuid4

from pm_orchestrator import models as m
from pm_orchestrator.interfaces import (
    AgentRunnerProtocol, ApprovalRequiredError, LLMClientProtocol, OrchestratorError,
    PolicyEngineProtocol, ProjectNotFoundError, StateStoreProtocol, WorkspaceManagerProtocol,
)
from pm_orchestrator.registry import RoleRegistry


class _ApprovalPolicy(Protocol):
    """Decision validation extension implemented by the project policy."""
    def validate_approval(self, request: m.ApprovalRequest, decision: m.ApprovalDecision) -> bool: ...


def _id(prefix: str) -> str:
    return f"{prefix}-{uuid4().hex}"


def _is_verifier(role: m.RoleManifest) -> bool:
    return m.Phase.VERIFICATION in role.phases and m.Phase.EXECUTION not in role.phases


def _criterion_ids(spec: m.UnifiedSpec | m.RequirementBrief) -> list[str]:
    return [item.id for item in spec.acceptance_criteria]


def _participants(contract: m.InterfaceContract) -> list[str]:
    return [contract.provider_instance_id, *contract.consumer_instance_ids]


def _review_targets(spec: m.UnifiedSpec, members: list[m.RoleAssignment]) -> dict[str, set[str]]:
    """Return the exact clauses each named instance must sign on this revision."""
    targets = {member.instance_id: set() for member in members}
    for clause in spec.clauses:
        if clause.owner_instance_id not in targets:
            raise OrchestratorError(f"条款 {clause.clause_id} 缺少负责人 {clause.owner_instance_id}")
        for name in clause.required_reviewers:
            matches = [x for x in members if x.instance_id == name]
            if not matches:
                matches = [x for x in members if x.role_id == name]
            if not matches:
                raise OrchestratorError(f"条款 {clause.clause_id} 缺少评审者 {name}")
            for member in matches:
                targets[member.instance_id].add(clause.clause_id)
    for contract in spec.contracts:
        parties = _participants(contract)
        related = [c for c in spec.clauses if contract.contract_id == c.clause_id
                   or contract.contract_id in c.details or c.owner_instance_id == parties[0]]
        for name in parties:
            if name not in targets:
                raise OrchestratorError(f"契约 {contract.contract_id} 缺少签核者 {name}")
            targets[name].update(c.clause_id for c in related or spec.clauses)
    for member in members:
        if member.review_focus:
            matched = [c.clause_id for c in spec.clauses if c.clause_id in member.review_focus
                       or set(c.related_criteria_ids).intersection(member.review_focus)]
            if matched or not targets[member.instance_id]:
                targets[member.instance_id].update(matched or [c.clause_id for c in spec.clauses])
    return targets


def _signed_content(spec: m.UnifiedSpec, instance_id: str, clause_ids: set[str]) -> tuple:
    clauses = [c for c in spec.clauses if c.clause_id in clause_ids]
    criteria = {i for c in clauses for i in c.related_criteria_ids}
    contracts = [c for c in spec.contracts if instance_id in _participants(c)
                 or any(c.contract_id in clause.details or c.contract_id == clause.clause_id for clause in clauses)]
    return clauses, contracts, [c for c in spec.acceptance_criteria if c.id in criteria], spec.shared_file_owners


class PMOrchestrator:
    def __init__(self, registry: RoleRegistry, store: StateStoreProtocol, policy: PolicyEngineProtocol,
                 workspace: WorkspaceManagerProtocol, runner: AgentRunnerProtocol, *,
                 max_negotiation_rounds: int = 2):
        if max_negotiation_rounds < 1:
            raise ValueError("max_negotiation_rounds must be positive")
        self.registry, self.store, self.policy = registry, store, policy
        self.workspace, self.runner = workspace, runner
        self.max_negotiation_rounds = max_negotiation_rounds

    def _event(self, project_id: str, event: str, actor: str = "pm", **payload) -> None:
        self.store.append_event(m.ProjectEvent(project_id=project_id, event_type=event,
                                               actor=actor, payload=payload))

    def get_status(self, project_id: str) -> m.ProjectSnapshotView:
        return self.store.get_project_view(project_id)

    def _message(self, pid: str, kind: str, content: str, *, role: str = 'pm', actor: str = 'pm', **metadata) -> None:
        if hasattr(self.store, 'save_message'):
            self.store.save_message(m.ConversationMessage(message_id=_id('msg'), project_id=pid, role=role,
                                    actor=actor, kind=kind, content=content, metadata=metadata))

    def _check_members(self, brief: m.RequirementBrief, members: list[m.RoleAssignment]) -> bool:
        missing = {a.role_id: a.deliverable_owner_for or _criterion_ids(brief)
                   for a in members if not self.registry.has(a.role_id)}
        if not missing and len({a.instance_id for a in members}) == len(members):
            return True
        self._event(brief.project_id, "team.blocked", missing_roles=missing,
                    reason="角色未安装或成员实例 ID 重复", criteria_ids=_criterion_ids(brief))
        self.store.update_project_status(brief.project_id, status="blocked", code_accepted=False)
        return False

    def start_project(self, user_request: str, *, project_id: str | None = None, interactive: bool = False,
                      resume_created: bool = False) -> m.ProjectSnapshotView:
        if not user_request.strip():
            raise OrchestratorError("需求不能为空")
        pid = project_id or _id("project")
        snapshot = self.workspace.compute_snapshot()
        existing = None
        if resume_created:
            try:
                existing = self.get_status(pid)
            except (KeyError, ProjectNotFoundError):
                pass
        if existing is None:
            self.store.create_project(pid, user_request, snapshot)
        elif existing.status == 'created' and existing.user_request == user_request:
            self.store.update_project_status(pid, current_snapshot=snapshot)
        else:
            raise OrchestratorError('项目已启动或需求与占位记录不一致')
        self._message(pid, 'request', user_request, role='user', actor='user')
        self._event(pid, "project.started", snapshot=snapshot, request=user_request)
        brief = self.runner.run_pm_intake(project_id=pid, user_request=user_request,
                                         available_roles=self.registry.list_roles(),
                                         workspace_files=self.workspace.list_files())
        if brief.project_id != pid:
            raise OrchestratorError("立项结果的项目编号不匹配")
        self.store.save_brief(brief)
        self._message(pid, 'status', f'立项完成：{brief.summary}')
        self._event(pid, "team.selected", members=[x.instance_id for x in brief.selected_members])
        if interactive and brief.open_questions:
            self.store.update_project_status(pid, status='clarifying')
            self._message(pid, 'question', '\n'.join(brief.open_questions), questions=brief.open_questions)
            self._event(pid, 'project.clarifying', questions=brief.open_questions)
        else:
            self._plan_and_execute(brief)
        return self.get_status(pid)

    def _plan_and_execute(self, brief: m.RequirementBrief, *, prior: m.UnifiedSpec | None = None, feedback: str = '') -> None:
        if self._check_members(brief, brief.selected_members):
            spec = self._negotiate(brief, brief.selected_members, prior=prior, feedback=feedback)
            if spec.status == m.SpecStatus.LOCKED:
                self._create_orders(brief, spec, brief.selected_members)
                self._advance(brief, spec)

    def answer_and_resume(self, project_id: str, answer: str, *, responder: str = 'user') -> m.ProjectSnapshotView:
        answer = answer.strip()
        if not answer:
            raise OrchestratorError('回答不能为空')
        status = self.get_status(project_id).status
        brief = self.store.get_brief(project_id)
        prior = self.store.get_latest_spec(project_id) if status == 'waiting_user' else None
        if (status not in {'clarifying', 'waiting_user'} or brief is None or
                (status == 'waiting_user' and (not prior or prior.status != m.SpecStatus.BLOCKED))):
            raise OrchestratorError('当前项目不在等待用户澄清或方案拍板状态')
        self._message(project_id, 'answer', answer, role='user', actor=responder)
        if status == 'clarifying':
            brief.assumptions.append(f'用户澄清：{answer}')
            brief.open_questions.clear()
            self.store.save_brief(brief)
            feedback, stage = f'用户澄清回答：{answer}', 'clarifying'
        else:
            feedback, stage = f'用户拍板决策：{answer}', 'planning'
        self._event(project_id, 'user.answered', responder, stage=stage)
        self._plan_and_execute(brief, prior=prior, feedback=feedback)
        return self.get_status(project_id)

    def _negotiate(self, brief: m.RequirementBrief, members: list[m.RoleAssignment], *,
                   prior: m.UnifiedSpec | None = None, feedback: str = "") -> m.UnifiedSpec:
        pid = brief.project_id
        self.store.update_project_status(pid, status="planning")
        self._event(pid, 'project.planning')
        proposals = []
        for member in members:
            proposal = self.runner.run_member_proposal(brief=brief, assignment=member,
                role=self.registry.get(member.role_id), round_number=1,
                prior_notes=[feedback] if feedback else None)
            if (proposal.instance_id, proposal.role_id) != (member.instance_id, member.role_id):
                raise OrchestratorError("方案草案署名与工单成员不匹配")
            self.store.save_proposal(pid, proposal)
            proposals.append(proposal)
        previous_reviews: list[m.SpecReview] = []
        outstanding: dict[str, set[str]] = {}
        baseline = prior
        previous_signatures = {r.reviewer_instance_id: r for r in self.store.list_spec_reviews(pid, prior.version)} if prior else {}
        affected = {member.instance_id for member in members}
        for turn in range(1, self.max_negotiation_rounds + 1):
            version = prior.version + 1 if prior else 1
            spec = self.runner.run_pm_synthesize_spec(brief=brief, proposals=proposals,
                prior_spec=prior, prior_reviews=previous_reviews, version=version)
            if spec.project_id != pid or spec.version != version:
                raise OrchestratorError("方案的项目或版本不匹配")
            issues = [*spec.user_decisions_needed]
            if spec.status == m.SpecStatus.BLOCKED or spec.blocked_reason:
                issues.append(spec.blocked_reason or "方案仍有阻塞")
            required = {c.id for c in brief.acceptance_criteria if c.mandatory}
            missing = required - {c.id for c in spec.acceptance_criteria if c.mandatory}
            if missing:
                issues.append(f"方案缺少强制验收项 {sorted(missing)}")
            if m.RiskCategory.SHARED_CONTRACT in brief.risk_signals and not spec.contracts:
                issues.append("跨角色接口缺少提供方、消费方及正常和异常样例")
            spec.status = m.SpecStatus.REVIEWING
            self.store.save_spec(spec)
            self._event(pid, "spec.reviewing", version=version, round=turn)
            previous_reviews = []
            try:
                targets = _review_targets(spec, brief.selected_members)
                if len(brief.selected_members) > 1 and not any(targets.values()):
                    issues.append("多成员方案缺少必需条款的定向签核者")
            except OrchestratorError as exc:
                targets = {}
                issues.append(str(exc))
            for member in brief.selected_members:
                needed = targets.get(member.instance_id, set()) | outstanding.get(member.instance_id, set())
                if not needed:
                    continue
                signature = previous_signatures.get(member.instance_id)
                if (baseline and signature and signature.role_id == member.role_id and member.instance_id not in affected
                        and not outstanding.get(member.instance_id)
                        and {f.clause_id for f in signature.clause_feedbacks if f.decision == m.ReviewDecision.APPROVE} == needed
                        and _signed_content(baseline, member.instance_id, needed) == _signed_content(spec, member.instance_id, needed)):
                    reused = signature.model_copy(update={"spec_version": version, "round_number": turn}, deep=True)
                    self.store.save_spec_review(pid, reused)
                    self._event(pid, "spec.signature_reused", member.instance_id, from_version=baseline.version,
                                version=version, clauses=sorted(needed))
                    continue
                # Give the runner explicit clause IDs also for implicit contract/focus reviewers.
                projection = spec.model_copy(deep=True)
                for clause in projection.clauses:
                    if clause.clause_id in needed and member.instance_id not in clause.required_reviewers:
                        clause.required_reviewers.append(member.instance_id)
                try:
                    review = self.runner.run_member_spec_review(spec=projection, assignment=member,
                        role=self.registry.get(member.role_id), round_number=turn)
                except OrchestratorError as exc:
                    issues.append(f"{member.instance_id} 无有效签核：{exc}")
                    outstanding[member.instance_id] = needed
                    continue
                if (review.spec_version, review.round_number, review.reviewer_instance_id, review.role_id) != (
                        version, turn, member.instance_id, member.role_id):
                    issues.append(f"{member.instance_id} 签核署名或版本不匹配")
                    outstanding[member.instance_id] = needed
                    continue
                self.store.save_spec_review(pid, review)
                previous_reviews.append(review)
                current_ids = {c.clause_id for c in spec.clauses}
                approved = {f.clause_id for f in review.clause_feedbacks if f.decision == m.ReviewDecision.APPROVE
                            and f.clause_id in current_ids}
                objections = [f for f in review.clause_feedbacks if f.decision == m.ReviewDecision.OBJECT]
                outstanding[member.instance_id] = (needed - approved) | {f.clause_id for f in objections}
                if outstanding[member.instance_id]:
                    issues.append(f"{member.instance_id} 未签核 {sorted(outstanding[member.instance_id])}")
                    issues.extend(f"{f.basis_or_conflict}；解除条件 {f.resolution_condition}" for f in objections)
                self._event(pid, "spec.feedback", member.instance_id, version=version,
                            objections=[f.model_dump(mode="json") for f in objections])
            if not issues:
                spec.status = m.SpecStatus.LOCKED
                self.store.save_spec(spec)
                self._message(pid, 'spec_update', f'方案 v{version} 已锁定：{spec.summary}', version=version)
                self._event(pid, "spec.locked", version=version)
                return spec
            spec.blocked_reason = "\n".join(issues)
            prior = spec
        spec.status = m.SpecStatus.BLOCKED
        spec.blocked_reason = "\n".join(issues)
        self.store.save_spec(spec)
        self.store.update_project_status(pid, status="waiting_user", code_accepted=False)
        self._message(pid, 'decision_needed', spec.blocked_reason, questions=spec.user_decisions_needed,
                      blocked_reason=spec.blocked_reason)
        self._event(pid, "spec.blocked", version=spec.version, reasons=issues)
        return spec

    def _order(self, spec: m.UnifiedSpec, member: m.RoleAssignment, goal: str, criteria: list[str],
               phase: m.Phase, dependencies: list[str], *, read_only: bool = False) -> m.WorkOrder:
        role = self.registry.get(member.role_id)
        order = m.WorkOrder(order_id=_id("work"), project_id=spec.project_id, instance_id=member.instance_id,
            role_id=role.id, title=f"{member.instance_id} · {phase.value}", goal=goal, spec_version=spec.version,
            base_snapshot=self.get_status(spec.project_id).current_snapshot,
            write_scope=[] if read_only else list(member.write_scope or role.default_write_scope),
            criteria_ids=criteria, dependencies=dependencies,
            contract_ids=[c.contract_id for c in spec.contracts if member.instance_id in _participants(c)])
        order.allowed_tools = self.policy.resolve_effective_tools(role, phase, work_order=order)
        if read_only:
            order.allowed_tools = [tool for tool in order.allowed_tools if tool in {"list_files", "read_file"}]
            if not order.allowed_tools:
                order.status = m.WorkOrderStatus.BLOCKED
                order.blocked_reason = "角色没有可用于本次只读复核的工具"
        self.store.save_work_order(order)
        self._event(spec.project_id, "work.created", member.instance_id, order_id=order.order_id,
                    criteria=criteria, goal=goal, dependencies=dependencies)
        return order

    def _create_orders(self, brief: m.RequirementBrief, spec: m.UnifiedSpec, members: list[m.RoleAssignment],
                       *, feedback: str = "", criteria: list[str] | None = None) -> None:
        pid = brief.project_id
        self._event(pid, "batch.started", previous_orders=[o.order_id for o in self.store.list_work_orders(pid)])
        implemented = []
        for member in sorted(members, key=lambda a: _is_verifier(self.registry.get(a.role_id))):
            role = self.registry.get(member.role_id)
            verifier = _is_verifier(role)
            clauses = [c for c in spec.clauses if c.owner_instance_id == member.instance_id]
            if not (verifier or member.deliverable_owner_for or clauses or feedback):
                continue
            assigned = set(member.deliverable_owner_for) | {i for c in clauses for i in c.related_criteria_ids}
            ids = [i for i in _criterion_ids(spec) if i in assigned]
            ids = criteria if criteria is not None else (_criterion_ids(spec) if verifier or not ids else ids)
            goal = "\n".join(filter(None, [feedback, member.rationale, *member.deliverable_owner_for,
                                          *(c.details for c in clauses)]))
            phase = m.Phase.VERIFICATION if verifier else m.Phase.EXECUTION
            if member.role_id == "devops" and m.Phase.RELEASE in role.phases and (m.RiskCategory.PRODUCTION_RELEASE in brief.risk_signals
                    or any(w in goal.lower() for w in ("deploy", "release", "部署", "发布", "上线"))):
                phase, goal = m.Phase.RELEASE, f"受控 release：{goal}"
            order = self._order(spec, member, goal, ids, phase, implemented.copy() if verifier else [],
                                read_only=verifier and not role.default_write_scope)
            if not verifier and phase != m.Phase.RELEASE:
                implemented.append(order.order_id)

    def _active_orders(self, pid: str) -> list[m.WorkOrder]:
        batches = (e for e in reversed(self.store.list_events(pid)) if e.event_type == "batch.started")
        batch = next(batches, None)
        old = set(batch.payload["previous_orders"]) if batch else set()
        return [o for o in self.store.list_work_orders(pid) if o.order_id not in old]

    def _block(self, order: m.WorkOrder, reason: str) -> None:
        order.status, order.blocked_reason = m.WorkOrderStatus.BLOCKED, reason
        self.store.save_work_order(order)
        self._event(order.project_id, "work.blocked", order.instance_id, order_id=order.order_id,
                    reason=reason, criteria_ids=order.criteria_ids)

    def _support(self, spec: m.UnifiedSpec, source: m.WorkOrder, role_id: str, goal: str, *,
                 review: bool, blocking: bool) -> None:
        if not self.registry.has(role_id):
            self._block(source, f"缺少角色 {role_id}，受阻验收项 {source.criteria_ids}：{goal}")
            return
        role = self.registry.get(role_id)
        instance = f"{role_id}@{source.order_id}"
        existing = self._active_orders(spec.project_id)
        support = next((o for o in existing if o.instance_id == instance), None)
        if not support:
            # Cyclic help chains cannot create ever more instances of the same capability.
            by_id = {o.order_id: o for o in existing}
            ancestor = source
            while True:
                if ancestor.role_id == role_id:
                    self._block(source, f"循环支援请求：{role_id}，{goal}")
                    return
                parent_id = ancestor.instance_id.rpartition("@")[2]
                if parent_id not in by_id:
                    break
                ancestor = by_id[parent_id]
            member = m.RoleAssignment(instance_id=instance, role_id=role_id, rationale=goal)
            phase = m.Phase.VERIFICATION if m.Phase.VERIFICATION in role.phases else m.Phase.EXECUTION
            if not review and role_id == "devops" and any(w in goal.lower() for w in ("release", "deploy", "生产", "发布", "部署", "上线")):
                phase, goal = m.Phase.RELEASE, f"受控 release：{goal}"
            support = self._order(spec, member, goal, source.criteria_ids, phase, [],
                                  read_only=review and role_id != "qa")
        if blocking and source.status != m.WorkOrderStatus.BLOCKED:
            if support.order_id in source.dependencies:
                self._block(source, f"支援完成后依赖仍未解决：{goal}")
            else:
                source.dependencies.append(support.order_id)
                source.status = m.WorkOrderStatus.PENDING
                source.rework_feedback.append(f"等待 {role_id} 支援后继续：{goal}")
                self.store.save_work_order(source)

    def _audit(self, spec: m.UnifiedSpec, order: m.WorkOrder, paths: list[str]) -> m.DiffRoutingFinding:
        finding = self.policy.audit_diff_for_routing(changed_files=paths, write_scope=order.write_scope,
            shared_file_owners=spec.shared_file_owners, instance_id=order.instance_id)
        unauthorized = [p for p in finding.touched_shared_files if spec.shared_file_owners.get(p) != order.instance_id]
        if finding.out_of_scope_files or unauthorized:
            self._block(order, f"越权文件 {sorted(set(finding.out_of_scope_files + unauthorized))}")
        self._event(spec.project_id, "diff.audited", order.instance_id, order_id=order.order_id,
                    finding=finding.model_dump(mode="json"))
        present = {o.role_id for o in self._active_orders(spec.project_id)}
        for role_id in set(finding.triggered_roles) - present:
            self._support(spec, order, role_id, f"复核实际变更 {', '.join(paths)}", review=True, blocking=False)
        return finding

    def _snapshot(self, pid: str, snapshot: str) -> None:
        self.store.invalidate_evidence_for_snapshot(pid, snapshot)
        self.store.update_project_status(pid, current_snapshot=snapshot, code_accepted=False,
                                         deployed_to_production=False)

    def _execute(self, spec: m.UnifiedSpec, order: m.WorkOrder, *, approval: m.ApprovalDecision | None = None,
                 request: m.ApprovalRequest | None = None) -> m.Deliverable | None:
        pid = spec.project_id
        order.base_snapshot = self.workspace.compute_snapshot()
        if self.get_status(pid).current_snapshot != order.base_snapshot:
            self._snapshot(pid, order.base_snapshot)
        base_files = self.workspace.capture_file_hashes()
        order.status, order.blocked_reason = m.WorkOrderStatus.IN_PROGRESS, ""
        self.store.save_work_order(order)
        self._event(pid, "work.started", order.instance_id, order_id=order.order_id, version=spec.version)
        try:
            deliverable, evidence = self.runner.run_member_execution(spec=spec, work_order=order,
                role=self.registry.get(order.role_id), approvals=[approval] if approval else [],
                approval_requests=[request] if request else [])
        except Exception as exc:
            # A tool can change files before the next tool asks for approval or fails.
            snapshot = self.workspace.compute_snapshot()
            if snapshot != order.base_snapshot:
                self._snapshot(pid, snapshot)
                self._audit(spec, order, self.workspace.diff_since_snapshot(base_files))
            if order.status == m.WorkOrderStatus.BLOCKED:
                return None
            if isinstance(exc, ApprovalRequiredError):
                pending = exc.approval_request
                if (pending.project_id, pending.work_order_id, pending.requested_by) != (pid, order.order_id, order.instance_id):
                    self._block(order, "审批申请不属于当前工单")
                    return None
                self.store.save_approval_request(pending)
                self._message(pid, 'approval_request', f'请审批 {pending.target_environment} 操作：{pending.operation}',
                              **pending.model_dump(include={'approval_id', 'operation', 'target_environment',
                                                           'artifact_version', 'impact', 'rollback_plan'}))
                self._event(pid, "approval.requested", order.instance_id, approval_id=pending.approval_id,
                            snapshot=snapshot, operation=pending.operation)
                self._block(order, f"等待审批 {pending.approval_id}：{pending.operation}")
                return None
            self._block(order, str(exc))
            if isinstance(exc, OrchestratorError):
                return None
            raise
        snapshot = self.workspace.compute_snapshot()
        if deliverable.changed_files or snapshot != order.base_snapshot:
            self._snapshot(pid, snapshot)
        if (deliverable.order_id, deliverable.instance_id, deliverable.role_id, deliverable.spec_version,
                deliverable.base_snapshot, deliverable.result_snapshot) != (
                order.order_id, order.instance_id, order.role_id, spec.version, order.base_snapshot, snapshot):
            self._audit(spec, order, self.workspace.diff_since_snapshot(base_files))
            self._block(order, "交付物署名、版本或快照与工单不匹配")
            return None
        self.store.save_deliverable(pid, deliverable)
        order.status = m.WorkOrderStatus.AWAITING_REVIEW
        self.store.save_work_order(order)
        paths = sorted(set(deliverable.changed_files) | set(self.workspace.diff_since_snapshot(base_files)))
        self._audit(spec, order, paths)
        if snapshot != order.base_snapshot:
            for verifier in self._active_orders(pid):
                if (verifier.order_id != order.order_id and _is_verifier(self.registry.get(verifier.role_id))
                        and verifier.status == m.WorkOrderStatus.AWAITING_REVIEW):
                    verifier.status = m.WorkOrderStatus.PENDING
                    self.store.save_work_order(verifier)
                    self._event(pid, "work.reverify", verifier.instance_id, order_id=verifier.order_id, snapshot=snapshot)
        if order.status == m.WorkOrderStatus.BLOCKED:
            return None
        for item in evidence:
            if ((item.project_id, item.produced_by, item.role_id, item.snapshot_hash) !=
                    (pid, order.instance_id, order.role_id, snapshot) or item.stale):
                self._block(order, "证据的来源或快照不匹配")
                return None
            self.store.save_evidence(item)
        for help_request in deliverable.help_requests:
            if (help_request.work_order_id, help_request.from_instance_id) != (order.order_id, order.instance_id):
                self._block(order, "支援请求不属于当前工单")
                break
            role_id = help_request.suggested_role_id
            if not role_id or not self.registry.has(role_id):
                role_id = next((r.id for r in self.registry.list_roles(False)
                                if help_request.needed_capability in r.capabilities), role_id)
            self._event(pid, "help.requested", order.instance_id, role=role_id, dependency=help_request.discovered_dependency)
            self._support(spec, order, role_id or help_request.needed_capability, help_request.discovered_dependency,
                          review=False, blocking=help_request.blocks_current_order)
        return deliverable

    def _dispatch_ready(self, spec: m.UnifiedSpec) -> list[m.WorkOrder]:
        while True:
            orders = self._active_orders(spec.project_id)
            done = {o.order_id for o in orders if o.status in (
                m.WorkOrderStatus.ACCEPTED, m.WorkOrderStatus.AWAITING_REVIEW)}
            ready = [o for o in orders if o.status in (m.WorkOrderStatus.PENDING, m.WorkOrderStatus.REWORK)
                     and done.issuperset(o.dependencies)]
            if not ready:
                return orders
            # Run verifiers after every currently schedulable implementation.
            self._execute(spec, min(ready, key=lambda o: _is_verifier(self.registry.get(o.role_id))))

    def _review(self, brief: m.RequirementBrief, spec: m.UnifiedSpec, orders: list[m.WorkOrder]) -> m.ReviewReport:
        pid = spec.project_id
        snapshot = self.workspace.compute_snapshot()
        view = self.get_status(pid)
        if view.current_snapshot != snapshot:
            self._snapshot(pid, snapshot)
            view = self.get_status(pid)
        order_ids = {o.order_id for o in orders}
        deliverables = [d for d in self.store.list_deliverables(pid) if d.order_id in order_ids]
        evidence = [e for e in self.store.list_evidence(pid, only_fresh=True, snapshot_hash=snapshot)
                    if e.project_id == pid and not e.stale and e.snapshot_hash == snapshot]
        findings = {e.payload['order_id']: m.DiffRoutingFinding.model_validate(e.payload['finding'])
                    for e in self.store.list_events(pid) if e.event_type == 'diff.audited'
                    and e.payload['order_id'] in order_ids}
        report = self.runner.run_pm_review(brief=brief, spec=spec, work_orders=orders,
            deliverables=deliverables, evidence=evidence, diff_findings=findings, current_snapshot=snapshot)
        if (report.project_id, report.spec_version, report.snapshot_hash) != (pid, spec.version, snapshot):
            raise OrchestratorError("终审报告的项目、方案版本或候选快照不匹配")
        statuses = {s.criterion_id: s for s in report.criteria_statuses}
        simple_copy = (len(brief.selected_members) == 1 and len(orders) == 1 and not spec.contracts
                       and orders[0].role_id == "implementer"
                       and set(brief.risk_signals) <= {m.RiskCategory.UI_CHANGE}
                       and any(word in brief.user_request.lower() for word in ("文案", "按钮文字", "button text", "button label", "copy change")))
        for criterion in spec.acceptance_criteria:
            status = statuses.get(criterion.id, m.CriterionStatus(criterion_id=criterion.id, status="unverified"))
            checks = [e for e in evidence if criterion.id in e.criteria_ids]
            # A passing QA check cannot override a failed independent safety review.
            verifier_failures = [e.evidence_id for e in checks if not e.passed and self.registry.has(e.role_id)
                                 and _is_verifier(self.registry.get(e.role_id))]
            verifier = criterion.verifiable_by.casefold()
            if self.registry.has(verifier) and _is_verifier(self.registry.get(verifier)):
                checks = [e for e in checks if e.role_id == verifier]
            elif any(o.role_id == "qa" and criterion.id in o.criteria_ids for o in orders):
                checks = [e for e in checks if e.role_id == "qa"]
            elif verifier in {r.id for r in self.registry.list_roles(False)}:
                checks = [e for e in checks if e.role_id == verifier]
            valid = [e.evidence_id for e in checks if e.passed]
            failed = list(dict.fromkeys([*verifier_failures, *(e.evidence_id for e in checks if not e.passed)]))
            self_checked = simple_copy and any(d.result_snapshot == snapshot and criterion.id in d.criteria_claimed
                and d.self_check_commands and all(c.exit_code == 0 for c in d.self_check_commands)
                and not d.unresolved_issues for d in deliverables[-1:])
            if failed:
                status = m.CriterionStatus(criterion_id=criterion.id, status="failed", evidence_ids=failed,
                                           notes="当前候选快照存在失败记录")
            elif status.status == "verified":
                if valid or self_checked:
                    status.evidence_ids = valid
                else:
                    status = m.CriterionStatus(criterion_id=criterion.id, status="unverified",
                                               notes="缺少绑定当前快照的通过证据")
            statuses[criterion.id] = status
        report.criteria_statuses = [statuses[c.id] for c in spec.acceptance_criteria]
        mandatory = [c.id for c in spec.acceptance_criteria if c.mandatory and statuses[c.id].status != "verified"]
        if mandatory and report.verdict == m.AuditVerdict.ACCEPTED:
            report.verdict = m.AuditVerdict.BLOCKED
            report.blocking_reasons.append(f"强制验收项尚未通过 {mandatory}")
        pending = {r.work_order_id for r in view.pending_approvals}
        incomplete = [o for o in orders if o.status not in (m.WorkOrderStatus.AWAITING_REVIEW, m.WorkOrderStatus.ACCEPTED)]
        unresolved = {d.order_id: d.unresolved_issues for d in deliverables}
        unsafe_to_accept = any(o.order_id not in pending for o in incomplete) or any(unresolved.values())
        if unsafe_to_accept and report.verdict == m.AuditVerdict.ACCEPTED:
            report.verdict = m.AuditVerdict.BLOCKED
            report.blocking_reasons.append("存在未完成的交付工单")
        code_only = (bool(pending) and report.code_accepted and report.verdict == m.AuditVerdict.BLOCKED
                     and not report.rework_instructions)
        report.code_accepted = (bool(orders) and not mandatory and not unsafe_to_accept
                                and (report.verdict == m.AuditVerdict.ACCEPTED or code_only))
        report.deployed_to_production = view.deployed_to_production
        self.store.save_review_report(report)
        self._message(pid, 'review_summary', f'终审 {report.verdict.value}：{report.summary}',
                      verdict=report.verdict, code_accepted=report.code_accepted)
        self._event(pid, "project.reviewed", snapshot=snapshot, verdict=report.verdict,
                    code_accepted=report.code_accepted, deployed_to_production=report.deployed_to_production,
                    unverified=mandatory)
        return report

    def _advance(self, brief: m.RequirementBrief, spec: m.UnifiedSpec) -> None:
        pid = spec.project_id
        while True:
            self.store.update_project_status(pid, status="execution")
            orders = self._dispatch_ready(spec)
            report = self._review(brief, spec, orders)
            if self.get_status(pid).pending_approvals:
                self.store.update_project_status(pid, status="waiting_approval", code_accepted=report.code_accepted)
                return
            if report.code_accepted:
                for order in orders:
                    order.status = m.WorkOrderStatus.ACCEPTED
                    self.store.save_work_order(order)
                self.store.update_project_status(pid, status="completed", code_accepted=True)
                self._event(pid, "project.completed", version=spec.version)
                return
            by_id = {o.order_id: o for o in orders}
            rework: dict[str, list[str]] = {}
            for instruction in report.rework_instructions:
                order = by_id.get(instruction.order_id)
                if (order and order.instance_id == instruction.instance_id
                        and order.status == m.WorkOrderStatus.AWAITING_REVIEW):
                    rework.setdefault(order.order_id, []).extend([instruction.reason, *instruction.required_changes])
            if report.verdict != m.AuditVerdict.CHANGES_REQUESTED or not rework:
                break
            for order_id, changes in rework.items():
                order = by_id[order_id]
                if order.rework_count >= order.max_reworks:
                    self._block(order, "达到返工上限：" + " / ".join(changes))
                    continue
                order.rework_count += 1
                order.rework_feedback.extend(changes)
                order.status = m.WorkOrderStatus.REWORK
                self.store.save_work_order(order)
                self._event(pid, "work.rework", order.instance_id, order_id=order_id, changes=changes)
                # Each downstream verifier must observe the result of the named repair.
                for verifier in orders:
                    if (_is_verifier(self.registry.get(verifier.role_id)) and order_id in verifier.dependencies
                            and verifier.status == m.WorkOrderStatus.AWAITING_REVIEW):
                        verifier.status = m.WorkOrderStatus.PENDING
                        self.store.save_work_order(verifier)
                for evidence in self.store.list_evidence(pid, only_fresh=True):
                    if set(evidence.criteria_ids).intersection(order.criteria_ids):
                        evidence.stale = True
                        self.store.save_evidence(evidence)
            if all(by_id[key].status == m.WorkOrderStatus.BLOCKED for key in rework):
                break
        self.store.update_project_status(pid, status="blocked", code_accepted=False)

    def _context(self, pid: str) -> tuple[m.RequirementBrief, m.UnifiedSpec]:
        brief, spec = self.store.get_brief(pid), self.store.get_latest_spec(pid)
        if brief is None or spec is None or spec.status != m.SpecStatus.LOCKED:
            raise OrchestratorError("项目尚无锁定方案")
        return brief, spec

    def approve_and_resume(self, project_id: str, approval_id: str, *, approved: bool,
                           approver: str, reason: str = "") -> m.ProjectSnapshotView:
        pid = project_id
        request = next((r for r in self.store.list_approval_requests(pid) if r.approval_id == approval_id), None)
        if request is None:
            raise OrchestratorError(f"项目中没有审批申请 {approval_id}")
        operations = [op for op in self.store.list_external_operations(pid) if op.approval_id == approval_id]
        if operations or request.status != m.ApprovalStatus.PENDING:
            # An unknown external outcome is reconciled externally, never automatically replayed.
            return self.get_status(pid)
        brief, spec = self._context(pid)
        order = self.store.get_work_order(request.work_order_id)
        if not order or order.project_id != pid or order.spec_version != spec.version or order.status != m.WorkOrderStatus.BLOCKED:
            raise OrchestratorError("审批未绑定当前受阻工单")
        decision = m.ApprovalDecision(approval_id=approval_id, approved=approved, approver=approver,
            operation=request.operation, artifact_version=request.artifact_version, reason=reason)
        snapshot = self.workspace.compute_snapshot()
        if self.get_status(pid).current_snapshot != snapshot:
            self._snapshot(pid, snapshot)
        matching_snapshot = any(e.event_type == "approval.requested" and e.payload["approval_id"] == approval_id
                                and e.payload["snapshot"] == snapshot for e in self.store.list_events(pid))
        valid = cast(_ApprovalPolicy, self.policy).validate_approval(request, decision) and matching_snapshot
        if approved and not valid:
            decision.approved = False
            decision.reason = f"批准无效（操作、有效期或快照不符）。{reason}"
        self.store.save_approval_decision(pid, decision)
        self._message(pid, 'approval_decision', decision.reason or ('同意执行' if decision.approved else '拒绝执行'),
                      role='user', actor=approver, approval_id=approval_id, approved=decision.approved)
        self._event(pid, "approval.decided", approver, approval_id=approval_id, approved=decision.approved,
                    reason=decision.reason)
        if not decision.approved:
            self._block(order, decision.reason or "审批人拒绝操作")
            status = "waiting_approval" if self.get_status(pid).pending_approvals else "blocked"
            self.store.update_project_status(pid, status=status)
            return self.get_status(pid)
        record = m.ExternalOperationRecord(op_id=approval_id, project_id=pid, work_order_id=order.order_id,
            approval_id=approval_id, operation=request.operation, target_environment=request.target_environment,
            artifact_version=request.artifact_version, status=m.ExternalOpStatus.PENDING_DISPATCH)
        self.store.save_external_operation(record)
        self.store.update_external_operation_status(record.op_id, m.ExternalOpStatus.DISPATCHED_UNKNOWN)
        self.store.update_project_status(pid, status="reconciling_operation")
        delivered = self._execute(spec, order, approval=decision, request=request)
        receipts = [] if delivered is None else [c for c in delivered.self_check_commands
            if c.command == request.operation and c.environment == request.target_environment]
        if receipts and all(c.exit_code == 0 for c in receipts):
            self.store.update_external_operation_status(record.op_id, m.ExternalOpStatus.CONFIRMED_SUCCEEDED,
                                                         external_ref=receipts[-1].stdout_excerpt)
            is_release = re.match(r"^(?:deploy(?:_release)?\b|release\b|helm\s+upgrade\b|kubectl\s+(?:apply|set\s+image)\b|发布|部署)",
                                  request.operation.strip(), re.IGNORECASE)
            if request.target_environment.lower() in {"prod", "production"} and is_release:
                self.store.update_project_status(pid, deployed_to_production=True)
        elif receipts:
            self.store.update_external_operation_status(record.op_id, m.ExternalOpStatus.CONFIRMED_FAILED,
                                                         external_ref=receipts[-1].stderr_excerpt)
            self._block(order, "外部操作返回失败")
        else:
            self._block(order, "外部操作缺少执行回执，须核对外部状态后再处理")
            self.store.update_project_status(pid, status="reconciling_operation")
            return self.get_status(pid)
        self._advance(brief, spec)
        return self.get_status(pid)

    def iterate(self, project_id: str, feedback: str) -> m.ProjectSnapshotView:
        pid = project_id
        if self.get_status(pid).status != "completed" or not feedback.strip():
            raise OrchestratorError("增量迭代需要已交付项目和非空反馈")
        brief, spec = self._context(pid)
        self._message(pid, 'iteration', feedback.strip(), role='user', actor='user')
        plan = self.runner.run_pm_incremental_analysis(brief=brief, spec=spec, feedback=feedback,
            available_roles=self.registry.list_roles(), workspace_files=self.workspace.list_files())
        self._event(pid, "iteration.planned", plan=plan.model_dump(mode="json"))
        if not self._check_members(brief, plan.affected_roles):
            return self.get_status(pid)
        self.store.update_project_status(pid, status="planning", code_accepted=False)
        members = {m.instance_id: m for m in brief.selected_members}
        members.update({m.instance_id: m for m in plan.affected_roles})
        brief = brief.model_copy(update={"selected_members": list(members.values())})
        self.store.save_brief(brief)
        if plan.needs_spec_revision:
            spec = self._negotiate(brief, plan.affected_roles, prior=spec,
                                   feedback=f"{feedback}\n{plan.spec_revision_reason}")
            if spec.status != m.SpecStatus.LOCKED:
                return self.get_status(pid)
        criteria = list(dict.fromkeys(plan.affected_criteria_ids + plan.regression_criteria_ids)) or _criterion_ids(spec)
        if set(criteria) - set(_criterion_ids(spec)):
            raise OrchestratorError("增量计划包含未在方案中登记的验收项")
        # Even a same-content iteration must collect new evidence for the requested regressions.
        for evidence in self.store.list_evidence(pid, only_fresh=True):
            if set(criteria).intersection(evidence.criteria_ids):
                evidence.stale = True
                self.store.save_evidence(evidence)
        self._create_orders(brief, spec, plan.affected_roles, feedback=f"{feedback}\n{plan.summary}", criteria=criteria)
        self._advance(brief, spec)
        return self.get_status(pid)


def create_orchestrator(workspace_dir: Path | str, *, llm: LLMClientProtocol | None = None,
                        extra_roles_dirs: list[Path] | None = None, env_file: Path | str | None = None,
                        db_path: Path | str | None = None,
                        release_executor: Callable[..., m.CommandExecutionRecord] | None = None) -> PMOrchestrator:
    from pm_orchestrator.agent_runner import AgentRunner
    from pm_orchestrator.llm import OpenAICompatibleClient, OpenAIConfig
    from pm_orchestrator.policy import PolicyEngine
    from pm_orchestrator.state import StateStore
    from pm_orchestrator.workspace import WorkspaceManager

    root = Path(workspace_dir).resolve()
    registry = RoleRegistry.load_default([root / ".pm-agent" / "roles", *(extra_roles_dirs or [])])
    if llm is None:
        llm = OpenAICompatibleClient(OpenAIConfig.from_env(env_file or root / ".env"))
    workspace, policy = WorkspaceManager(root), PolicyEngine()
    store = StateStore(db_path or root / ".pm-agent" / "state.db")
    runner = AgentRunner(llm, policy, workspace, release_executor=release_executor)
    return PMOrchestrator(registry, store, policy, workspace, runner)
