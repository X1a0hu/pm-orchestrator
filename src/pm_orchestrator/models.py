"""Core Pydantic v2 data contracts and state enums for PM Orchestrator."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from enum import StrEnum
from typing import Annotated, Any, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, PrivateAttr, field_validator, model_validator


def utc_now_iso() -> str:
    """Return an ISO-8601 UTC timestamp string."""
    return datetime.now(timezone.utc).isoformat()


class StrictModel(BaseModel):
    """Base contract model forbidding unknown fields."""

    model_config = ConfigDict(extra="forbid")


class HarnessBackend(StrEnum):
    CUSTOM_API = "custom_api"
    CODEX = "codex"
    ANTIGRAVITY = "antigravity"


ReasoningEffort = Literal["none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"]
ServiceTier = Literal["default", "priority"]
RoutingTier = Literal["fast", "balanced", "deep"]
RouteSource = Literal["instance", "role", "tier", "default"]


def _distinct_consultants(roles: list[str]) -> list[str]:
    if len(set(roles)) != len(roles) or any(
        r == "pm" or r.startswith("consult:") or r != r.strip() or not r.isprintable() for r in roles
    ):
        raise ValueError("请指定不同的顾问角色，PM 始终参与汇总")
    return roles


# None lets the PM decide. An explicit empty selection means PM only for this turn.
Consultants = Annotated[list[Annotated[str, Field(min_length=1, max_length=128)]],
                        Field(max_length=3), AfterValidator(_distinct_consultants)]


class ModelIdentity(StrictModel):
    """Host-side attribution for an execution, a check or the final review."""

    backend: HarnessBackend
    model: str
    requested_model: str = ""
    observed_models: list[str] = Field(default_factory=list)
    source: Literal["runtime", "binding", "unknown"]


class RoleHarnessBinding(StrictModel):
    backend: HarnessBackend
    model: str | None = None
    effort: ReasoningEffort | None = Field(default=None, exclude_if=lambda v: v is None)
    service_tier: ServiceTier | None = Field(default=None, exclude_if=lambda v: v is None)

    @model_validator(mode="after")
    def check_options(self):
        if self.backend != HarnessBackend.CODEX and self.service_tier:
            raise ValueError("Fast 仅支持 Codex")
        if self.backend == HarnessBackend.ANTIGRAVITY and self.effort in {"minimal", "ultra"}:
            raise ValueError("Antigravity 不支持该思考强度")
        return self


class ProjectHarnessConfig(StrictModel):
    max_consultants: int = Field(default=3, ge=0, le=3, strict=True, exclude_if=lambda v: v == 3)
    default_backend: HarnessBackend = HarnessBackend.CUSTOM_API
    default_model: str | None = None
    default_effort: ReasoningEffort | None = Field(default=None, exclude_if=lambda v: v is None)
    default_service_tier: ServiceTier | None = Field(default=None, exclude_if=lambda v: v is None)
    role_bindings: dict[str, RoleHarnessBinding] = Field(default_factory=dict)
    tier_bindings: dict[RoutingTier, RoleHarnessBinding] = Field(default_factory=dict, exclude_if=lambda v: not v)

    def default_binding(self) -> RoleHarnessBinding:
        return RoleHarnessBinding(backend=self.default_backend, model=self.default_model,
                                  effort=self.default_effort, service_tier=self.default_service_tier)

    @model_validator(mode="after")
    def check_default(self):
        self.default_binding()
        return self

    def route_source(self, role_id: str, instance_id: str | None = None,
                     routing_tier: RoutingTier | None = None) -> RouteSource:
        if instance_id and instance_id != role_id and instance_id in self.role_bindings:
            return "instance"
        if role_id in self.role_bindings:
            return "role"
        if routing_tier and routing_tier in self.tier_bindings:
            return "tier"
        return "default"

    def resolve(self, role_id: str, instance_id: str | None = None,
                routing_tier: RoutingTier | None = None) -> RoleHarnessBinding:
        """A PM can suggest a preset, never supply the engine, model or its tuning."""
        source = self.route_source(role_id, instance_id, routing_tier)
        if source == "instance" and instance_id:
            return self.role_bindings[instance_id]
        if source == "role":
            return self.role_bindings[role_id]
        if source == "tier" and routing_tier:
            return self.tier_bindings[routing_tier]
        return self.default_binding()


class HarnessStatus(StrictModel):
    backend: HarnessBackend
    display_name: str
    available: bool
    authenticated: bool
    binary_path: str | None = None
    version: str = ""
    default_model: str = ""
    default_effort: ReasoningEffort | None = None
    default_service_tier: ServiceTier | None = None
    detail: str = ""


class CustomAPIConfigView(StrictModel):
    configured: bool
    stored_key: bool = False
    preset: Literal["deepseek", "gemini", "openrouter", "siliconflow", "openai", "custom"] = "custom"
    base_url: str | None = None
    model: str = "deepseek-chat"
    masked_api_key: str = ""
    timeout_seconds: float = 90.0


class Phase(StrEnum):
    INTAKE = "intake"
    PLANNING = "planning"
    EXECUTION = "execution"
    VERIFICATION = "verification"
    REVIEW = "review"
    RELEASE = "release"


class SpecStatus(StrEnum):
    DRAFTING = "drafting"
    REVIEWING = "reviewing"
    LOCKED = "locked"
    BLOCKED = "blocked"


class WorkOrderStatus(StrEnum):
    PENDING = "pending"
    IN_PROGRESS = "in_progress"
    AWAITING_REVIEW = "awaiting_review"
    REWORK = "rework"
    BLOCKED = "blocked"
    ACCEPTED = "accepted"


class ReviewDecision(StrEnum):
    APPROVE = "approve"
    OBJECT = "object"


class AuditVerdict(StrEnum):
    ACCEPTED = "accepted"
    CHANGES_REQUESTED = "changes_requested"
    BLOCKED = "blocked"


class ApprovalStatus(StrEnum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    EXPIRED = "expired"


class RiskCategory(StrEnum):
    UI_CHANGE = "ui_change"
    SHARED_CONTRACT = "shared_contract"
    DEPLOYMENT_ENV = "deployment_env"
    SECURITY_AUTH = "security_auth"
    DATA_MIGRATION = "data_migration"
    PRODUCTION_RELEASE = "production_release"
    CORE_FLOW = "core_flow"


class ExternalOpStatus(StrEnum):
    PENDING_DISPATCH = "pending_dispatch"
    DISPATCHED_UNKNOWN = "dispatched_unknown"
    CONFIRMED_SUCCEEDED = "confirmed_succeeded"
    CONFIRMED_FAILED = "confirmed_failed"
    ROLLED_BACK = "rolled_back"


class RoleManifest(StrictModel):
    """Plugin manifest declaring a team member role's capabilities and requested tools."""

    schema_version: str = Field(default="1.0")
    id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    entrypoint: str = Field(min_length=1)
    responsibilities: list[str] = Field(min_length=1)
    capabilities: list[str] = Field(min_length=1)
    activate_when: list[str] = Field(min_length=1)
    phases: list[Phase] = Field(min_length=1)
    requested_tools_by_phase: dict[Phase, list[str]]
    default_write_scope: list[str] = Field(default_factory=list)
    outputs: list[str] = Field(min_length=1)
    recommended_model: str | None = None
    cost_preference: str | None = None


