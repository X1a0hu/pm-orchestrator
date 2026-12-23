"""Clause-level signature requirements, reviewer projections and amendment eligibility."""

from dataclasses import dataclass, field

from pm_orchestrator import models as m
from pm_orchestrator.interfaces import OrchestratorError
from pm_orchestrator.resolution import related_contract_ids


def retain_redispatch_criteria(brief: m.RequirementBrief, spec: m.UnifiedSpec) -> None:
    """Preserve the old checks and keep new checks independently verifiable before sign-off."""
    original = {c.id: c.model_copy() for c in brief.acceptance_criteria}
    names = {name.casefold() for a in brief.selected_members for name in (a.role_id, a.instance_id)}
    proposed = {}
    problems = []
    for item in spec.acceptance_criteria:
        name = item.verifiable_by.strip().casefold()
        if name in names:
            item = item.model_copy(update={'verifiable_by': 'qa'})
        elif item.id not in original:
            # Never silently replace an additional specialist or manual review with QA.
            problems.append(f'新增验收项 {item.id} 的核验人不在本次分工中，请核对核验要求')
        if item.id in proposed and proposed[item.id] != item:
            problems.append(f'验收项 {item.id} 有不同要求，请为不同要求分配唯一编号')
        proposed[item.id] = item
    if problems:
        # Keep the conflicting proposal intact for the existing PM revision loop. No orders may start yet.
        spec.blocked_reason = '\n'.join(filter(None, [spec.blocked_reason, *dict.fromkeys(problems)]))
        return
    spec.acceptance_criteria = [*original.values(), *(c for key, c in proposed.items() if key not in original)]


def spec_issues(brief: m.RequirementBrief, spec: m.UnifiedSpec) -> list[str]:
    issues = list(spec.user_decisions_needed)
    if brief.change_intent == m.ChangeIntent.REFACTOR:
        contract = spec.preservation_contract
        if not contract or not any(s.strip() for s in (
                *contract.preserved_interfaces, *contract.preserved_behaviors, *contract.regression_checks)):
            issues.append("重构必须提供 preservation_contract，列出保留的行为、接口或回归检查")
    if spec.status == m.SpecStatus.BLOCKED or spec.blocked_reason:
        issues.append(spec.blocked_reason or "方案仍有阻塞")
    required = {c.id for c in brief.acceptance_criteria if c.mandatory}
    missing = required - {c.id for c in spec.acceptance_criteria if c.mandatory}
    if missing:
        issues.append(f"方案缺少强制验收项 {sorted(missing)}")
    if m.RiskCategory.SHARED_CONTRACT in brief.risk_signals and not spec.contracts:
        issues.append("跨角色接口缺少提供方、消费方及正常和异常样例")
    return issues


def participants(contract: m.InterfaceContract) -> list[str]:
    return [contract.provider_instance_id, *contract.consumer_instance_ids]


def review_targets(spec: m.UnifiedSpec, members: list[m.RoleAssignment]) -> dict[str, set[str]]:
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
        parties = participants(contract)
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


def signed_content(spec: m.UnifiedSpec, instance_id: str, clause_ids: set[str]) -> tuple:
    clauses = [c for c in spec.clauses if c.clause_id in clause_ids]
    criteria = {i for c in clauses for i in c.related_criteria_ids}
    contracts = [c for c in spec.contracts if instance_id in participants(c)
                 or any(c.contract_id in clause.details or c.contract_id == clause.clause_id for clause in clauses)]
    return (clauses, contracts, [c for c in spec.acceptance_criteria if c.id in criteria],
            spec.shared_file_owners, spec.contract_paths, spec.preservation_contract)


@dataclass
class ReviewRound:
    """Keep vetoes separate from objections that a PM may resolve."""
    spec: m.UnifiedSpec
    number: int
    targets: dict[str, set[str]]
    issues: list[str]
    signatures: list[m.SpecReview] = field(default_factory=list)
    dissent: list[str] = field(default_factory=list)

    @classmethod
    def prepare(cls, brief, spec, turn):
        issues = spec_issues(brief, spec)
        try:
            targets = review_targets(spec, brief.selected_members)
            if len(brief.selected_members) > 1 and not any(targets.values()):
                issues.append("多成员方案缺少必需条款的定向签核者")
        except OrchestratorError as exc:
            targets = {}
            issues.append(str(exc))
        return cls(spec, turn, targets, issues)

    def record(self, review: m.SpecReview, needed: set[str]) -> set[str]:
        self.signatures.append(review)
        current = {c.clause_id for c in self.spec.clauses}
        approved = {f.clause_id for f in review.clause_feedbacks if f.decision == m.ReviewDecision.APPROVE}
        objections = [f for f in review.clause_feedbacks if f.decision == m.ReviewDecision.OBJECT]
        rejected = {f.clause_id for f in objections}
        unresolved = (needed - (approved & current)) | rejected
        if unresolved:
            reasons = objection_reasons(review.reviewer_instance_id, unresolved, objections)
            if unresolved == rejected:
                self.dissent.extend(reasons)
            else:
                self.issues.extend(reasons)
        return unresolved

    def disputes(self, brief: m.RequirementBrief) -> set[str]:
        if self.issues or not self.dissent:
            return set()
        return review_disputes(brief, self.spec, self.signatures)


