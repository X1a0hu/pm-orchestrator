"""Project coordination. The store is written here, never by a member agent."""

from __future__ import annotations

import re
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import ExitStack
from contextvars import copy_context
from inspect import signature
from pathlib import Path
from typing import Callable, Protocol, cast
from uuid import uuid4

from pm_orchestrator import models as m
from pm_orchestrator.cancellation import StagedExecutionStopped, Stopped, checkpoint
from pm_orchestrator.features import FeatureController, FeatureSettings
from pm_orchestrator.harness_rpc import HarnessInterrupted, HarnessTimeout, StagedRateLimit
from pm_orchestrator.interfaces import (
    AgentRunnerProtocol, ApprovalRequiredError, LLMClientProtocol, OrchestratorError,
    PolicyEngineProtocol, ProjectNotFoundError, StateStoreProtocol, WorkspaceChangedError, WorkspaceManagerProtocol,
)
from pm_orchestrator.registry import RoleRegistry
from pm_orchestrator.resolution import apply_resolution
from pm_orchestrator.spec_review import (
    ReviewRound, focused_reviews, participants, saved_disputes, signed_content,
)
from pm_orchestrator.review_evidence import ReviewEvidence, VerificationHandoff
from pm_orchestrator.rework import (
    READ_ONLY_TOOLS, ReworkPlan, independent_checks, plan_rework, restore_rechecked_order, rework_limit_reason,
    safe_dependencies,
)
from pm_orchestrator.workspace import normalize_relative


class _ApprovalPolicy(Protocol):
    """Decision validation extension implemented by the project policy."""
    def validate_approval(self, request: m.ApprovalRequest, decision: m.ApprovalDecision) -> bool: ...


def _id(prefix: str) -> str:
    return f"{prefix}-{uuid4().hex}"


def _is_verifier(role: m.RoleManifest) -> bool:
    return m.Phase.VERIFICATION in role.phases and m.Phase.EXECUTION not in role.phases


_TEST_DIRS = frozenset({"tests", "test", "__tests__", "e2e", "spec"})
_TEST_FILE = re.compile(r"^(?:test_.+|.+_test\.[^.]+|.+\.(?:test|spec)\.[^.]+)$", re.IGNORECASE)


def _is_test_only_scope(scopes: list[str]) -> bool:
    if not scopes:
        return False
    for scope in scopes:
        parts = [p for p in Path(normalize_relative(scope, pattern=True)).parts if p not in {"", "."}]
        if not parts:
            return False
        if any(part.casefold() in _TEST_DIRS for part in parts):
            continue
        if _TEST_FILE.match(parts[-1]):
            continue
        return False
    return True


def _reassessed_qa_batches(previous, report, evidence, order, prior_ids, before):
    """Retain the original findings, but resolve an inconclusive aggregate after a full reinspection."""
    if (not previous or previous.verdict != m.AuditVerdict.BLOCKED or len(previous.rework_instructions) != 1
            or report.verdict != m.AuditVerdict.ACCEPTED or report.blocking_reasons or report.rework_instructions
            or order.role_id != "qa" or order.write_scope or order.status != m.WorkOrderStatus.AWAITING_REVIEW
            or (previous.project_id, previous.spec_version, previous.snapshot_hash) !=
               (report.project_id, report.spec_version, report.snapshot_hash)):
        return set()
    instruction = previous.rework_instructions[0]
    if (instruction.order_id != order.order_id or instruction.instance_id != order.instance_id
            or set(instruction.evidence_ids) != prior_ids or not prior_ids <= before):
        return set()
    required = set(order.criteria_ids)
    if not required or not required <= {s.criterion_id for s in report.criteria_statuses if s.status == "verified"}:
        return set()
    checks = [e for e in evidence if not e.stale and e.check_kind == "static_inspection" and not e.commands
              and (e.project_id, e.spec_version, e.snapshot_hash, e.role_id, e.produced_by) ==
              (report.project_id, report.spec_version, report.snapshot_hash, "qa", order.instance_id)]
    fresh = [e for e in checks if e.evidence_id not in before and e.passed and required <= set(e.criteria_ids)]
    if len(fresh) != 1:
        return set()
    prior = {s.criterion_id: s for s in previous.criteria_statuses}
    return {e.evidence_id for e in checks if e.evidence_id in prior_ids and not e.passed
            and len(set(e.criteria_ids)) > 1 and set(e.criteria_ids) <= required
            and all(cid in prior and prior[cid].status == "unverified" and e.evidence_id in prior[cid].evidence_ids
                    and e.criterion_fingerprints.get(cid) and
                    e.criterion_fingerprints[cid] == fresh[0].criterion_fingerprints.get(cid)
                    for cid in e.criteria_ids)}


def _scope_roots(order: m.WorkOrder | m.RoleAssignment) -> list[tuple[str, ...]]:
    """Use the literal prefix of each glob; uncertain overlaps stay serial."""
    roots = []
    for scope in order.write_scope:
        parts = []
        for part in Path(normalize_relative(scope, pattern=True)).parts:
            if any(c in part for c in '*?['):
                break
            parts.append(part.casefold())
        roots.append(tuple(parts))
    return roots


def _overlaps(roots, occupied) -> bool:
    return any(a[:len(b)] == b or b[:len(a)] == a for a in roots for b in occupied)


def _criterion_ids(spec: m.UnifiedSpec | m.RequirementBrief) -> list[str]:
    return [item.id for item in spec.acceptance_criteria]


def _apply_delta(brief: m.RequirementBrief, plan: m.IncrementalPlan) -> set[str]:
    criteria = {c.id: c for c in brief.acceptance_criteria}
    removed = plan.deprecated_criteria_ids
    updated = [c.id for c in plan.updated_criteria]
    added = [c.id for c in plan.added_criteria]
    changed = removed + updated + added
    if len(set(changed)) != len(changed) or set(added).intersection(criteria):
        raise OrchestratorError("验收项 ID 重复或变更冲突")
    if set(removed + updated) - criteria.keys():
        raise OrchestratorError("无法更新或废弃未知验收项")
    for key in removed:
        del criteria[key]
    criteria.update((c.id, c) for c in plan.updated_criteria + plan.added_criteria)
    if not criteria:
        raise OrchestratorError("至少保留一个验收项")
    if changed:
        brief.acceptance_criteria = list(criteria.values())
        plan.needs_spec_revision = True
    return set(changed)