class AcceptanceCriterion(StrictModel):
    id: str = Field(min_length=1)
    description: str = Field(min_length=1)
    verifiable_by: str = Field(min_length=1)
    mandatory: bool = True


def criterion_fingerprint(criterion: AcceptanceCriterion) -> str:
    semantics = (criterion.description.strip(), criterion.verifiable_by.strip().casefold(), criterion.mandatory)
    return hashlib.sha256(json.dumps(semantics, separators=(',', ':')).encode()).hexdigest()


class TaskRouting(StrictModel):
    """Advisory task data only. The host resolves the binding and grants separately."""

    routing_tier: RoutingTier | None = Field(default=None, exclude_if=lambda v: v is None)
    routing_reason: str = Field(default="", max_length=240, exclude_if=lambda v: not v)
    task_guidance: str = Field(default="", max_length=1200, exclude_if=lambda v: not v)

    @field_validator("routing_reason", "task_guidance", mode="before")
    @classmethod
    def clean_guidance(cls, value: Any) -> Any:
        from pm_orchestrator.memory import redact

        return redact(value.strip()) if isinstance(value, str) else value


class RoleAssignment(TaskRouting):
    read_scope: list[str] | None = None
    allowed_tools: list[str] | None = None
    allowed_commands: list[str] | None = None
    allowed_environments: list[str] | None = None
    read_only: bool = False
    instance_id: str = Field(min_length=1)
    role_id: str = Field(min_length=1)
    deliverable_owner_for: list[str] = Field(default_factory=list)
    review_focus: list[str] = Field(default_factory=list)
    write_scope: list[str] = Field(default_factory=list)
    rationale: str = Field(min_length=1)


