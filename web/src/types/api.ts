export type Phase =
  | "intake"
  | "planning"
  | "execution"
  | "verification"
  | "review"
  | "release";

export type SpecStatus = "drafting" | "reviewing" | "locked" | "blocked";

export type WorkOrderStatus =
  | "pending"
  | "in_progress"
  | "awaiting_review"
  | "rework"
  | "blocked"
  | "accepted";

export type ReviewDecision = "approve" | "object";
export type AuditVerdict = "accepted" | "changes_requested" | "blocked";
export type ApprovalStatus = "pending" | "approved" | "rejected" | "expired";
export type ExternalOpStatus =
  | "pending_dispatch"
  | "dispatched_unknown"
  | "confirmed_succeeded"
  | "confirmed_failed"
  | "rolled_back";

export interface RoleManifest {
  schema_version: string;
  id: string;
  name: string;
  entrypoint: string;
  responsibilities: string[];
  capabilities: string[];
  activate_when: string[];
  phases: Phase[];
  requested_tools_by_phase: Record<string, string[]>;
  default_write_scope: string[];
  outputs: string[];
  recommended_model: string | null;
  cost_preference: string | null;
}

export interface AcceptanceCriterion {
  id: string;
  description: string;
  verifiable_by: string;
  mandatory: boolean;
}

export interface RoleAssignment {
  instance_id: string;
  role_id: string;
  deliverable_owner_for: string[];
  review_focus: string[];
  write_scope: string[];
  rationale: string;
}

export interface RequirementBrief {
  project_id: string;
  user_request: string;
  summary: string;
  acceptance_criteria: AcceptanceCriterion[];
  assumptions: string[];
  open_questions: string[];
  risk_signals: string[];
  selected_members: RoleAssignment[];
}

export interface ContractExample {
  name: string;
  kind: "normal" | "error";
  request_or_input: Record<string, unknown>;
  expected_output: Record<string, unknown>;
  notes: string;
}

export interface InterfaceContract {
  contract_id: string;
  title: string;
  provider_instance_id: string;
  consumer_instance_ids: string[];
  spec_summary: string;
  examples: ContractExample[];
}

export interface SpecClause {
  clause_id: string;
  title: string;
  owner_instance_id: string;
  required_reviewers: string[];
  details: string;
  related_criteria_ids: string[];
}

export interface Proposal {
  instance_id: string;
  role_id: string;
  round_number: number;
  design_summary: string;
  proposed_contracts: InterfaceContract[];
  dependencies_needed: string[];
  risks_and_questions: string[];
  suggested_write_scope: string[];
}

export interface ClauseFeedback {
  clause_id: string;
  decision: ReviewDecision;
  basis_or_conflict: string;
  consequence: string;
  resolution_condition: string;
}

export interface SpecReview {
  reviewer_instance_id: string;
  role_id: string;
  spec_version: number;
  round_number: number;
  clause_feedbacks: ClauseFeedback[];
}

export interface UnifiedSpec {
  project_id: string;
  version: number;
  status: SpecStatus;
  summary: string;
  clauses: SpecClause[];
  contracts: InterfaceContract[];
  shared_file_owners: Record<string, string>;
  acceptance_criteria: AcceptanceCriterion[];
  revision_reason: string;
  blocked_reason: string;
  user_decisions_needed: string[];
}

export interface WorkOrder {
  order_id: string;
  project_id: string;
  instance_id: string;
  role_id: string;
  title: string;
  goal: string;
  spec_version: number;
  base_snapshot: string;
  write_scope: string[];
  allowed_tools: string[];
  contract_ids: string[];
  criteria_ids: string[];
  dependencies: string[];
  status: WorkOrderStatus;
  rework_count: number;
  max_reworks: number;
  rework_feedback: string[];
  blocked_reason: string;
}

export interface HelpRequest {
  request_id: string;
  from_instance_id: string;
  work_order_id: string;
  discovered_dependency: string;
  needed_capability: string;
  suggested_role_id: string | null;
  blocks_current_order: boolean;
}

export interface ApprovalRequest {
  approval_id: string;
  project_id: string;
  work_order_id: string;
  requested_by: string;
  operation: string;
  target_environment: string;
  artifact_version: string;
  diff_summary: string;
  impact: string;
  rollback_plan: string;
  status: ApprovalStatus;
  created_at: string;
  expires_at: string;
}

export interface ApprovalDecision {
  approval_id: string;
  approved: boolean;
  approver: string;
  operation: string;
  artifact_version: string;
  reason: string;
  decided_at: string;
}

export interface CommandExecutionRecord {
  command: string;
  exit_code: number;
  stdout_excerpt: string;
  stderr_excerpt: string;
  environment: string;
}