class PMOrchestrator:
    def __init__(self, registry: RoleRegistry, store: StateStoreProtocol, policy: PolicyEngineProtocol,
                 workspace: WorkspaceManagerProtocol, runner: AgentRunnerProtocol, *,
                 max_negotiation_rounds: int = 2, features: FeatureSettings | None = None):
        if max_negotiation_rounds < 1:
            raise ValueError("max_negotiation_rounds must be positive")
        self.registry, self.store, self.policy = registry, store, policy
        self.workspace, self.runner = workspace, runner
        self.max_negotiation_rounds = max_negotiation_rounds
        self.features = features if features is not None else FeatureSettings.full()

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
                      resume_created: bool = False, change_intent: m.ChangeIntent | None = None) -> m.ProjectSnapshotView:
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
            config = getattr(self.runner, "harness_config", None)
            self.store.create_project(pid, user_request, snapshot, **({"harness_config": config} if config else {}))
        elif existing.status == 'created' and existing.user_request == user_request:
            self.store.update_project_status(pid, current_snapshot=snapshot)
        else:
            raise OrchestratorError('项目已启动或需求与占位记录不一致')
        self._message(pid, 'request', user_request, role='user', actor='user')
        self._event(pid, "project.started", snapshot=snapshot, request=user_request,
                    base_files=self.workspace.capture_file_hashes())
        brief = self.runner.run_pm_intake(project_id=pid, user_request=user_request,
                                         available_roles=self.registry.list_roles(),
                                         workspace_files=self.workspace.list_files())
        if brief.project_id != pid:
            raise OrchestratorError("立项结果的项目编号不匹配")
        if change_intent is not None and change_intent != m.ChangeIntent.AUTO:
            brief.change_intent = m.ChangeIntent(change_intent)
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

    def _plan_and_execute(self, brief: m.RequirementBrief, *, prior: m.UnifiedSpec | None = None,
                          feedback: str = '', confirmed: bool = False,
                          direct_spec: m.UnifiedSpec | None = None,
                          resume_review: m.ProjectDetailResponse | None = None) -> None:
        if not self._check_members(brief, brief.selected_members):
            return
        if direct_spec is not None:
            spec = self._lock_spec(direct_spec, direct=True)
        else:
            spec = self._negotiate(brief, brief.selected_members, prior=prior, feedback=feedback, confirmed=confirmed,
                                   resume_review=resume_review)
        if spec.status != m.SpecStatus.LOCKED:
            return
        checkpoint()
        if getattr(self.workspace, "authorized_scope", None) is not None and (
                self.workspace.compute_snapshot() != self.get_status(brief.project_id).current_snapshot):
            raise WorkspaceChangedError("工作区已变更，请重新规划")
        if self._run_baseline(spec):
            if confirmed:
                self._expire_evidence(brief.project_id, set(_criterion_ids(spec)))
            self._create_orders(brief, spec, brief.selected_members)
            self._advance(brief, spec)

    def _lock_spec(self, spec: m.UnifiedSpec, *, direct: bool = False) -> m.UnifiedSpec:
        spec.status = m.SpecStatus.LOCKED
        self.store.save_spec(spec)
        if not direct:
            self._message(spec.project_id, 'spec_update', f'方案 v{spec.version} 已锁定：{spec.summary}',
                          version=spec.version)
        self._event(spec.project_id, "spec.locked", version=spec.version, direct=direct)
        return spec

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
                   prior: m.UnifiedSpec | None = None, feedback: str = "", confirmed: bool = False,
                   resume_review: m.ProjectDetailResponse | None = None) -> m.UnifiedSpec:
        pid = brief.project_id
        self.store.update_project_status(pid, status="planning")
        self._event(pid, 'project.planning')
        proposals = resume_review.proposals if resume_review else []
        plans = [e.payload["plan"] for e in self.store.list_events(pid) if e.event_type == "iteration.planned"]
        iteration = 1 + len(plans)
        sync_criteria = plans and any(plans[-1].get(key) for key in (
            "added_criteria", "updated_criteria", "deprecated_criteria_ids"))
        # The confirmed draft already contains the design. Only request the PM's
        # work breakdown and the signatures required by the resulting contracts.
        for member in ([] if confirmed else members):
            self._event(pid, "proposal.requested", member.instance_id, iteration=iteration, round=1)
            proposal = self.runner.run_member_proposal(brief=brief, assignment=member,
                role=self.registry.get(member.role_id), round_number=1,
                prior_notes=[feedback] if feedback else None)
            if (proposal.instance_id, proposal.role_id) != (member.instance_id, member.role_id):
                raise OrchestratorError("方案草案署名与工单成员不匹配")
            proposal.iteration = iteration
            self.store.save_proposal(pid, proposal)
            self._event(pid, "proposal.submitted", member.instance_id, iteration=iteration,
                        round=proposal.round_number)
            proposals.append(proposal)
        previous_reviews: list[m.SpecReview] = []
        outstanding: dict[str, set[str]] = {}
        baseline = prior
        previous_signatures = {r.reviewer_instance_id: r for r in self.store.list_spec_reviews(pid, prior.version)} if prior else {}
        affected = {member.instance_id for member in members}
        repair = set()
        repairs = turn = 0
        if resume_review and resume_review.specs[-1].status == m.SpecStatus.BLOCKED:
            prior = resume_review.specs[-1]
            previous_reviews = resume_review.spec_reviews[str(prior.version)]
            blocked = next((e for e in reversed(resume_review.events) if e.event_type == "spec.blocked"), None)
            repair = saved_disputes(resume_review, blocked) if blocked else set()
            if not repair:
                raise OrchestratorError("未找到可定向复审的技术异议")
            turn = max(r.round_number for r in previous_reviews)
        while turn < self.max_negotiation_rounds or repair:
            checkpoint()
            turn += 1
            version = prior.version + 1 if prior else 1
            # Rebuild the exact outstanding clauses with the normal review logic.
            # Never re-run or re-save the interrupted revision's signed feedback.
            replay = resume_review is not None and turn == 1
            carry = {}
            if replay:
                spec = resume_review.specs[-1].model_copy(deep=True)
            elif repair:
                repairs += 1
                self._event(pid, "spec.resolving", version=prior.version, clauses=sorted(repair))
                self._message(pid, "status", f"规格 v{prior.version} 的 {len(repair)} 条技术异议待协调。"
                              f"正在核对 {', '.join(sorted(repair))} 的复审要求。")
                decision = self.runner.run_pm_resolve_review(brief=brief, spec=prior, reviews=previous_reviews)
                if decision.user_decisions_needed:
                    spec = prior.model_copy(deep=True)
                    spec.user_decisions_needed = decision.user_decisions_needed
                    issues = decision.user_decisions_needed
                    disputed = set()
                    break
                spec = apply_resolution(prior, decision, repair)
                carry, focused = focused_reviews(spec, brief.selected_members, previous_reviews, repair, prior)
                if not focused:
                    raise OrchestratorError("定向修订缺少复审者")
                self._event(pid, "spec.resolved", version=version, clauses=sorted(repair),
                            reviewers=[a.instance_id for a, _, _ in focused])
                self._message(pid, "spec_update", f"规格 v{version} 定向修订：{decision.summary}\n\n"
                              f"已提交 {len(focused)} 名相关成员复审。", version=version)
            else:
                self._event(pid, "spec.synthesizing", version=version, round=turn)
                spec = self.runner.run_pm_synthesize_spec(brief=brief, proposals=proposals,
                    prior_spec=prior, prior_reviews=previous_reviews, version=version)
            if spec.project_id != pid or spec.version != version:
                raise OrchestratorError("方案的项目或版本不匹配")
            if sync_criteria:
                spec.acceptance_criteria = [c.model_copy() for c in brief.acceptance_criteria]
            current = ReviewRound.prepare(brief, spec, turn)
            spec.status = m.SpecStatus.REVIEWING
            if not replay:
                self.store.save_spec(spec)
                self._event(pid, "spec.reviewing", version=version, round=turn)
            if repair:
                reviewers = focused
                self._retain_signatures(current, brief.selected_members, prior.version, carry, reviewers, outstanding)
            else:
                reviewers = self._select_reviewers(current, brief.selected_members, previous_signatures,
                                                   baseline, affected, outstanding)
            self._record_reviews(current, reviewers, outstanding, carry, resume_review if replay else None)
            previous_reviews = current.signatures
            disputed = current.disputes(brief)
            issues = current.issues + current.dissent
            if replay and not issues:
                raise OrchestratorError("无法确认上轮评审的未签核事项，已暂停恢复")
            if not issues:
                return self._lock_spec(spec)
            spec.blocked_reason = "\n".join(issues)
            prior = spec
            if spec.user_decisions_needed and confirmed:
                break
            if disputed and confirmed and hasattr(self.runner, "run_pm_resolve_review") and repairs < 2:
                repair = disputed
                continue
            if repair:
                break
        spec.status = m.SpecStatus.BLOCKED
        spec.blocked_reason = "\n".join(issues)
        self.store.save_spec(spec)
        internal = getattr(self.workspace, "authorized_scope", None) is not None and not spec.user_decisions_needed
        self.store.update_project_status(pid, status="blocked" if internal else "waiting_user", code_accepted=False)
        notice = "\n".join(spec.user_decisions_needed) or spec.blocked_reason
        if internal:
            objections = {}
            for review in previous_reviews:
                for item in review.clause_feedbacks:
                    if item.decision == m.ReviewDecision.OBJECT:
                        objections.setdefault(item.clause_id, item.basis_or_conflict)
            reasons = [f"{key}：{reason}" for key, reason in objections.items()] or issues
            notice = f"规格 v{spec.version} 评审暂停，尚未派工。\n\n" + "\n\n".join(reasons[:3])
        self._message(pid, 'decision_needed', notice, questions=spec.user_decisions_needed,
                      blocked_reason=spec.blocked_reason)
        self._event(pid, "spec.blocked", version=spec.version, reasons=issues, disputed_clauses=sorted(disputed))
        return spec

    def _retain_signatures(self, current: ReviewRound, members, prior_version, carry, reviewers, outstanding):
        pid, version, turn = current.spec.project_id, current.spec.version, current.number
        assigned = {member.instance_id for member, _, _ in reviewers}
        for member in members:
            needed = current.targets.get(member.instance_id, set()) | outstanding.get(member.instance_id, set())
            retained = carry[member.instance_id]
            retained_ids = {f.clause_id for f in retained}
            if retained_ids:
                self._event(pid, "spec.signature_reused", member.instance_id, from_version=prior_version,
                            version=version, clauses=sorted(retained_ids))
            if member.instance_id not in assigned:
                if not needed <= retained_ids:
                    current.issues.append(f"{member.instance_id} 缺少未变更条款签核")
                elif retained:
                    reused = m.SpecReview(reviewer_instance_id=member.instance_id, role_id=member.role_id,
                        spec_version=version, round_number=turn, clause_feedbacks=retained)
                    self.store.save_spec_review(pid, reused)
                    current.signatures.append(reused)

    def _select_reviewers(self, current: ReviewRound, members, previous_signatures, baseline, affected, outstanding):
        spec, turn = current.spec, current.number
        pid, version = spec.project_id, spec.version
        reviewers = []
        for member in members:
            needed = current.targets.get(member.instance_id, set()) | outstanding.get(member.instance_id, set())
            if not needed:
                continue
            signature = previous_signatures.get(member.instance_id)
            if (baseline and signature and signature.role_id == member.role_id and member.instance_id not in affected
                    and not outstanding.get(member.instance_id)
                    and {f.clause_id for f in signature.clause_feedbacks if f.decision == m.ReviewDecision.APPROVE} == needed
                    and signed_content(baseline, member.instance_id, needed) == signed_content(spec, member.instance_id, needed)):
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
            reviewers.append((member, needed, projection))
        return reviewers

    def _record_reviews(self, current: ReviewRound, reviewers, outstanding, carry, resume_review):
        """Check fresh and replayed signatures alike. Only persist new feedback."""
        pid, version, turn = current.spec.project_id, current.spec.version, current.number
        replay = resume_review is not None
        if replay:
            saved = {r.reviewer_instance_id: r for r in resume_review.spec_reviews[str(version)]}
            results = ((member, needed, saved[member.instance_id]) for member, needed, _ in reviewers)
        else:
            results = self._reviews(reviewers, turn)
        for member, needed, review in results:
            error = None
            if isinstance(review, OrchestratorError):
                error = f"{member.instance_id} 无有效签核：{review}"
            elif (review.spec_version, review.round_number, review.reviewer_instance_id, review.role_id) != (
                    version, turn, member.instance_id, member.role_id):
                error = f"{member.instance_id} 签核署名或版本不匹配"
            elif carry and ({f.clause_id for f in review.clause_feedbacks} != needed
                            or len(review.clause_feedbacks) != len(needed)):
                error = f"{member.instance_id} 复审未覆盖指定条款 {sorted(needed)}"
            if error:
                current.issues.append(error)
                self._event(pid, "spec.review_failed", member.instance_id, version=version)
                outstanding[member.instance_id] = needed
                continue
            if carry:
                review = review.model_copy(update={
                    "clause_feedbacks": carry[member.instance_id] + review.clause_feedbacks})
                needed = needed | current.targets.get(member.instance_id, set())
            outstanding[member.instance_id] = current.record(review, needed)
            if not replay:
                self.store.save_spec_review(pid, review)
                self._event(pid, "spec.feedback", member.instance_id, version=version,
                            objections=[f.model_dump(mode="json") for f in review.clause_feedbacks
                                        if f.decision == m.ReviewDecision.OBJECT])

    def _reviews(self, reviewers, turn):
        prepare = getattr(self.runner, "prepare_reviewer", None)

        def review(run, member, projection):
            try:
                return run(spec=projection, assignment=member, role=self.registry.get(member.role_id),
                           round_number=turn)
            except OrchestratorError as exc:
                return exc

        queue = list(reviewers)
        pending = {}
        with ExitStack() as stack, ThreadPoolExecutor(max_workers=32) as pool:
            while queue or pending:
                checkpoint()
                for item in queue.copy():
                    member, needed, projection = item
                    if pending and not self.runner.can_schedule(member, [p[0] for p in pending.values()]):
                        continue
                    queue.remove(item)
                    checkpoint()
                    self._event(projection.project_id, "spec.review_started", member.instance_id,
                                version=projection.version, round=turn, clauses=sorted(needed))
                    if not prepare or len(reviewers) == 1:
                        yield member, needed, review(self.runner.run_member_spec_review, member, projection)
                        continue
                    stage = stack.enter_context(ExitStack())
                    run = prepare(stage, projection, member)
                    future = pool.submit(copy_context().run, review, run, member, projection)
                    pending[future] = (member, needed, stage)
                for future in wait(pending, timeout=1, return_when=FIRST_COMPLETED).done:
                    member, needed, stage = pending.pop(future)
                    stage.close()
                    yield member, needed, future.result()

    def _run_baseline(self, spec: m.UnifiedSpec) -> bool:
        """A failed test is a comparison point; mutation invalidates the pre-edit snapshot."""
        contract = spec.preservation_contract
        if (not contract or not contract.baseline_checks or not self.features.qa_enabled
                or self.features.lightweight_execution or not self.registry.has("qa")):
            return True
        pid = spec.project_id
        snapshot = self.workspace.compute_snapshot()
        run = m.BaselineRun(run_id=_id("baseline"), project_id=pid, spec_version=spec.version,
                            snapshot_hash=snapshot, passed=False)
        order = m.WorkOrder(order_id=run.run_id, project_id=pid, role_id="qa", instance_id="qa@baseline",
                            phase=m.Phase.VERIFICATION, title="Baseline", goal="Pre-edit regression checks",
                            base_snapshot=snapshot, spec_version=spec.version, allowed_tools=["run_command"])
        issues = []
        actual = snapshot
        for index, command in enumerate(contract.baseline_checks, start=1):
            try:
                record = self.workspace.run_command(command, project_id=pid, work_order=order,
                    role=self.registry.get("qa"), policy=self.policy, artifact_version=snapshot)
                run.commands.append(record)
                if record.exit_code:
                    issues.append(f"{command}: exit {record.exit_code}")
            except OrchestratorError as exc:
                issues.append(f"基线检查 #{index}：{type(exc).__name__}: {exc}")
            actual = self.workspace.compute_snapshot()
            if actual != snapshot:
                issues.append(f"Baseline mutated workspace snapshot: {actual}")
                self._snapshot(pid, actual)
                self.store.update_project_status(pid, status="blocked")
                break
        run.passed = not issues
        run.summary = "; ".join(issues) or "Baseline passed"
        if hasattr(self.store, "save_baseline_run"):
            self.store.save_baseline_run(run)
        self._event(pid, "baseline.completed", run_id=run.run_id, snapshot_hash=snapshot,
                    spec_version=spec.version, passed=run.passed, summary=run.summary)
        return actual == snapshot

    def _baseline_context(self, spec: m.UnifiedSpec, method: Callable) -> dict[str, m.BaselineRun]:
        if not spec.preservation_contract or not spec.preservation_contract.baseline_checks:
            return {}
        parameters = signature(method).parameters
        if "latest_baseline" not in parameters and not any(p.kind == p.VAR_KEYWORD for p in parameters.values()):
            return {}
        if hasattr(self.store, "list_baseline_runs"):
            runs = self.store.list_baseline_runs(spec.project_id)
            if runs and runs[-1].spec_version == spec.version:
                return {"latest_baseline": runs[-1]}
        return {}

    def _order(self, spec: m.UnifiedSpec, member: m.RoleAssignment, goal: str, criteria: list[str],
               phase: m.Phase, dependencies: list[str], *, read_only: bool = False) -> m.WorkOrder:
        role = self.registry.get(member.role_id)
        read_only = read_only or member.read_only
        order = m.WorkOrder(order_id=_id("work"), project_id=spec.project_id, instance_id=member.instance_id,
            max_reworks=0 if self.features.lightweight_execution else self.store.workflow(spec.project_id).rework_limit,
            phase=phase,
            role_id=role.id, title=f"{member.instance_id} · {phase.value}", goal=goal, spec_version=spec.version,
            base_snapshot=self.get_status(spec.project_id).current_snapshot,
            write_scope=[] if read_only else list(member.write_scope or role.default_write_scope),
            criteria_ids=criteria, dependencies=dependencies,
            contract_ids=[c.contract_id for c in spec.contracts if member.instance_id in participants(c)])
        order.allowed_tools = self.policy.resolve_effective_tools(role, phase, work_order=order)
        if read_only:
            order.allowed_tools = [tool for tool in order.allowed_tools if tool in READ_ONLY_TOOLS]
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
        self._event(pid, "batch.started", previous_orders=[o.order_id for o in self.store.list_work_orders(pid)],
                    batch_base_files=self.workspace.capture_file_hashes(),
                    batch_base_snapshot=self.workspace.compute_snapshot())
        implemented = []
        source_orders = []
        active_members = [
            member for member in members
            if member.role_id not in self.features.disabled_roles and self.registry.has(member.role_id)
        ]

        def _order_priority(member: m.RoleAssignment) -> tuple[int, int]:
            role = self.registry.get(member.role_id)
            verifier = _is_verifier(role)
            if verifier:
                return (2, 0)
            return (1 if _is_test_only_scope(member.write_scope) else 0, 0)

        for member in sorted(active_members, key=_order_priority):
            role = self.registry.get(member.role_id)
            verifier = _is_verifier(role)
            if self.features.lightweight_execution and verifier:
                continue
            clauses = [c for c in spec.clauses if c.owner_instance_id == member.instance_id]
            if not (verifier or member.deliverable_owner_for or clauses or feedback):
                continue
            assigned = set(member.deliverable_owner_for) | {i for c in clauses for i in c.related_criteria_ids}
            ids = [i for i in _criterion_ids(spec) if i in assigned]
            ids = criteria if criteria is not None else (_criterion_ids(spec) if verifier or not ids else ids)
            if verifier and criteria is not None:
                ids = [*criteria, *(c.id for c in spec.acceptance_criteria if c.mandatory and c.id not in criteria)]
            goal = "\n".join(filter(None, [feedback, member.rationale, *member.deliverable_owner_for,
                                          *(c.details for c in clauses)]))
            phase = m.Phase.VERIFICATION if verifier else m.Phase.EXECUTION
            if (self.features.devops_enabled and member.role_id == "devops" and m.Phase.RELEASE in role.phases
                    and (m.RiskCategory.PRODUCTION_RELEASE in brief.risk_signals
                         or any(w in goal.lower() for w in ("deploy", "release", "部署", "发布", "上线")))):
                phase, goal = m.Phase.RELEASE, f"受控 release：{goal}"
            test_only = not verifier and phase == m.Phase.EXECUTION and _is_test_only_scope(member.write_scope)
            deps = implemented.copy() if verifier else (source_orders.copy() if test_only else [])
            order = self._order(spec, member, goal, ids, phase, deps,
                                read_only=verifier and not role.default_write_scope)
            if not verifier and phase != m.Phase.RELEASE:
                implemented.append(order.order_id)
                if not test_only:
                    source_orders.append(order.order_id)

    def _active_orders(self, pid: str) -> list[m.WorkOrder]:
        _, orders = self.get_status(pid).current_batch(self.store.list_events(pid))
        return orders

    def _block(self, order: m.WorkOrder, reason: str, *, transient=False) -> None:
        order.status, order.blocked_reason = m.WorkOrderStatus.BLOCKED, reason
        self.store.save_work_order(order)
        self._event(order.project_id, "work.blocked", order.instance_id, order_id=order.order_id,
                    reason=reason, criteria_ids=order.criteria_ids, transient=transient)

    def _support(self, spec: m.UnifiedSpec, source: m.WorkOrder, role_id: str, goal: str, *,
                 review: bool, blocking: bool, request: m.HelpRequest | None = None) -> None:
        existing = self._active_orders(spec.project_id)
        by_id = {o.order_id: o for o in existing}
        by_name = {o.instance_id: o for o in existing}
        target = None if review else by_name.get(role_id)
        if request:
            capability = request.needed_capability.strip()
            if capability == "independent_verification":
                role_id = "qa"
                if target and target.role_id != role_id:
                    target = None
            elif not target and not self.registry.has(role_id):
                target = by_name.get(capability)
                role_id = next((r.id for r in self.registry.list_roles(False)
                                if capability in r.capabilities or capability == r.id), "")
                if not target and not role_id:
                    # Members sometimes name the verifier inside a description of the test environment.
                    matches = [o for o in existing if o.role_id == "qa" and
                               re.search(rf"(?<![\w-]){re.escape(o.instance_id)}(?![\w-])", capability, re.ASCII)]
                    if len(matches) == 1:
                        target = matches[0]
                    elif re.search(
                            r"独立(?:复测|验证|验收)|集成测试|回归测试|隔离测试|\bqa\b", capability, re.I | re.ASCII):
                        role_id = "qa"
            if target:
                role_id = target.role_id
            self._event(spec.project_id, "help.requested", source.instance_id, role=role_id or None,
                        order_id=source.order_id, request_id=request.request_id, blocking=blocking, dependency=goal)
        elif target:
            role_id = target.role_id

        def unresolved(reason):
            self._event(spec.project_id, "help.unresolved", source.instance_id, order_id=source.order_id,
                        reason=reason, blocking=blocking or review)
            if blocking or review:
                if source.status == m.WorkOrderStatus.BLOCKED:
                    reason = f"{source.blocked_reason}\n{reason}"
                self._block(source, reason)

        if role_id in self.features.disabled_roles and not blocking and not review:
            self._event(spec.project_id, "help.skipped", source.instance_id, order_id=source.order_id,
                        role=role_id, reason="角色已停用")
            return
        if role_id == "pm" or not self.registry.has(role_id):
            missing = f"缺少角色 {role_id}" if review else "没有可处理该依赖的角色"
            unresolved(f"{missing}，受阻验收项 {source.criteria_ids}：{goal}")
            return
        role = self.registry.get(role_id)
        instance = f"{role_id}@{source.order_id}"
        phase = m.Phase.VERIFICATION if m.Phase.VERIFICATION in role.phases else m.Phase.EXECUTION
        if not review and role_id == "devops" and any(w in goal.lower() for w in ("release", "deploy", "生产", "发布", "部署", "上线")):
            phase, goal = m.Phase.RELEASE, f"受控 release：{goal}"
        support = target or by_name.get(instance)
        if not support:
            peers = [o for o in existing if o.role_id == role_id and o.order_id != source.order_id
                     and o.phase == phase]
            if len(peers) > 1:
                unresolved(f"多个成员可处理 {role_id}，需要指定成员实例：{goal}")
                return
            support = next(iter(peers), None)
        if support and (support.order_id == source.order_id or support.phase != phase):
            unresolved(f"支援工单与当前工单相同或阶段不匹配：{goal}")
            return
        if not support:
            # Cyclic help chains cannot create ever more instances of the same capability.
            ancestor = source
            while True:
                if ancestor.role_id == role_id:
                    unresolved(f"循环支援请求：{role_id}，{goal}")
                    return
                parent_id = ancestor.instance_id.rpartition("@")[2]
                if parent_id not in by_id:
                    break
                ancestor = by_id[parent_id]
            member = m.RoleAssignment(instance_id=instance, role_id=role_id, rationale=goal)
            support = self._order(spec, member, goal, source.criteria_ids, phase, [],
                                  read_only=review and role_id != "qa")
        if support.status == m.WorkOrderStatus.BLOCKED:
            unresolved(f"支援工单 {support.instance_id} 已受阻：{goal}")
            return

        # Verification runs on the final candidate. A reverse dependency would
        # make QA wait for the implementation while the implementation waits for QA.
        downstream = _is_verifier(role) and source.phase == m.Phase.EXECUTION
        if blocking and not downstream:
            queue, seen = [support.order_id], set()
            while queue:
                oid = queue.pop()
                if oid == source.order_id:
                    unresolved(f"循环支援请求：{support.instance_id}，{goal}")
                    return
                if oid not in seen and oid in by_id:
                    queue.extend(by_id[oid].dependencies)
                    seen.add(oid)
        self._event(spec.project_id, "help.routed", source.instance_id, order_id=source.order_id,
                    target_instance_id=support.instance_id, target_order_id=support.order_id,
                    blocking=blocking, verification=downstream, review=review,
                    request_id=request.request_id if request else None)
        if request and support.status != m.WorkOrderStatus.IN_PROGRESS:
            note = f"来自 {source.instance_id}（{source.order_id}），验收项 {', '.join(source.criteria_ids)}：{goal}"
            if note not in support.rework_feedback:
                support.rework_feedback.append(note)
                if downstream:
                    if source.order_id not in support.dependencies:
                        support.dependencies.append(source.order_id)
                    if support.status == m.WorkOrderStatus.AWAITING_REVIEW:
                        support.status = m.WorkOrderStatus.PENDING
                self.store.save_work_order(support)
        if downstream:
            return
        if blocking and source.status != m.WorkOrderStatus.BLOCKED:
            if support.order_id in source.dependencies:
                if source.status != m.WorkOrderStatus.PENDING:
                    unresolved(f"支援完成后依赖仍未解决：{goal}")
            else:
                source.dependencies.append(support.order_id)
                source.status = m.WorkOrderStatus.PENDING
                source.rework_feedback.append(f"等待 {support.instance_id} 支援后继续：{goal}")
                self.store.save_work_order(source)

    def _audit(self, spec: m.UnifiedSpec, order: m.WorkOrder, paths: list[str]) -> tuple[list[str], str]:
        events = self.store.list_events(spec.project_id)
        audit = next((e for e in reversed(events) if e.event_type == "diff.audited"
                      and e.payload["order_id"] == order.order_id), None)
        previous = audit.payload if audit else {}
        # A recheck loses write access. Its earlier edits were audited under
        # the original scope and must not be counted as new writes.
        unchanged_recheck = (
            not paths and not order.write_scope and order.phase == m.Phase.EXECUTION
            and READ_ONLY_TOOLS.issuperset(order.allowed_tools)
            and audit is not None and audit.actor == order.instance_id
            and any(e.seq > audit.seq and e.event_type == "work.recheck" and e.actor == order.instance_id
                    and e.payload.get("order_id") == order.order_id for e in reversed(events))
        )
        paths = sorted(set(paths).union(previous.get("changed_files", [])))
        if unchanged_recheck:
            finding = m.DiffRoutingFinding.model_validate(previous["finding"])
        else:
            finding = self.policy.audit_diff_for_routing(changed_files=paths, write_scope=order.write_scope,
                shared_file_owners=spec.shared_file_owners, instance_id=order.instance_id, contract_paths=spec.contract_paths)
        unauthorized = [p for p in finding.touched_shared_files if spec.shared_file_owners.get(p) != order.instance_id]
        if finding.out_of_scope_files or unauthorized:
            self._block(order, f"越权文件 {sorted(set(finding.out_of_scope_files + unauthorized))}")
        first_base = previous.get("first_base_snapshot", order.base_snapshot)
        self._event(spec.project_id, "diff.audited", order.instance_id, order_id=order.order_id,
                    changed_files=paths, first_base_snapshot=first_base,
                    finding=finding.model_dump(mode="json"))
        present = {o.role_id for o in self._active_orders(spec.project_id)}
        if not self.features.lightweight_execution:
            for role_id in set(finding.triggered_roles) - present - self.features.disabled_roles:
                self._support(spec, order, role_id, f"复核实际变更 {', '.join(paths)}", review=True, blocking=False)
        return paths, first_base

    def _expire_evidence(self, pid: str, criteria: set[str]) -> None:
        """A new batch must verify its own criteria even if the files are unchanged."""
        for evidence in self.store.list_evidence(pid, only_fresh=True):
            if criteria.intersection(evidence.criteria_ids):
                evidence.stale = True
                self.store.save_evidence(evidence)

    def _snapshot(self, pid: str, snapshot: str) -> None:
        self.store.invalidate_evidence_for_snapshot(pid, snapshot)
        self.store.update_project_status(pid, current_snapshot=snapshot, code_accepted=False,
                                         deployed_to_production=False)

    def _start_order(self, spec, order, snapshot):
        order.base_snapshot = snapshot
        order.status, order.blocked_reason = m.WorkOrderStatus.IN_PROGRESS, ""
        self.store.save_work_order(order)
        self._event(spec.project_id, "work.started", order.instance_id, order_id=order.order_id,
                    version=spec.version, snapshot=snapshot)

    def _defer_order(self, order: m.WorkOrder, *, discarded: bool) -> None:
        order.status = m.WorkOrderStatus.PENDING
        self.store.save_work_order(order)
        self._event(order.project_id, "work.deferred", order.instance_id, order_id=order.order_id,
                    version=order.spec_version, discarded=discarded)

    def _execute(self, spec: m.UnifiedSpec, order: m.WorkOrder, *, approval: m.ApprovalDecision | None = None,
                 request: m.ApprovalRequest | None = None, staged=None, recheck_only=False) -> m.Deliverable | None:
        checkpoint()
        pid = spec.project_id
        order.base_snapshot = self.workspace.compute_snapshot()
        if self.get_status(pid).current_snapshot != order.base_snapshot:
            if staged or getattr(self.workspace, "authorized_scope", None) is not None:
                raise WorkspaceChangedError("工单开始前工作区已变更，请重新规划")
            self._snapshot(pid, order.base_snapshot)
        base_files = self.workspace.capture_file_hashes()
        if not staged:
            self._start_order(spec, order, order.base_snapshot)
        try:
            context = self._baseline_context(spec, self.runner.run_member_execution) if order.phase == m.Phase.VERIFICATION else {}
            execute = staged or self.runner.run_member_execution
            deliverable, evidence = execute(spec=spec, work_order=order,
                role=self.registry.get(order.role_id), approvals=[approval] if approval else [],
                approval_requests=[request] if request else [], **context)
        except StagedExecutionStopped:
            self._defer_order(order, discarded=True)
            raise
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
            transient = isinstance(exc, (HarnessInterrupted, HarnessTimeout, StagedRateLimit))
            reason = "已停止，无法确认本次操作是否完成，请核对改动后重新规划" if isinstance(exc, Stopped) else str(exc)
            self._block(order, reason, transient=transient)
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
        order.status = m.WorkOrderStatus.AWAITING_REVIEW
        self.store.save_work_order(order)
        paths = sorted(set(deliverable.changed_files) | set(self.workspace.diff_since_snapshot(base_files)))
        deliverable.changed_files, deliverable.base_snapshot = self._audit(spec, order, paths)
        if order.role_id == "docs" and order.rework_count:
            # Editing a guide cannot itself resolve a missing provider attestation.
            last = next((e for e in reversed(self.store.list_events(pid)) if e.event_type == "work.rework"
                         and e.payload.get("order_id") == order.order_id), None)
            if last and last.payload.get("held_dependency"):
                held = m.HelpRequest.model_validate(last.payload["held_dependency"])
                if not any(h.blocks_current_order for h in deliverable.help_requests):
                    deliverable.help_requests.append(held)
                if held.discovered_dependency not in deliverable.unresolved_issues:
                    deliverable.unresolved_issues.append(held.discovered_dependency)
        self.store.save_deliverable(pid, deliverable)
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
            if recheck_only:
                # Preserve the finding without creating, reopening or dispatching a support order.
                if help_request.blocks_current_order:
                    self._block(order, "只读补验仍有阻塞：" + help_request.discovered_dependency)
                    break
                continue
            if self.features.lightweight_execution:
                if help_request.blocks_current_order:
                    self._event(pid, "help.unresolved", order.instance_id, order_id=order.order_id,
                                reason=help_request.discovered_dependency, blocking=True)
                    self._block(order, f"执行受阻：{help_request.discovered_dependency}")
                    break
                self._event(pid, "help.skipped", order.instance_id, order_id=order.order_id,
                            role=help_request.suggested_role_id, reason="工单系统已停用")
                continue
            self._support(spec, order, (help_request.suggested_role_id or "").strip(),
                          help_request.discovered_dependency, review=False,
                          blocking=help_request.blocks_current_order, request=help_request)
        self._event(pid, "work.finished", order.instance_id, order_id=order.order_id,
                    status=order.status.value, snapshot=snapshot)
        return deliverable

    def _parallel_batch(self, ready: list[m.WorkOrder], active=()) -> list[m.WorkOrder]:
        can_stage = getattr(self.runner, "can_stage", None)
        if not can_stage:
            return []
        batch = []
        occupied = [root for order in active for root in _scope_roots(order)]
        for order in ready:
            if (order.phase != m.Phase.EXECUTION or not order.write_scope
                    or _is_verifier(self.registry.get(order.role_id)) or not can_stage(order)):
                break
            roots = _scope_roots(order)
            conflict = _overlaps(roots, occupied)
            # Reserve earlier queued paths, but keep looking for unrelated work.
            occupied.extend(roots)
            if not conflict and self.runner.can_schedule(order, [*active, *batch]):
                batch.append(order)
        return batch

    def _execute_batch(self, spec: m.UnifiedSpec, batch: list[m.WorkOrder]) -> None:
        pid = spec.project_id
        # Only the coordinator snapshots and promotes edits. New workers see
        # all deliveries committed before their own start.
        with ExitStack() as stack, ThreadPoolExecutor(max_workers=32) as pool:
            def submit(fn, *args):
                return pool.submit(copy_context().run, fn, *args)

            pending = {}
            queue = list(batch)
            try:
                while queue or pending:
                    checkpoint()
                    for order in self._parallel_batch(queue, [p[0] for p in pending.values()]):
                        checkpoint()
                        snapshot = self.workspace.compute_snapshot()
                        if snapshot != self.get_status(pid).current_snapshot:
                            raise WorkspaceChangedError("并行工单开始前工作区已变更，请重新规划")
                        queue.remove(order)
                        self._start_order(spec, order, snapshot)
                        stage = stack.enter_context(ExitStack())
                        future, finish = self.runner.stage_execution(
                            stage, submit, spec, order, self.registry.get(order.role_id))
                        pending[future] = (order, finish, stage)
                    if not pending:
                        return
                    for future in wait(pending, timeout=1, return_when=FIRST_COMPLETED).done:
                        checkpoint()
                        order, finish, stage = pending[future]
                        self._execute(spec, order, staged=finish)
                        del pending[future]
                        stage.close()
            finally:
                # Unpromoted stages are discarded on cancellation. Never leave
                # siblings marked as running after the coordinator has exited.
                unpromoted = {order.order_id for order, _, _ in pending.values()}
                for order in batch:
                    if order.status == m.WorkOrderStatus.IN_PROGRESS:
                        self._defer_order(order, discarded=order.order_id in unpromoted)

    def _dispatch_ready(self, spec: m.UnifiedSpec) -> list[m.WorkOrder]:
        while True:
            orders = self._active_orders(spec.project_id)
            done = {o.order_id for o in orders if o.status in (
                m.WorkOrderStatus.ACCEPTED, m.WorkOrderStatus.AWAITING_REVIEW)}
            ready = [o for o in orders if o.status in (m.WorkOrderStatus.PENDING, m.WorkOrderStatus.REWORK)
                     and done.issuperset(o.dependencies)]
            if not ready and any(o.role_id == "docs" and o.status == m.WorkOrderStatus.BLOCKED for o in orders):
                ready = independent_checks(orders, done, self.store.list_events(spec.project_id),
                                           self.store.list_deliverables(spec.project_id))
                if ready:
                    # Keep the actual dependencies intact for acceptance and later revisions.
                    for order in ready:
                        missing = sorted(set(order.dependencies) - done)
                        note = f"文档依赖 {missing} 仍未解决。只核验当前候选可独立验证的部分，不得将缺失的记录视为已通过。"
                        if note not in order.rework_feedback:
                            order.rework_feedback.append(note)
            if not ready:
                return orders
            # Run verifiers after every currently schedulable implementation.
            ready.sort(key=lambda o: _is_verifier(self.registry.get(o.role_id)))
            if len(ready) > 1 and self._parallel_batch(ready):
                self._execute_batch(spec, ready)
            else:
                self._execute(spec, ready[0])

    def _review(self, brief: m.RequirementBrief, spec: m.UnifiedSpec, orders: list[m.WorkOrder], *,
                reinspection=None, handoff=None) -> m.ReviewReport | None:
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
        events = self.store.list_events(pid)
        findings = {e.payload['order_id']: m.DiffRoutingFinding.model_validate(e.payload['finding'])
                    for e in events if e.event_type == 'diff.audited' and e.payload['order_id'] in order_ids}
        marker = view.batch_boundary(events)
        batch = marker.payload if marker and marker.event_type == "batch.started" else {}
        extras: dict[str, object] = {**self._baseline_context(spec, self.runner.run_pm_review)}
        changeset = None
        build = getattr(self.workspace, "build_changeset", None)
        if build and "batch_base_files" in batch:
            base = batch["batch_base_files"]
            changeset = build(base)
            parameters = signature(self.runner.run_pm_review).parameters
            for key, value in (("changeset", changeset), ("base_files", base)):
                if key in parameters:
                    extras[key] = value
        report = self.runner.run_pm_review(brief=brief, spec=spec, work_orders=orders,
            deliverables=deliverables, evidence=evidence, diff_findings=findings, current_snapshot=snapshot, **extras)
        actual = self.workspace.compute_snapshot()
        if actual != snapshot or (changeset and changeset.result_snapshot != snapshot):
            self._snapshot(pid, actual)
            self._event(pid, "review.invalidated", expected=snapshot, actual=actual)
            self.store.update_project_status(pid, status="blocked", code_accepted=False)
            return None
        if (report.project_id, report.spec_version, report.snapshot_hash) != (pid, spec.version, snapshot):
            raise OrchestratorError("终审报告的项目、方案版本或候选快照不匹配")
        statuses = {s.criterion_id: s for s in report.criteria_statuses}
        reassessed = set()
        if reinspection:
            reassessed = _reassessed_qa_batches(view.latest_review, report, evidence, *reinspection)
        simple_copy = (len(brief.selected_members) == 1 and len(orders) == 1 and not spec.contracts
                       and orders[0].role_id == "implementer"
                       and set(brief.risk_signals) <= {m.RiskCategory.UI_CHANGE}
                       and any(word in brief.user_request.lower() for word in ("文案", "按钮文字", "button text", "button label", "copy change")))
        for criterion in spec.acceptance_criteria:
            status = statuses.get(criterion.id, m.CriterionStatus(criterion_id=criterion.id, status="unverified"))
            fingerprint = m.criterion_fingerprint(criterion)
            checks = [e for e in evidence if e.evidence_id not in reassessed and criterion.id in e.criteria_ids
                      and e.criterion_fingerprints.get(criterion.id, fingerprint) == fingerprint]
            # A passing QA check cannot override a failed independent safety review.
            failures = {e.evidence_id: e for e in checks if not e.passed and self.registry.has(e.role_id)
                        and _is_verifier(self.registry.get(e.role_id))}
            verifier = criterion.verifiable_by.strip().casefold()
            if self.registry.has(verifier) and _is_verifier(self.registry.get(verifier)):
                checks = [e for e in checks if e.role_id == verifier]
            elif any(o.role_id == "qa" and criterion.id in o.criteria_ids for o in orders):
                checks = [e for e in checks if e.role_id == "qa"]
            elif verifier in {r.id for r in self.registry.list_roles(False)}:
                checks = [e for e in checks if e.role_id == verifier]
            valid = [e.evidence_id for e in checks if e.passed and (
                brief.change_intent != m.ChangeIntent.REFACTOR or e.role_id != "qa" or
                (e.check_kind == "command_verification" and e.commands and all(c.exit_code == 0 for c in e.commands)))]
            failures.update((e.evidence_id, e) for e in checks if not e.passed)
            self_checked = simple_copy and brief.change_intent != m.ChangeIntent.REFACTOR and any(
                d.result_snapshot == snapshot and criterion.id in d.criteria_claimed
                and d.self_check_commands and all(c.exit_code == 0 for c in d.self_check_commands)
                and not d.unresolved_issues for d in deliverables[-1:])
            if not self_checked and not self.features.qa_enabled and not (
                    self.registry.has(verifier) and _is_verifier(self.registry.get(verifier))):
                self_checked = any(
                    d.result_snapshot == snapshot and criterion.id in d.criteria_claimed
                    and not d.unresolved_issues and all(c.exit_code == 0 for c in d.self_check_commands)
                    for d in deliverables)
            if failures:
                # A negative QA batch blocks acceptance but may include checks that
                # never ran. Only an individual finding establishes failure here.
                direct = any(e.role_id != "qa" or len(set(e.criteria_ids)) == 1 for e in failures.values())
                outcome = "failed" if direct or status.status == "failed" else "unverified"
                note = status.notes if status.status == outcome else ""
                status = m.CriterionStatus(criterion_id=criterion.id, status=outcome, evidence_ids=list(failures),
                    notes=note or ("当前候选快照存在失败记录" if outcome == "failed" else "QA 总体验证未通过，缺少本项独立结论"))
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
        handoff_audit = {}
        if handoff:
            request, bundle = handoff
            source = request.delivery.order_id
            latest = next((d for d in reversed(deliverables) if d.order_id == source), None)
            resolved = not mandatory and request.resolved(latest, reinspection, evidence, report, bundle)
            if resolved:
                # Preserve the delivery. Only this report may cite both signed rechecks.
                unresolved[source] = []
            elif report.verdict == m.AuditVerdict.ACCEPTED:
                report.verdict = m.AuditVerdict.BLOCKED
                report.blocking_reasons.append("开发交付遗留的验证缺口尚未由原 QA 和 PM 逐项确认")
            handoff_audit["verification_handoff"] = dict(
                order_id=source, digest=request.digest, resolved=resolved,
                checks={actor: [x.model_dump() for x in checks] for actor, checks in request.checks.items()})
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
                    **handoff_audit,
                    **({"reassessed_qa_batches": sorted(reassessed)} if reassessed else {}),
                    code_accepted=report.code_accepted, deployed_to_production=report.deployed_to_production,
                    failed=[cid for cid in mandatory if statuses[cid].status == "failed"],
                    unverified=[cid for cid in mandatory if statuses[cid].status == "unverified"])
        return report

    def _complete_direct(self, brief: m.RequirementBrief, spec: m.UnifiedSpec,
                         orders: list[m.WorkOrder]) -> m.ReviewReport:
        """Complete a lightweight direct execution without QA gates or rework loops."""
        pid = spec.project_id
        snapshot = self.workspace.compute_snapshot()
        view = self.get_status(pid)
        if view.current_snapshot != snapshot:
            self._snapshot(pid, snapshot)
            view = self.get_status(pid)
        order_ids = {o.order_id for o in orders}
        deliverables = [d for d in self.store.list_deliverables(pid) if d.order_id in order_ids]
        latest_by_order = {d.order_id: d for d in deliverables}
        pending = {r.work_order_id for r in view.pending_approvals}
        incomplete = [o for o in orders if o.status not in (
            m.WorkOrderStatus.AWAITING_REVIEW, m.WorkOrderStatus.ACCEPTED)]
        blocking_reasons: list[str] = []
        for order in incomplete:
            if order.order_id not in pending:
                blocking_reasons.append(f"{order.instance_id}：{order.blocked_reason or order.status.value}")
        for order in orders:
            delivery = latest_by_order.get(order.order_id)
            if delivery is None and order.order_id not in pending and order not in incomplete:
                blocking_reasons.append(f"{order.instance_id}：缺少执行交付记录")
            elif delivery and delivery.unresolved_issues:
                blocking_reasons.extend(f"{order.instance_id}：{issue}" for issue in delivery.unresolved_issues)
        succeeded = bool(orders) and not blocking_reasons and not pending
        changed_files = sorted({p for d in latest_by_order.values() for p in d.changed_files})
        summaries = [f"{d.instance_id}：{d.summary}" for d in latest_by_order.values() if d.summary.strip()]
        if succeeded:
            summary = "轻量直接执行完成"
            if changed_files:
                preview = ", ".join(changed_files[:6]) + (" 等" if len(changed_files) > 6 else "")
                summary += f"（变更 {len(changed_files)} 个文件：{preview}）"
            if summaries:
                summary += "。" + "；".join(summaries)
        elif pending:
            summary = "轻量直接执行暂停：存在待人工审批的高危操作。"
        else:
            summary = "轻量直接执行未完成：" + "；".join(blocking_reasons[:4])
        statuses = [
            m.CriterionStatus(
                criterion_id=c.id,
                status="verified" if succeeded else "unverified",
                notes="轻量直接执行完成（已停用 QA 门控与工单返工）" if succeeded else (
                    blocking_reasons[0] if blocking_reasons else "等待处理"),
            )
            for c in spec.acceptance_criteria
        ]
        report = m.ReviewReport(
            review_id=_id("review"),
            project_id=pid,
            spec_version=spec.version,
            snapshot_hash=snapshot,
            verdict=m.AuditVerdict.ACCEPTED if succeeded else m.AuditVerdict.BLOCKED,
            summary=summary[:2000],
            criteria_statuses=statuses,
            blocking_reasons=blocking_reasons,
            code_accepted=succeeded,
            deployed_to_production=view.deployed_to_production,
        )
        self.store.save_review_report(report)
        self._message(pid, "review_summary", report.summary, verdict=report.verdict,
                      code_accepted=report.code_accepted, lightweight=True)
        self._event(pid, "project.reviewed", snapshot=snapshot, verdict=report.verdict,
                    code_accepted=report.code_accepted, deployed_to_production=report.deployed_to_production,
                    lightweight=True, failed=[],
                    unverified=[] if succeeded else [c.id for c in spec.acceptance_criteria])
        return report

    def _advance(self, brief: m.RequirementBrief, spec: m.UnifiedSpec, *,
                 qa_recheck: m.WorkOrder | None = None, handoff: VerificationHandoff | None = None,
                 bundle: ReviewEvidence | None = None, prior_qa_evidence_ids: list[str] | None = None) -> None:
        pid = spec.project_id
        if self.features.lightweight_execution and not qa_recheck:
            checkpoint()
            self.store.update_project_status(pid, status="execution")
            orders = self._dispatch_ready(spec)
            report = self._complete_direct(brief, spec, orders)
            if self.get_status(pid).pending_approvals:
                self.store.update_project_status(pid, status="waiting_approval", code_accepted=report.code_accepted)
                return
            if report.code_accepted:
                for order in orders:
                    order.status = m.WorkOrderStatus.ACCEPTED
                    self.store.save_work_order(order)
                self.store.update_project_status(pid, status="completed", code_accepted=True)
                self._event(pid, "project.completed", version=spec.version, lightweight=True)
                return
            self.store.update_project_status(pid, status="blocked", code_accepted=False)
            return
        while True:
            checkpoint()
            self.store.update_project_status(pid, status="execution")
            reinspection = None
            verification = None
            if qa_recheck:
                expected = self.get_status(pid).current_snapshot
                # Concurrent read-only discussion may append events after the authorized recheck.
                if bundle is not None:
                    reinspection = (qa_recheck, set(prior_qa_evidence_ids or ()),
                                    {e.evidence_id for e in self.store.list_evidence(pid)})
                    if handoff:
                        verification = (handoff, bundle)
                self._execute(spec, qa_recheck, recheck_only=True)
                if self.workspace.compute_snapshot() != expected:
                    raise WorkspaceChangedError("只读补验时工作区已变化，结果不可用于验收")
                orders = self._active_orders(pid)
            else:
                orders = self._dispatch_ready(spec)
            report = self._review(brief, spec, orders, reinspection=reinspection, handoff=verification)
            if report is None:
                return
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
            if qa_recheck:
                break
            plan = plan_rework(orders, report, self.store.list_events(pid), self.store.list_deliverables(pid),
                               self.store.list_evidence(pid, only_fresh=True, snapshot_hash=report.snapshot_hash))
            if not self._schedule_rework(pid, orders, plan):
                break
        self.store.update_project_status(pid, status="blocked", code_accepted=False)

    def _schedule_rework(self, pid: str, orders: list[m.WorkOrder], plan: ReworkPlan) -> bool:
        by_id = {o.order_id: o for o in orders}
        for oid, changes in plan.exhausted.items():
            order = by_id[oid]
            if not plan.repairs:
                self._block(order, rework_limit_reason(changes, stalled=oid in plan.stalled))
            else:
                self._event(pid, "work.rework_limit", order.instance_id, order_id=oid, changes=changes,
                            limit=order.max_reworks, stalled=oid in plan.stalled)
        if not plan.repairs:
            return False
        events, brief = self.store.list_events(pid), self.store.get_brief(pid)
        spec = self.store.get_latest_spec(pid)
        for oid in plan.repairs:
            order = by_id[oid]
            restore_rechecked_order(order, events, brief, self.registry.get(order.role_id), self.policy)
        # Consumers must see the revised shared definitions. Avoid reversing
        # the edge for service contracts that the architect also reviews.
        providers = {by_id[key].instance_id: key for key in plan.repairs if by_id[key].role_id == "architect"}
        repairs = []
        affected = set()
        for oid, changes in plan.repairs.items():
            order = by_id[oid]
            if order.rework_count >= order.max_reworks:
                self._block(order, rework_limit_reason(changes))
                continue
            if providers and spec and order.role_id == "implementer":
                required = [providers[c.provider_instance_id] for c in spec.contracts
                            if c.provider_instance_id in providers and order.instance_id in c.consumer_instance_ids]
                order.dependencies = safe_dependencies(order, required, by_id)
            if order.status == m.WorkOrderStatus.BLOCKED and order.phase == m.Phase.EXECUTION:
                # A new edit may be assigned, but never repeat a denied operation.
                order.allowed_tools = [t for t in order.allowed_tools if t not in {"run_command", "deploy_release"}]
                order.rework_feedback.append("仅按本次返工清单修复。验证由独立 QA 负责，不重放上次的操作。")
            order.rework_count += 1
            order.rework_feedback.extend(changes)
            related = [f"{by_id[key].instance_id}：" + "；".join(notes)[:800]
                       for key, notes in plan.repairs.items() if key != oid
                       and set(order.contract_ids).intersection(by_id[key].contract_ids)]
            if related:
                order.rework_feedback.append("相关工单的修订要求（供接口对齐，不扩大本工单范围）：\n" +
                                             "\n".join(related)[:4000])
            if order.role_id == "docs":
                producers = [key for key in plan.repairs if by_id[key].role_id != "docs"
                             and by_id[key].phase == m.Phase.EXECUTION]
                order.dependencies = safe_dependencies(order, producers, by_id)
            held = plan.held_docs.get(oid)
            if held:
                order.rework_feedback.append("本轮只修正现有文档中可独立验证的说明和测试条件，"
                                             "不得修改配置模板、访问外部或声明已核验。以下依赖仍待解决："
                                             + held.discovered_dependency)
            order.status, order.blocked_reason = m.WorkOrderStatus.REWORK, ""
            self.store.save_work_order(order)
            self._event(pid, "work.rework", order.instance_id, order_id=oid, changes=changes,
                        progress=plan.progress.get(oid),
                        **({"held_dependency": held.model_dump()} if held else {}))
            affected.update(order.criteria_ids)
            repairs.append(oid)
        if not repairs:
            return False
        for order in orders:
            if order.order_id in plan.reverify:
                order.status, order.blocked_reason = m.WorkOrderStatus.PENDING, ""
                self.store.save_work_order(order)
                self._event(pid, "work.reverify", order.instance_id, order_id=order.order_id,
                            dependencies=order.dependencies)
            elif order.order_id in plan.rechecks:
                original = order.model_dump(include={"dependencies", "write_scope", "allowed_tools"})
                order.status, order.blocked_reason = m.WorkOrderStatus.PENDING, ""
                order.allowed_tools = [t for t in order.allowed_tools if t in READ_ONLY_TOOLS]
                order.write_scope = []
                order.rework_feedback.append("仅复核当前候选中已完成的改动，更新交付记录。"
                                             "勿重写文件或请求执行命令，需实测的事项交独立 QA。")
                order.dependencies = safe_dependencies(order, repairs, by_id)
                self.store.save_work_order(order)
                self._event(pid, "work.recheck", order.instance_id, order_id=order.order_id, **original)
            elif (order.status == m.WorkOrderStatus.AWAITING_REVIEW
                    and _is_verifier(self.registry.get(order.role_id))
                    and set(repairs).intersection(order.dependencies)):
                order.status = m.WorkOrderStatus.PENDING
                self.store.save_work_order(order)
        self._expire_evidence(pid, affected)
        held = "、".join(by_id[key].instance_id for key in plan.exhausted)
        self._message(pid, "status", f"终审已派发 {len(repairs)} 张返工单，"
                      f"{len(plan.rechecks)} 张工单将只读复核。修复后由独立成员重新验证。"
                      + (f"{held} 已暂停自动返工，相关问题仍待解决。" if held else ""))
        return True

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
        if approved and not self.features.matches_execution_mode(self.store.list_events(pid)):
            raise WorkspaceChangedError("工单系统开关已变化，请恢复原设置后审批，或拒绝操作并重新规划")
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
        brief = brief.model_copy(deep=True)
        changed = _apply_delta(brief, plan)
        requested = list(dict.fromkeys(plan.affected_criteria_ids + plan.regression_criteria_ids))
        requested = [i for i in requested if i not in plan.deprecated_criteria_ids]
        if set(requested) - set(_criterion_ids(brief if plan.needs_spec_revision else spec)):
            raise OrchestratorError("增量计划包含未在方案中登记的验收项")
        self._event(pid, "iteration.planned", plan=plan.model_dump(mode="json"))
        if not self._check_members(brief, plan.affected_roles):
            return self.get_status(pid)
        self.store.update_project_status(pid, status="planning", code_accepted=False)
        members = {m.instance_id: m for m in brief.selected_members}
        members.update({m.instance_id: m for m in plan.affected_roles})
        brief = brief.model_copy(update={"selected_members": list(members.values())})
        self.store.save_brief(brief)
        self._expire_evidence(pid, changed)
        if plan.needs_spec_revision:
            spec = self._negotiate(brief, plan.affected_roles, prior=spec,
                                   feedback=f"{feedback}\n{plan.spec_revision_reason}")
            if spec.status != m.SpecStatus.LOCKED:
                return self.get_status(pid)
        scheduled = {a.instance_id: a for a in plan.affected_roles}
        if not self.features.lightweight_execution:
            for member in brief.selected_members:
                if member.role_id in {"qa", "security"} and self.registry.has(member.role_id):
                    scheduled[member.instance_id] = member
        criteria = requested or _criterion_ids(spec)
        criteria.extend(c.id for c in spec.acceptance_criteria if c.id not in criteria and c.id in changed)
        regressions = set(criteria) | {c.id for c in spec.acceptance_criteria if c.mandatory}
        # Even a same-content iteration must collect new evidence for the requested regressions.
        self._expire_evidence(pid, regressions)
        if not self._run_baseline(spec):
            return self.get_status(pid)
        self._create_orders(brief, spec, list(scheduled.values()), feedback=f"{feedback}\n{plan.summary}", criteria=criteria)
        self._advance(brief, spec)
        return self.get_status(pid)