class ChangeIntent(StrEnum):
    AUTO = "auto"
    GREENFIELD = "greenfield"
    MODIFY = "modify"
    REFACTOR = "refactor"


class RequirementBrief(StrictModel):
    change_intent: ChangeIntent = ChangeIntent.AUTO
    project_id: str = Field(min_length=1)
    user_request: str = Field(min_length=1)
    summary: str = Field(min_length=1)
    acceptance_criteria: list[AcceptanceCriterion] = Field(min_length=1)
    assumptions: list[str] = Field(default_factory=list)
    open_questions: list[str] = Field(default_factory=list)
    risk_signals: list[RiskCategory] = Field(default_factory=list)
    selected_members: list[RoleAssignment] = Field(min_length=1)


class ContractExample(StrictModel):
    name: str = Field(min_length=1)
    kind: Literal["normal", "error"]
    request_or_input: dict[str, Any]
    expected_output: dict[str, Any]
    notes: str = ""


class InterfaceContract(StrictModel):
    """Cross-role interface contract requiring at least one normal and one error example."""

    contract_id: str = Field(min_length=1)
    title: str = Field(min_length=1)
    provider_instance_id: str = Field(min_length=1)
    consumer_instance_ids: list[str] = Field(min_length=1)
    spec_summary: str = Field(min_length=1)
    examples: list[ContractExample] = Field(min_length=2)

    @model_validator(mode="after")
    def _require_normal_and_error_examples(self) -> "InterfaceContract":
        kinds = {ex.kind for ex in self.examples}
        if "normal" not in kinds or "error" not in kinds:
            raise ValueError(
                "InterfaceContract must include at least one 'normal' and one 'error' example."
            )
        return self


class SpecClause(StrictModel):
    clause_id: str = Field(min_length=1)
    title: str = Field(min_length=1)
    owner_instance_id: str = Field(min_length=1)
    required_reviewers: list[str] = Field(default_factory=list)
    details: str = Field(min_length=1)
    related_criteria_ids: list[str] = Field(default_factory=list)


class Proposal(StrictModel):
    iteration: int = Field(default=1, ge=1)
    instance_id: str = Field(min_length=1)
    role_id: str = Field(min_length=1)
    round_number: int = Field(ge=1)
    design_summary: str = Field(min_length=1)
    proposed_contracts: list[InterfaceContract] = Field(default_factory=list)
    dependencies_needed: list[str] = Field(default_factory=list)
    risks_and_questions: list[str] = Field(default_factory=list)
    suggested_write_scope: list[str] = Field(default_factory=list)


class ClauseFeedback(StrictModel):
    clause_id: str = Field(min_length=1)
    decision: ReviewDecision
    basis_or_conflict: str = Field(min_length=1)
    consequence: str = ""
    resolution_condition: str = ""

    @model_validator(mode="after")
    def _validate_objection_fields(self) -> "ClauseFeedback":
        if self.decision == ReviewDecision.OBJECT:
            if not self.consequence.strip() or not self.resolution_condition.strip():
                raise ValueError(
                    "OBJECT feedback must specify both 'consequence' and 'resolution_condition'."
                )
        return self


class SpecReview(StrictModel):
    reviewer_instance_id: str = Field(min_length=1)
    role_id: str = Field(min_length=1)
    spec_version: int = Field(ge=1)
    round_number: int = Field(ge=1)
    clause_feedbacks: list[ClauseFeedback] = Field(min_length=1)


class PreservationContract(StrictModel):
    preserved_interfaces: list[str] = Field(default_factory=list)
    preserved_behaviors: list[str] = Field(default_factory=list)
    allowed_changes: list[str] = Field(default_factory=list)
    baseline_checks: list[str] = Field(default_factory=list)
    regression_checks: list[str] = Field(default_factory=list)


class UnifiedSpec(StrictModel):
    preservation_contract: PreservationContract | None = None
    contract_paths: list[str] = Field(default_factory=list)
    project_id: str = Field(min_length=1)
    version: int = Field(ge=1)
    status: SpecStatus
    summary: str = Field(min_length=1)
    clauses: list[SpecClause] = Field(min_length=1)
    contracts: list[InterfaceContract] = Field(default_factory=list)
    shared_file_owners: dict[str, str] = Field(default_factory=dict)
    acceptance_criteria: list[AcceptanceCriterion] = Field(min_length=1)
    revision_reason: str = ""
    blocked_reason: str = ""
    user_decisions_needed: list[str] = Field(default_factory=list)