export interface VerificationEvidence {
  evidence_id: string;
  project_id: string;
  produced_by: string;
  role_id: string;
  snapshot_hash: string;
  artifact_version: string;
  criteria_ids: string[];
  passed: boolean;
  summary: string;
  test_cases: string[];
  commands: CommandExecutionRecord[];
  expected_vs_actual: string;
  stale: boolean;
  created_at: string;
}

export interface Deliverable {
  order_id: string;
  instance_id: string;
  role_id: string;
  spec_version: number;
  base_snapshot: string;
  result_snapshot: string;
  changed_files: string[];
  summary: string;
  criteria_claimed: string[];
  self_check_commands: CommandExecutionRecord[];
  help_requests: HelpRequest[];
  unresolved_issues: string[];
}

export interface CriterionStatus {
  criterion_id: string;
  status: "verified" | "failed" | "unverified";
  evidence_ids: string[];
  notes: string;
}

export interface ReworkInstruction {
  order_id: string;
  instance_id: string;
  reason: string;
  required_changes: string[];
  evidence_ids: string[];
}

export interface ReviewReport {
  review_id: string;
  project_id: string;
  spec_version: number;
  snapshot_hash: string;
  verdict: AuditVerdict;
  summary: string;
  criteria_statuses: CriterionStatus[];
  rework_instructions: ReworkInstruction[];
  blocking_reasons: string[];
  code_accepted: boolean;
  deployed_to_production: boolean;
}

export interface ExternalOperationRecord {
  op_id: string;
  project_id: string;
  work_order_id: string;
  approval_id: string;
  operation: string;
  target_environment: string;
  artifact_version: string;
  status: ExternalOpStatus;
  external_ref: string;
  updated_at: string;
}

export interface ProjectEvent {
  seq: number;
  project_id: string;
  event_type: string;
  actor: string;
  payload: Record<string, unknown>;
  created_at: string;
}

export interface ConversationMessage {
  message_id: string;
  project_id: string;
  role: "user" | "pm" | "member" | "system";
  actor: string;
  kind:
    | "request"
    | "question"
    | "answer"
    | "decision_needed"
    | "approval_request"
    | "approval_decision"
    | "spec_update"
    | "review_summary"
    | "iteration"
    | "status"
    | "error";
  content: string;
  metadata: Record<string, unknown>;
  created_at: string;
}

export interface ProjectSnapshotView {
  project_id: string;
  user_request: string;
  status: string;
  current_spec_version: number;
  current_snapshot: string;
  code_accepted: boolean;
  deployed_to_production: boolean;
  pending_approvals: ApprovalRequest[];
  work_orders: WorkOrder[];
  latest_review: ReviewReport | null;
}

export interface ProjectSummary {
  project_id: string;
  user_request: string;
  status: string;
  mode: "live" | "demo";
  demo_scenario: string | null;
  current_spec_version: number;
  current_snapshot: string;
  code_accepted: boolean;
  deployed_to_production: boolean;
  pending_approval_count: number;
  work_order_counts: Record<string, number>;
  active_roles: string[];
  current_step: number;
  created_at: string;
  updated_at: string;
}

export interface AwaitingInput {
  type: "clarification" | "spec_decision" | "approval";
  questions?: string[];
  blocked_reason?: string;
  approval_ids?: string[];
}

export interface ProjectDetailResponse {
  view: ProjectSnapshotView;
  mode: "live" | "demo";
  demo_scenario: string | null;
  brief: RequirementBrief | null;
  specs: UnifiedSpec[];
  proposals: Proposal[];
  spec_reviews: Record<string, SpecReview[]>;
  deliverables: Deliverable[];
  evidence: VerificationEvidence[];
  approval_requests: ApprovalRequest[];
  approval_decisions: ApprovalDecision[];
  external_operations: ExternalOperationRecord[];
  events: ProjectEvent[];
  messages: ConversationMessage[];
  running: boolean;
  current_step: number;
  awaiting_input: AwaitingInput | null;
}

export interface DemoScenarioMeta {
  id: string;
  title: string;
  request: string;
  description: string;
  supports_interactive: boolean;
}

export interface ConfigResponse {
  workspace: string;
  llm: {
    configured: boolean;
    provider_mode: "openai_official" | "openai_compatible" | "unconfigured";
    base_url: string | null;
    model: string;
  };
  demo_scenarios: DemoScenarioMeta[];
}

export interface CreateProjectPayload {
  user_request?: string;
  project_id?: string | null;
  mode: "demo" | "live";
  demo_scenario?: string | null;
  interactive?: boolean;
  sync?: boolean;
}