def objection_reasons(actor, unresolved, objections):
    return [f"{actor} 未签核 {sorted(unresolved)}",
            *(f"{f.basis_or_conflict}；解除条件 {f.resolution_condition}" for f in objections)]


def review_disputes(brief, spec, reviews) -> set[str]:
    """Only a complete round whose sole blockers are signed objections can be amended."""
    if spec.user_decisions_needed or brief.open_questions or not reviews:
        return set()
    try:
        targets = review_targets(spec, brief.selected_members)
    except OrchestratorError:
        return set()
    roles = {a.instance_id: a.role_id for a in brief.selected_members}
    ids = {c.clause_id for c in spec.clauses}
    if len(ids) != len(spec.clauses) or len(roles) != len(brief.selected_members):
        return set()
    signed, disputed = set(), set()
    for review in reviews:
        actor = review.reviewer_instance_id
        feedback = {f.clause_id: f for f in review.clause_feedbacks}
        if (review.spec_version != spec.version or actor in signed or roles.get(actor) != review.role_id
                or len(feedback) != len(review.clause_feedbacks) or not feedback.keys() <= ids
                or not targets[actor] <= feedback.keys()):
            return set()
        signed.add(actor)
        disputed.update(f.clause_id for f in feedback.values() if f.decision == m.ReviewDecision.OBJECT)
    if any(needed and name not in signed for name, needed in targets.items()):
        return set()
    return disputed


def saved_disputes(detail: m.ProjectDetailResponse, blocked: m.ProjectEvent) -> set[str]:
    """Only a complete set of signatures can confirm a recorded technical dispute."""
    spec = detail.specs[-1]
    if (blocked.actor != "pm" or blocked.project_id != spec.project_id
            or blocked.payload.get("version") != spec.version):
        return set()
    reviews = detail.spec_reviews.get(str(spec.version), [])
    disputed = review_disputes(detail.brief, spec, reviews)
    if "disputed_clauses" in blocked.payload:
        return disputed if blocked.payload["disputed_clauses"] == sorted(disputed) else set()

    # Legacy records have no separate marker for PM vetoes or missing criteria.
    reasons = []
    for review in reviews:
        objections = [f for f in review.clause_feedbacks if f.decision == m.ReviewDecision.OBJECT]
        if objections:
            reasons.extend(objection_reasons(review.reviewer_instance_id, {f.clause_id for f in objections}, objections))
    return disputed if spec.blocked_reason == "\n".join(reasons) else set()


def focused_reviews(spec, members, previous, disputed, prior):
    targets = review_targets(spec, members)
    directory = {r.reviewer_instance_id: r for r in previous}
    changed = [c for c in spec.contracts if c not in prior.contracts]
    carry, reviewers = {}, []
    for member in members:
        name = member.instance_id
        old = directory.get(name)
        original = old.clause_feedbacks if old else []
        needed = disputed.intersection(targets[name] | {f.clause_id for f in original})
        for contract in changed:
            if name in participants(contract):
                needed.update(key for key in disputed
                              if contract.contract_id in related_contract_ids(prior, {key}))
        carry[name] = [f for f in original if f.clause_id not in needed]
        if not needed:
            continue
        projection = spec.model_copy(deep=True)
        projection.clauses = [c for c in projection.clauses if c.clause_id in needed]
        for clause in projection.clauses:
            if name not in clause.required_reviewers:
                clause.required_reviewers.append(name)
        relevant = related_contract_ids(prior, needed) | related_contract_ids(spec, needed)
        projection.contracts = [c for c in projection.contracts if c.contract_id in relevant]
        conditions = [f.resolution_condition for f in original if f.decision == m.ReviewDecision.OBJECT]
        projection.revision_reason = "\n".join(["PM 定向修订", spec.revision_reason, *conditions])
        reviewers.append((member, needed, projection))
    return carry, reviewers