class WorkOrder(TaskRouting):
    # Host-only reference used by verification tools, never persisted or included in model prompts.
    review_base: dict[str, str] | None = Field(default=None, exclude=True)
    # Computed for one recipient only. Never serialize private notes into shared artifacts.
    context_notes: dict[str, Any] = Field(default_factory=dict, exclude=True)
    answer_for: str = ""
    attempt_id: str = ""
    read_scope: list[str] | None = None
    allowed_commands: list[str] | None = None
    allowed_environments: list[str] | None = None
    phase: Phase | None = None
    order_id: str = Field(min_length=1)
    project_id: str = Field(min_length=1)
    instance_id: str = Field(min_length=1)
    role_id: str = Field(min_length=1)
    title: str = Field(min_length=1)
    goal: str = Field(min_length=1)
    spec_version: int = Field(ge=1)
    base_snapshot: str = Field(min_length=1)
    write_scope: list[str] = Field(default_factory=list)
    allowed_tools: list[str] = Field(default_factory=list)
    contract_ids: list[str] = Field(default_factory=list)
    criteria_ids: list[str] = Field(default_factory=list)
    dependencies: list[str] = Field(default_factory=list)
    status: WorkOrderStatus = WorkOrderStatus.PENDING
    rework_count: int = Field(default=0, ge=0)
    max_reworks: int = Field(default=2, ge=0)
    rework_feedback: list[str] = Field(default_factory=list)
    blocked_reason: str = ""


class TaskGrant(StrictModel):
    attempt_id: str
    order_id: str
    project_id: str
    instance_id: str
    role_id: str
    phase: Phase | None
    spec_version: int
    base_snapshot: str
    read_scope: list[str] | None
    write_scope: list[str]
    allowed_tools: list[str]
    allowed_commands: list[str] | None
    allowed_environments: list[str] | None = None
    issued_snapshot: str = ""
    network_enabled: Literal[False] = False
    issued_at: str
    expires_at: str
    revoked_at: str = ""
    reason: str = ""


class HelpRequest(StrictModel):
    request_id: str = Field(min_length=1)
    from_instance_id: str = Field(min_length=1)
    work_order_id: str = Field(min_length=1)
    discovered_dependency: str = Field(min_length=1)
    needed_capability: str = Field(min_length=1)
    suggested_role_id: str | None = None
    blocks_current_order: bool = True


class HelpReply(StrictModel):
    request_id: str = Field(min_length=1)
    work_order_id: str = Field(min_length=1)
    answer: str = Field(min_length=1)
    resolved: bool = True


class HelpExchange(StrictModel):
    """Host-owned receipt. The source order and request ID identify one question."""

    project_id: str
    spec_version: int
    request: HelpRequest
    criteria_ids: list[str] = Field(default_factory=list)
    source_attempt_id: str = ""
    target_order_id: str = ""
    target_instance_id: str = ""
    target_attempt_id: str = ""
    answer_order_id: str = ""
    consumed_by_attempt_id: str = ""
    verification: bool = False
    status: Literal["routed", "received", "replied", "resolved", "blocked"] = "routed"
    answer: str = ""
    evidence_ids: list[str] = Field(default_factory=list)
    snapshot_hash: str = ""
    reason: str = ""
    created_at: str = Field(default_factory=utc_now_iso)
    updated_at: str = Field(default_factory=utc_now_iso)


class ApprovalRequest(StrictModel):
    requires_principal: bool = Field(default=False, exclude_if=lambda v: not v)
    approval_id: str = Field(min_length=1)
    project_id: str = Field(min_length=1)
    work_order_id: str = Field(min_length=1)
    requested_by: str = Field(min_length=1)
    operation: str = Field(min_length=1)
    target_environment: str = Field(min_length=1)
    artifact_version: str = Field(min_length=1)
    diff_summary: str = Field(min_length=1)
    impact: str = Field(min_length=1)
    rollback_plan: str = Field(min_length=1)
    status: ApprovalStatus = ApprovalStatus.PENDING
    created_at: str = Field(default_factory=utc_now_iso)
    expires_at: str = Field(min_length=1)