def create_orchestrator(workspace_dir: Path | str, *, llm: LLMClientProtocol | None = None,
                        extra_roles_dirs: list[Path] | None = None, env_file: Path | str | None = None,
                        db_path: Path | str | None = None, store: StateStoreProtocol | None = None,
                        harness_config: m.ProjectHarnessConfig | None = None,
                        config_root: Path | str | None = None,
                        release_executor: Callable[..., m.CommandExecutionRecord] | None = None,
                        features: FeatureSettings | None = None) -> PMOrchestrator:
    from pm_orchestrator.agent_runner import AgentRunner
    from pm_orchestrator.harnesses import CustomAPIConfigStore, RoutingAgentRunner
    from pm_orchestrator.llm import OpenAICompatibleClient
    from pm_orchestrator.policy import PolicyEngine
    from pm_orchestrator.state import StateStore
    from pm_orchestrator.workspace import WorkspaceManager

    if store is not None and db_path is not None:
        raise ValueError("指定已有状态库时不能同时指定数据库路径")
    root = Path(workspace_dir).resolve()
    active_features = features if features is not None else FeatureController(config_root or root).settings
    registry = RoleRegistry.load_default(
        [root / ".pm-agent" / "roles", *(extra_roles_dirs or [])],
        disabled_roles=active_features.disabled_roles,
    )
    if llm is None and harness_config is None:
        llm = OpenAICompatibleClient(CustomAPIConfigStore(config_root or root, env_file).resolve(root))
    workspace, policy = WorkspaceManager(root), PolicyEngine()
    if store is None:
        store = StateStore(db_path or root / ".pm-agent" / "state.db")
    if harness_config is not None:
        runner = RoutingAgentRunner(policy, workspace, harness_config, llm=llm, config_root=config_root,
            settings_file=env_file, pm_role=registry.get("pm"), release_executor=release_executor,
            event_sink=store.append_event)
    else:
        runner = AgentRunner(llm, policy, workspace, pm_role=registry.get("pm"), release_executor=release_executor)
    return PMOrchestrator(registry, store, policy, workspace, runner, features=active_features)
