"""Cross-module interfaces, tool schemas, and domain exceptions (Contract-First)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol, TypeVar

from pydantic import BaseModel

from pm_orchestrator.models import (
    ApprovalDecision,
    ApprovalRequest,
    BaselineRun,
    ChangeSet,
    CommandExecutionRecord,
    Deliverable,
    DiffRoutingFinding,
    ExternalOperationRecord,
    ExternalOpStatus,
    HelpExchange,
    IncrementalPlan,
    Phase,
    ProjectEvent,
    ProjectSnapshotView,
    Proposal,
    RequirementBrief,
    ReviewReport,
    RoleAssignment,
    RoleManifest,
    SpecReview,
    TaskGrant,
    UnifiedSpec,
    Workflow,
    VerificationEvidence,
    WorkOrder,
)

TModel = TypeVar("TModel", bound=BaseModel)


class OrchestratorError(Exception):
    """Base error for PM Orchestrator."""


class WorkspaceChangedError(OrchestratorError):
    """The approved snapshot no longer matches the workspace."""


class CommandExecutionError(OrchestratorError):
    """An isolated process could not run to completion. There is no exit receipt."""


class InvalidQAReport(OrchestratorError):
    """The read-only verifier completed, but no validated report was received."""

    reason = "QA 报告两次未通过格式校验，未生成验收证据。开发改动已保留。"

    def __init__(self, diagnostic: str):
        self.diagnostic = diagnostic
        super().__init__(self.reason)


class ProjectNotFoundError(OrchestratorError):
    """No project with this identifier exists in the store."""


class PolicyViolationError(OrchestratorError):
    """Raised when a role attempts an unauthorized tool, scope, or environment action."""


class QAReportOperationDenied(InvalidQAReport, PolicyViolationError):
    """A correction contained an operation. The entire reply was rejected before dispatch."""

    reason = "重报 QA 结果时不能申请新操作或命令"

    def __init__(self):
        super().__init__("operation_requested")


class CandidateChangedError(PolicyViolationError):
    """A check modified the isolated candidate it was supposed to verify."""


class ApprovalRequiredError(OrchestratorError):
    """Raised when a high-risk operation requires explicit human approval before proceeding."""

    def __init__(self, approval_request: ApprovalRequest, message: str | None = None) -> None:
        self.approval_request = approval_request
        super().__init__(
            message
            or f"Approval required ({approval_request.approval_id}) for operation '{approval_request.operation}'"
        )


@dataclass(slots=True)
class ToolCallRequest:
    id: str
    name: str
    arguments: dict[str, Any]
    # Opaque provider metadata for the next Chat Completions request only.
    thought_signature: str | None = field(default=None, repr=False)


@dataclass(slots=True)
class LLMChatResponse:
    content: str = ""
    tool_calls: list[ToolCallRequest] = field(default_factory=list)
    model: str = ""
    usage: dict[str, int] = field(default_factory=dict)


class LLMClientProtocol(Protocol):
    """Protocol implemented by OpenAI official & OpenAI-compatible clients (and test fakes)."""

    def complete_json(
        self,
        messages: list[dict[str, Any]],
        schema: type[TModel],
        *,
        model: str | None = None,
        temperature: float = 0.2,
    ) -> TModel:
        """Generate a response strictly validated against a Pydantic schema."""
        ...

    def chat_with_tools(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        *,
        model: str | None = None,
        temperature: float = 0.2,
    ) -> LLMChatResponse:
        """Run a single chat completion turn supporting OpenAI tool calling."""
        ...


class PolicyEngineProtocol(Protocol):
    """Project-level policy engine that cannot be weakened by role plugins."""

    def require_task_grants(self) -> None:
        ...

    def issue(self, order: WorkOrder) -> TaskGrant:
        ...

    def check_grant(self, order: WorkOrder, tool: str | None = None) -> None:
        ...

    def rebase_grant(self, order: WorkOrder, snapshot: str) -> None:
        ...

    def revoke(self, order: WorkOrder, reason: str) -> TaskGrant | None:
        ...

    def is_sensitive_command(self, operation: str, target_environment: str = 'isolated') -> bool:
        ...

    def resolve_effective_tools(
        self,
        role: RoleManifest,
        phase: Phase,
        work_order: WorkOrder | None = None,
        environment: str = "isolated",
    ) -> list[str]:
        """Compute effective tools as intersection of role cap, work order scope, and environment policy."""
        ...

    def check_operation(
        self,
        *,
        project_id: str,
        work_order: WorkOrder,
        role: RoleManifest,
        tool_name: str,
        operation: str,
        target_environment: str,
        artifact_version: str,
        diff_summary: str = "",
        impact: str = "",
        rollback_plan: str = "",
        approvals: list[ApprovalDecision] | None = None,
        approval_requests: list[ApprovalRequest] | None = None,
    ) -> None:
        """Raise PolicyViolationError if forbidden, or ApprovalRequiredError if human approval is needed."""
        ...

    def audit_diff_for_routing(
        self,
        *,
        changed_files: list[str],
        write_scope: list[str],
        shared_file_owners: dict[str, str],
        instance_id: str,
        contract_paths: list[str] | None = None,
    ) -> DiffRoutingFinding:
        """Second-pass routing check against actual changed files."""
        ...


class WorkspaceManagerProtocol(Protocol):
    """Controlled workspace access enforcing write scopes and isolated command execution."""

    @property
    def root_path(self) -> str:
        ...

    def compute_snapshot(self) -> str:
        """Compute deterministic content digest for workspace source files (excluding .pm-agent/.git)."""
        ...

    def list_files(self, glob_pattern: str = "**/*") -> list[str]:
        ...

    def read_file(self, relative_path: str, *, start_line: int | None = None, end_line: int | None = None) -> str:
        ...

    def write_file(
        self,
        relative_path: str,
        content: str,
        *,
        write_scope: list[str],
        shared_file_owners: dict[str, str] | None = None,
        instance_id: str | None = None,
    ) -> str:
        """Write a file strictly within write_scope and shared_file_owners constraints."""
        ...

    def diff_since_snapshot(self, base_files: dict[str, str]) -> list[str]:
        """Return list of relative file paths added, modified, or deleted since base_files."""
        ...

    def capture_file_hashes(self) -> dict[str, str]:
        """Capture relative_path -> sha256 map for change auditing."""
        ...

    def run_command(
        self,
        command: str,
        *,
        project_id: str,
        work_order: WorkOrder,
        role: RoleManifest,
        policy: PolicyEngineProtocol,
        target_environment: str = "isolated",
        artifact_version: str = "",
        timeout_seconds: int | None = None,
        approvals: list[ApprovalDecision] | None = None,
        approval_requests: list[ApprovalRequest] | None = None,
    ) -> CommandExecutionRecord:
        """Run an isolated, policy-checked command. Default to 30s or 180s for offline browser pytest."""
        ...


class StateStoreProtocol(Protocol):
    """Single-writer SQLite persistence store owned exclusively by the orchestrator."""

    def create_project(self, project_id: str, user_request: str, initial_snapshot: str) -> None:
        ...

    def update_project_status(
        self,
        project_id: str,
        *,
        status: str | None = None,
        current_snapshot: str | None = None,
        code_accepted: bool | None = None,
        deployed_to_production: bool | None = None,
    ) -> None:
        ...

    def get_project_view(self, project_id: str) -> ProjectSnapshotView:
        ...

    def workflow(self, pid: str) -> Workflow:
        ...

    def save_brief(self, brief: RequirementBrief) -> None:
        ...

    def get_brief(self, project_id: str) -> RequirementBrief | None:
        ...

    def save_proposal(self, project_id: str, proposal: Proposal) -> None:
        ...

    def list_proposals(self, project_id: str, round_number: int | None = None) -> list[Proposal]:
        ...

    def save_spec(self, spec: UnifiedSpec) -> None:
        ...

    def get_latest_spec(self, project_id: str) -> UnifiedSpec | None:
        ...

    def save_spec_review(self, project_id: str, review: SpecReview) -> None:
        ...

    def list_spec_reviews(self, project_id: str, spec_version: int) -> list[SpecReview]:
        ...

    def save_grant(self, grant: TaskGrant) -> None:
        ...

    def list_grants(self, project_id: str) -> list[TaskGrant]:
        ...

    def save_work_order(self, order: WorkOrder) -> None:
        ...

    def get_work_order(self, order_id: str) -> WorkOrder | None:
        ...

    def list_work_orders(self, project_id: str) -> list[WorkOrder]:
        ...

    def save_help_exchange(self, exchange: HelpExchange, *orders: WorkOrder) -> None:
        ...

    def list_help_exchanges(self, project_id: str) -> list[HelpExchange]:
        ...

    def save_deliverable(self, project_id: str, deliverable: Deliverable) -> None:
        ...

    def list_deliverables(self, project_id: str, order_id: str | None = None) -> list[Deliverable]:
        ...

    def save_evidence(self, evidence: VerificationEvidence) -> None:
        ...

    def list_evidence(
        self,
        project_id: str,
        *,
        only_fresh: bool = False,
        snapshot_hash: str | None = None,
    ) -> list[VerificationEvidence]:
        ...

    def invalidate_evidence_for_snapshot(
        self,
        project_id: str,
        new_snapshot_hash: str,
        affected_criteria_ids: list[str] | None = None,
    ) -> int:
        """Mark prior evidence not matching new_snapshot_hash as stale and return count."""
        ...

    def save_review_report(self, report: ReviewReport) -> None:
        ...

    def get_latest_review(self, project_id: str) -> ReviewReport | None:
        ...

    def save_approval_request(self, request: ApprovalRequest) -> None:
        ...

    def list_approval_requests(self, project_id: str) -> list[ApprovalRequest]:
        ...

    def save_approval_decision(self, project_id: str, decision: ApprovalDecision) -> None:
        ...

    def list_approval_decisions(self, project_id: str) -> list[ApprovalDecision]:
        ...

    def save_external_operation(self, record: ExternalOperationRecord) -> None:
        ...

    def update_external_operation_status(
        self,
        op_id: str,
        status: ExternalOpStatus,
        external_ref: str = "",
    ) -> None:
        ...

    def list_external_operations(self, project_id: str) -> list[ExternalOperationRecord]:
        ...

    def append_event(self, event: ProjectEvent) -> ProjectEvent:
        ...

    def list_events(self, project_id: str) -> list[ProjectEvent]:
        ...


class AgentRunnerProtocol(Protocol):
    """Phase-aware agent runner bridging roles, LLM client, policy engine, and workspace."""

    def run_pm_intake(
        self,
        *,
        project_id: str,
        user_request: str,
        available_roles: list[RoleManifest],
        workspace_files: list[str],
    ) -> RequirementBrief:
        ...

    def run_member_proposal(
        self,
        *,
        brief: RequirementBrief,
        assignment: RoleAssignment,
        role: RoleManifest,
        round_number: int,
        prior_notes: list[str] | None = None,
    ) -> Proposal:
        ...

    def run_pm_synthesize_spec(
        self,
        *,
        brief: RequirementBrief,
        proposals: list[Proposal],
        prior_spec: UnifiedSpec | None = None,
        prior_reviews: list[SpecReview] | None = None,
        version: int = 1,
    ) -> UnifiedSpec:
        ...

    def run_member_spec_review(
        self,
        *,
        spec: UnifiedSpec,
        assignment: RoleAssignment,
        role: RoleManifest,
        round_number: int,
    ) -> SpecReview:
        ...

    def run_member_execution(
        self,
        *,
        spec: UnifiedSpec,
        work_order: WorkOrder,
        role: RoleManifest,
        approvals: list[ApprovalDecision] | None = None,
        approval_requests: list[ApprovalRequest] | None = None,
        latest_baseline: BaselineRun | None = None,
    ) -> tuple[Deliverable, list[VerificationEvidence]]:
        ...

    def run_pm_review(
        self,
        *,
        brief: RequirementBrief,
        spec: UnifiedSpec,
        work_orders: list[WorkOrder],
        deliverables: list[Deliverable],
        evidence: list[VerificationEvidence],
        diff_findings: dict[str, DiffRoutingFinding],
        current_snapshot: str,
        changeset: ChangeSet | None = None,
        base_files: dict[str, str] | None = None,
        latest_baseline: BaselineRun | None = None,
    ) -> ReviewReport:
        ...

    def run_pm_incremental_analysis(
        self,
        *,
        brief: RequirementBrief,
        spec: UnifiedSpec,
        feedback: str,
        available_roles: list[RoleManifest],
        workspace_files: list[str],
    ) -> IncrementalPlan:
        ...