class ApprovalDecision(StrictModel):
    approval_id: str = Field(min_length=1)
    approved: bool
    approver: str = Field(min_length=1)
    operation: str = Field(min_length=1)
    artifact_version: str = Field(min_length=1)
    reason: str = ""
    decided_at: str = Field(default_factory=utc_now_iso)


class CommandExecutionRecord(StrictModel):
    criteria_ids: list[str] = Field(default_factory=list, exclude_if=lambda v: not v)
    verification_eligible: bool = Field(default=True, exclude_if=lambda v: v)
    attempt_id: str = Field(default="", exclude_if=lambda v: not v)
    sandboxed: bool = Field(default=False, exclude_if=lambda v: not v)
    snapshot_hash: str = Field(default="", exclude_if=lambda v: not v)
    command: str = Field(min_length=1)
    exit_code: int
    stdout_excerpt: str = ""
    stderr_excerpt: str = ""
    environment: str = "isolated"


class BaselineRun(StrictModel):
    run_id: str = Field(min_length=1)
    project_id: str = Field(min_length=1)
    spec_version: int = Field(default=1, ge=1)
    snapshot_hash: str = Field(min_length=1)
    commands: list[CommandExecutionRecord] = Field(default_factory=list)
    passed: bool
    summary: str = ""
    created_at: str = Field(default_factory=utc_now_iso)


class VerificationEvidence(StrictModel):
    inconclusive: bool = Field(default=False, exclude_if=lambda v: not v)
    model_identity: ModelIdentity | None = Field(default=None, exclude_if=lambda v: v is None)
    attempt_id: str = Field(default="", exclude_if=lambda v: not v)
    order_id: str = Field(default="", exclude_if=lambda v: not v)
    check_kind: Literal["static_inspection", "command_verification"] = "command_verification"
    spec_version: int = 0
    criterion_fingerprints: dict[str, str] = Field(default_factory=dict)
    evidence_id: str = Field(min_length=1)
    project_id: str = Field(min_length=1)
    produced_by: str = Field(min_length=1)
    role_id: str = Field(min_length=1)
    snapshot_hash: str = Field(min_length=1)
    artifact_version: str = Field(min_length=1)
    criteria_ids: list[str] = Field(min_length=1)
    passed: bool
    summary: str = Field(min_length=1)
    test_cases: list[str] = Field(default_factory=list)
    commands: list[CommandExecutionRecord] = Field(default_factory=list)
    expected_vs_actual: str = ""
    stale: bool = False
    created_at: str = Field(default_factory=utc_now_iso)


class Deliverable(StrictModel):
    help_replies: list[HelpReply] = Field(default_factory=list, exclude_if=lambda v: not v)
    model_identity: ModelIdentity | None = Field(default=None, exclude_if=lambda v: v is None)
    attempt_id: str = Field(default="", exclude_if=lambda v: not v)
    order_id: str = Field(min_length=1)
    instance_id: str = Field(min_length=1)
    role_id: str = Field(min_length=1)
    spec_version: int = Field(ge=1)
    base_snapshot: str = Field(min_length=1)
    result_snapshot: str = Field(min_length=1)
    changed_files: list[str] = Field(default_factory=list)
    summary: str = Field(min_length=1)
    criteria_claimed: list[str] = Field(default_factory=list)
    self_check_commands: list[CommandExecutionRecord] = Field(default_factory=list)
    help_requests: list[HelpRequest] = Field(default_factory=list)
    unresolved_issues: list[str] = Field(default_factory=list)


class RepositoryContext(StrictModel):
    snapshot_hash: str
    total_files: int
    directory_summary: list[str]
    detected_stack: list[str]
    key_files: list[str]
    test_entrypoints: list[str]
    truncated: bool = False


class FilePatch(StrictModel):
    path: str
    change_type: Literal["added", "modified", "deleted"]
    before_sha256: str | None = None
    after_sha256: str | None = None
    unified_diff: str = ""
    truncated: bool = False


class ChangeSet(StrictModel):
    base_snapshot: str
    result_snapshot: str
    patches: list[FilePatch] = Field(default_factory=list)
    truncated: bool = False


class DiffRoutingFinding(StrictModel):
    triggered_roles: list[str] = Field(default_factory=list)
    reasons: list[str] = Field(default_factory=list)
    touched_shared_files: list[str] = Field(default_factory=list)
    touched_contract_files: list[str] = Field(default_factory=list)
    out_of_scope_files: list[str] = Field(default_factory=list)


class CriterionStatus(StrictModel):
    assurance: Literal["none", "self_check", "independent", "manual"] = "none"
    criterion_id: str = Field(min_length=1)
    status: Literal["verified", "failed", "unverified"]
    evidence_ids: list[str] = Field(default_factory=list)
    notes: str = ""


class ReworkInstruction(StrictModel):
    order_id: str = Field(min_length=1)
    instance_id: str = Field(min_length=1)
    reason: str = Field(min_length=1)
    required_changes: list[str] = Field(min_length=1)
    evidence_ids: list[str] = Field(default_factory=list)


class ReviewReport(StrictModel):
    reviewed_attempts: dict[str, str] = Field(default_factory=dict, exclude_if=lambda v: not v)
    author_models: list[str] = Field(default_factory=list, exclude_if=lambda v: not v)
    model_identity: ModelIdentity | None = Field(default=None, exclude_if=lambda v: v is None)
    execution_complete: bool = False
    review_id: str = Field(min_length=1)
    project_id: str = Field(min_length=1)
    spec_version: int = Field(ge=1)
    snapshot_hash: str = Field(min_length=1)
    verdict: AuditVerdict
    summary: str = Field(min_length=1)
    criteria_statuses: list[CriterionStatus] = Field(min_length=1)
    rework_instructions: list[ReworkInstruction] = Field(default_factory=list)
    blocking_reasons: list[str] = Field(default_factory=list)
    code_accepted: bool = False
    deployed_to_production: bool = False


class ExternalOperationRecord(StrictModel):
    op_id: str = Field(min_length=1)
    project_id: str = Field(min_length=1)
    work_order_id: str = Field(min_length=1)
    approval_id: str = Field(min_length=1)
    operation: str = Field(min_length=1)
    target_environment: str = Field(min_length=1)
    artifact_version: str = Field(min_length=1)
    status: ExternalOpStatus
    external_ref: str = ""
    updated_at: str = Field(default_factory=utc_now_iso)


class IncrementalPlan(StrictModel):
    added_criteria: list[AcceptanceCriterion] = Field(default_factory=list)
    updated_criteria: list[AcceptanceCriterion] = Field(default_factory=list)
    deprecated_criteria_ids: list[str] = Field(default_factory=list)
    feedback: str = Field(min_length=1)
    summary: str = Field(min_length=1)
    affected_criteria_ids: list[str] = Field(default_factory=list)
    affected_roles: list[RoleAssignment] = Field(min_length=1)
    needs_spec_revision: bool = False
    spec_revision_reason: str = ""
    regression_criteria_ids: list[str] = Field(default_factory=list)


class ProjectEvent(StrictModel):
    seq: int = 0
    project_id: str = Field(min_length=1)
    event_type: str = Field(min_length=1)
    actor: str = Field(min_length=1)
    payload: dict[str, Any] = Field(default_factory=dict)
    created_at: str = Field(default_factory=utc_now_iso)


class ProjectSnapshotView(StrictModel):
    project_id: str = Field(min_length=1)
    user_request: str = Field(min_length=1)
    status: str = Field(min_length=1)
    current_spec_version: int = 0
    current_snapshot: str = ""
    code_accepted: bool = False
    deployed_to_production: bool = False
    pending_approvals: list[ApprovalRequest] = Field(default_factory=list)
    work_orders: list[WorkOrder] = Field(default_factory=list)
    latest_review: ReviewReport | None = None

    def batch_boundary(self, events: list[ProjectEvent]) -> ProjectEvent | None:
        """A new plan or iteration supersedes the previous dispatch, even before work starts."""
        return next((event for event in reversed(events) if event.event_type in {
            "plan.confirmed", "iteration.planned", "batch.started"}), None)

    def current_batch(self, events: list[ProjectEvent]) -> tuple[ProjectEvent | None, list[WorkOrder]]:
        """Only batches with recorded membership can be resumed."""
        # A confirmed execution can be admitted before its worker emits plan.confirmed.
        if self.status == "planning":
            return None, []
        marker = self.batch_boundary(events)
        if not marker:
            return None, [o for o in self.work_orders if o.spec_version == self.current_spec_version]
        if marker.event_type != "batch.started":
            return None, []
        previous = marker.payload.get("previous_orders")
        if not isinstance(previous, list) or not all(isinstance(i, str) for i in previous):
            return None, []
        old = set(previous)
        return marker, [o for o in self.work_orders if o.order_id not in old]


class ConversationMessage(StrictModel):
    message_id: str = Field(min_length=1)
    project_id: str = Field(min_length=1)
    role: Literal["user", "pm", "member", "system"]
    actor: str = Field(min_length=1)
    kind: Literal["request", "question", "answer", "decision_needed", "approval_request", "approval_decision",
                  "spec_update", "review_summary", "iteration", "status", "error", "chat", "plan", "confirmation"]
    content: str = Field(min_length=1)
    metadata: dict[str, Any] = Field(default_factory=dict)
    created_at: str = Field(default_factory=utc_now_iso)


SessionState = Literal["active", "archived", "trashed"]
SessionAction = Literal["rename", "archive", "trash", "restore", "purge"]


class DispatchProposal(StrictModel):
    """Optional structured part of a plan. The PM cannot set a backend, model or host identity."""

    summary: str = Field(min_length=1, max_length=600)
    change_intent: ChangeIntent = ChangeIntent.AUTO
    risk_signals: list[RiskCategory] = Field(default_factory=list, max_length=8)
    acceptance_criteria: list[AcceptanceCriterion] = Field(min_length=1, max_length=20)
    selected_members: list[RoleAssignment] = Field(min_length=1, max_length=8)


class DispatchRoute(StrictModel):
    instance_id: str
    binding: RoleHarnessBinding
    source: RouteSource


class DispatchPreview(StrictModel):
    proposal: DispatchProposal
    routes: list[DispatchRoute]
    context_key: str
    decision_refs: dict[str, int] = Field(default_factory=dict)


class DraftPlan(StrictModel):
    revision: int
    token: str
    snapshot: str
    content: str
    write_scope: list[str]
    dispatch_preview: DispatchPreview | None = Field(default=None, exclude_if=lambda v: v is None)


class Workflow(StrictModel):
    # Detect intentional legacy memo writes independently from stale workflow saves.
    _loaded_follow_up: str = PrivateAttr(default="")
    # Only these versions were available at confirmation. Later notes are for future plans.
    decision_refs: dict[str, int] = Field(default_factory=dict)
    # Older plans retain their original allowance until the next confirmation.
    rework_limit: int = Field(default=2, ge=1, le=20)
    follow_up: str = ""
    mode: Literal["chat", "plan", "execute"] = "chat"
    revision: int = 0
    plan: DraftPlan | None = None
    consultants: list[str] = Field(default_factory=list)
    change_intent: ChangeIntent | None = None


class AgentMemory(StrictModel):
    actor: str
    session_id: str
    snapshot: str = ""
    binding: str = ""
    summary: str = ""
    read_scope_key: str = ""
    spec_version: int = 0
    source_id: str = ""
    updated_at: str = Field(default_factory=utc_now_iso)


class MemoryEntry(StrictModel):
    """One immutable version of a project todo or a shared decision."""

    item_id: str
    version: int = Field(default=1, ge=1)
    kind: Literal["todo", "decision"]
    status: Literal["open", "in_progress", "done", "cancelled", "proposed", "confirmed", "withdrawn"]
    text: str = Field(min_length=1)
    owner: str = ""
    dependencies: list[str] = Field(default_factory=list)
    target_revision: int | None = None
    applies_to: list[str] = Field(default_factory=list)
    source_id: str = ""
    source_revision: int = 0
    evidence: str = ""
    updated_by: Literal["user", "pm", "legacy"]
    updated_at: str = Field(default_factory=utc_now_iso)


class MemorySource(StrictModel):
    source_id: str
    actor: str
    text: str
    created_at: str = Field(default_factory=utc_now_iso)
    message_id: str = ""


class ProjectSummary(StrictModel):
    is_primary: bool = False
    has_plan: bool = False
    running: bool = False
    executing: bool = False
    discussing: bool = False
    title: str = ""
    session_state: SessionState = "active"
    harness_config: ProjectHarnessConfig = Field(default_factory=ProjectHarnessConfig)
    workspace_path: str = ""
    project_id: str
    user_request: str
    status: str
    mode: Literal["live", "demo"] = "live"
    demo_scenario: str | None = None
    current_spec_version: int = 0
    current_snapshot: str = ""
    code_accepted: bool = False
    deployed_to_production: bool = False
    pending_approval_count: int = 0
    work_order_counts: dict[str, int] = Field(default_factory=dict)
    active_roles: list[str] = Field(default_factory=list)
    current_step: int = 1
    created_at: str = ""
    updated_at: str = ""


class Delivery(StrictModel):
    status: Literal["running", "failed", "completed"]
    stage: str
    summary: str
    commit: str | None = None
    retryable: bool = False


class QueuedTurn(StrictModel):
    """Only ordinary plain text is eligible for durable delivery."""
    queued_id: str = Field(pattern=r'^[A-Za-z0-9_-]{16,96}$')
    mode: Literal['chat', 'plan', 'assistant']
    text: str = Field(min_length=1, max_length=32000)
    consultants: Consultants | None = Field(default=None, exclude_if=lambda value: value is None)
    paused: bool = False


class HistoryWindow(StrictModel):
    """Offsets count rows before each contiguous tail. Older milestones may also be present."""

    limit: int = Field(ge=1, le=200)
    message_offset: int = Field(default=0, ge=0)
    event_offset: int = Field(default=0, ge=0)


class RedispatchOffer(StrictModel):
    """A preview bound to a failed batch. No grant exists until a new confirmation."""

    key: str
    writer_model: str
    qa_model: str
    reviewer_model: str
    criteria_count: int


class VerificationResume(StrictModel):
    """An interrupted read-only verification on a specific submitted candidate."""

    key: str
    reason: Literal["launch", "report"] = Field(default="launch", exclude_if=lambda v: v == "launch")
    changed_files: int
    passed_checks: int
    criteria_count: int


class VerificationPreparation(StrictModel):
    """Display-only acknowledgement of the submitted resume, never a grant or another offer."""

    order_id: str
    attempt_id: str
    spec_version: int
    snapshot: str
    after_seq: int
    created_at: str = Field(default_factory=utc_now_iso)


class ProjectDetailResponse(StrictModel):
    # Loaded from the same transaction as the event trail, never accepted from an API request.
    _previous_verification_review: ReviewReport | None = PrivateAttr(default=None)
    history: HistoryWindow | None = Field(default=None, exclude_if=lambda value: value is None)
    created_at: str = ""
    pending_turns: list[QueuedTurn] = Field(default_factory=list)
    plan_warnings: list[str] = Field(default_factory=list)
    dispatch_issue: str = Field(default='', exclude_if=lambda v: not v)
    redispatch: RedispatchOffer | None = Field(default=None, exclude_if=lambda v: v is None)
    candidate_changed: bool = False
    memory_counts: dict[str, int] = Field(default_factory=dict)
    help_exchanges: list[HelpExchange] = Field(default_factory=list)
    answer_orders: list[WorkOrder] = Field(default_factory=list)
    grants: list[TaskGrant] = Field(default_factory=list)
    auto_delivery_enabled: bool = False
    delivery_ready: bool = False
    delivery: Delivery | None = None
    workspace_busy: bool = False
    extra_rework_order_ids: list[str] = Field(default_factory=list)
    current_order_ids: list[str] = Field(default_factory=list)
    executing: bool = False
    discussing: bool = False
    resume_available: bool = False
    verification_resume: VerificationResume | None = Field(default=None, exclude_if=lambda v: v is None)
    verification_preparation: VerificationPreparation | None = Field(default=None, exclude_if=lambda v: v is None)
    workflow: Workflow = Field(default_factory=Workflow)
    title: str = ""
    session_state: SessionState = "active"
    harness_config: ProjectHarnessConfig = Field(default_factory=ProjectHarnessConfig)
    workspace_path: str = ""
    latest_changeset: ChangeSet | None = None
    baseline_runs: list[BaselineRun] = Field(default_factory=list)
    view: ProjectSnapshotView
    mode: Literal["live", "demo"] = "live"
    demo_scenario: str | None = None
    brief: RequirementBrief | None = None
    specs: list[UnifiedSpec] = Field(default_factory=list)
    proposals: list[Proposal] = Field(default_factory=list)
    spec_reviews: dict[str, list[SpecReview]] = Field(default_factory=dict)
    deliverables: list[Deliverable] = Field(default_factory=list)
    evidence: list[VerificationEvidence] = Field(default_factory=list)
    approval_requests: list[ApprovalRequest] = Field(default_factory=list)
    approval_decisions: list[ApprovalDecision] = Field(default_factory=list)
    external_operations: list[ExternalOperationRecord] = Field(default_factory=list)
    events: list[ProjectEvent] = Field(default_factory=list)
    messages: list[ConversationMessage] = Field(default_factory=list)
    running: bool = False
    current_step: int = 1
    awaiting_input: dict[str, Any] | None = None
