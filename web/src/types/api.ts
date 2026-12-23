export interface AuthStatusResponse {
  auth_required: boolean;
  authenticated: boolean;
}

export type ChangeIntent = "auto" | "greenfield" | "modify" | "refactor";

export interface PreservationContract {
  preserved_interfaces: string[];
  preserved_behaviors: string[];
  allowed_changes: string[];
  baseline_checks: string[];
  regression_checks: string[];
}

export interface BaselineRun {
  run_id: string;
  project_id: string;
  spec_version: number;
  snapshot_hash: string;
  commands: CommandExecutionRecord[];
  passed: boolean;
  summary: string;
  created_at: string;
}

export interface FilePatch {
  path: string;
  change_type: "added" | "modified" | "deleted";
  before_sha256: string | null;
  after_sha256: string | null;
  unified_diff: string;
  truncated: boolean;
}

export interface ChangeSet {
  base_snapshot: string;
  result_snapshot: string;
  patches: FilePatch[];
  truncated: boolean;
}

export interface WorkspaceBrowseEntry {
  name: string;
  path: string;
  is_git_repo: boolean;
  has_pm_state: boolean;
}

export interface WorkspaceBrowseResponse {
  current_path: string;
  parent_path: string | null;
  is_git_repo: boolean;
  has_pm_state: boolean;
  recent_workspaces: string[];
  entries: WorkspaceBrowseEntry[];
}

export interface WorkspaceSession {
  project_id: string;
  created_at: string;
  title: string;
}

export interface WorkspaceEntry {
  path: string;
  session_count: number | null;
  sessions?: WorkspaceSession[];
}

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

export type RoutingTier = "fast" | "balanced" | "deep";

export interface TaskRouting {
  routing_tier?: RoutingTier | null;
  routing_reason?: string;
  task_guidance?: string;
}

export interface RoleAssignment extends TaskRouting {
  read_only?: boolean;
  read_scope?: string[] | null;
  allowed_tools?: string[] | null;
  allowed_commands?: string[] | null;
  allowed_environments?: string[] | null;
  instance_id: string;
  role_id: string;
  deliverable_owner_for: string[];
  review_focus: string[];
  write_scope: string[];
  rationale: string;
}

export interface RequirementBrief {
  change_intent: ChangeIntent;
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
  iteration?: number;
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
  preservation_contract: PreservationContract | null;
  project_id: string;
  version: number;
  status: SpecStatus;
  summary: string;
  clauses: SpecClause[];
  contracts: InterfaceContract[];
  contract_paths?: string[];
  shared_file_owners: Record<string, string>;
  acceptance_criteria: AcceptanceCriterion[];
  revision_reason: string;
  blocked_reason: string;
  user_decisions_needed: string[];
}

export interface TaskGrant {
  attempt_id: string;
  order_id: string;
  instance_id: string;
  role_id: string;
  phase: string;
  spec_version: number;
  base_snapshot: string;
  issued_snapshot?: string;
  read_scope: string[] | null;
  write_scope: string[];
  allowed_tools: string[];
  allowed_commands: string[] | null;
  allowed_environments: string[] | null;
  network_enabled: false;
  issued_at: string;
  expires_at: string;
  revoked_at: string;
  reason: string;
}

export interface WorkOrder extends TaskRouting {
  read_scope?: string[] | null;
  allowed_commands?: string[] | null;
  allowed_environments?: string[] | null;
  attempt_id?: string;
  answer_for?: string;
  phase?: string | null;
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

export interface HelpReply {
  request_id: string;
  work_order_id: string;
  answer: string;
  resolved: boolean;
}

export interface HelpExchange {
  project_id: string;
  spec_version: number;
  request: HelpRequest;
  criteria_ids: string[];
  source_attempt_id: string;
  target_order_id: string;
  target_instance_id: string;
  target_attempt_id: string;
  answer_order_id: string;
  consumed_by_attempt_id: string;
  verification: boolean;
  status: "routed" | "received" | "replied" | "resolved" | "blocked";
  answer: string;
  evidence_ids: string[];
  snapshot_hash: string;
  reason: string;
  created_at: string;
  updated_at: string;
}

export interface ApprovalRequest {
  requires_principal?: boolean;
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
  criteria_ids?: string[];
  verification_eligible?: boolean;
  sandboxed?: boolean;
  snapshot_hash?: string;
  attempt_id?: string;
  command: string;
  exit_code: number;
  stdout_excerpt: string;
  stderr_excerpt: string;
  environment: string;
}

export interface ModelIdentity {
  backend: HarnessBackend;
  model: string;
  requested_model: string;
  observed_models: string[];
  source: "runtime" | "binding" | "unknown";
}

export interface VerificationEvidence {
  inconclusive?: boolean;
  attempt_id?: string;
  order_id?: string;
  spec_version?: number;
  model_identity?: ModelIdentity | null;
  check_kind: "static_inspection" | "command_verification";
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
  attempt_id?: string;
  help_replies?: HelpReply[];
  model_identity?: ModelIdentity | null;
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
  assurance?: "none" | "self_check" | "independent" | "manual";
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
  reviewed_attempts?: Record<string, string>;
  execution_complete?: boolean;
  author_models?: string[];
  model_identity?: ModelIdentity | null;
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
    | "plan" | "chat" | "confirmation"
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

export type HarnessBackend = "codex" | "antigravity" | "custom_api";

type ConcurrencyLimits = Record<HarnessBackend | "global_limit", number>;
type ConcurrencyCounts = Record<HarnessBackend | "total" | "chat", number>;
export type ConcurrencySettings = ConcurrencyLimits & { adaptive: boolean };
export interface ConcurrencyResponse {
  settings: ConcurrencySettings;
  status: {
    active: ConcurrencyCounts;
    waiting: ConcurrencyCounts;
    effective: ConcurrencyLimits;
    pressure: "cpu" | "memory" | null;
    reserved_chat: 0 | 1;
  };
}
export type ReasoningEffort = "none" | "minimal" | "low" | "medium" | "high" | "xhigh" | "max" | "ultra";
export type ServiceTier = "default" | "priority";
export interface RoleHarnessBinding {
  backend: HarnessBackend;
  model?: string | null;
  effort?: ReasoningEffort | null;
  service_tier?: ServiceTier | null;
}
export interface ProjectHarnessConfig {
  max_consultants?: number;
  default_backend: HarnessBackend;
  default_model?: string | null;
  default_effort?: ReasoningEffort | null;
  default_service_tier?: ServiceTier | null;
  role_bindings: Record<string, RoleHarnessBinding>;
  tier_bindings?: Partial<Record<RoutingTier, RoleHarnessBinding>>;
}
export interface HarnessStatus {
  default_effort?: ReasoningEffort | null;
  default_service_tier?: ServiceTier | null;
  backend: HarnessBackend;
  display_name: string;
  available: boolean;
  authenticated: boolean;
  binary_path: string | null;
  version: string;
  default_model: string;
  detail: string;
}
export interface CustomAPIPreset {
  id: "deepseek" | "gemini" | "openrouter" | "siliconflow" | "openai" | "custom";
  display_name: string;
  base_url: string | null;
  default_model: string;
  suggested_models?: string[];
}
export interface CustomAPIConfigView {
  configured: boolean;
  stored_key: boolean;
  preset: CustomAPIPreset["id"];
  base_url: string | null;
  model: string;
  masked_api_key: string;
  timeout_seconds: number;
}
export interface HarnessesResponse {
  codex_effort_caps?: Record<string, ReasoningEffort>;
  defaults: ProjectHarnessConfig | null;
  web_login_enabled: boolean;
  harnesses: HarnessStatus[];
  custom_api: CustomAPIConfigView;
  presets: CustomAPIPreset[];
}
export interface HarnessLogin {
  state: "pending" | "success" | "failed" | "cancelled";
  flow_id?: string;
  url?: string;
  device_code?: string;
}
export type UpdateCustomAPIPayload = Partial<Omit<CustomAPIConfigView, "configured" | "stored_key" | "masked_api_key">> & {
  api_key?: string;
};

export type SessionAction = "rename" | "archive" | "trash" | "restore" | "purge" | "primary" | "unprimary";
export type SessionChange = (project: ProjectSummary, action: SessionAction, title?: string) => Promise<void>;

export type MemorySession = {projectId: string; workspace: string; created_at: string};
export type MemoryView = "todo" | "decision" | "history" | "sources" | "members";
export interface MemoryEntry {
  kind: "todo" | "decision";
  status: "open" | "in_progress" | "done" | "cancelled" | "proposed" | "confirmed" | "withdrawn";
  item_id: string;
  version: number;
  text: string;
  owner: string;
  dependencies: string[];
  target_revision: number | null;
  applies_to: string[];
  source_id: string;
  source_revision: number;
  evidence: string;
  updated_by: "user" | "pm" | "legacy";
  updated_at: string;
}
export type MemorySource = {source_id: string; actor: string; text: string; created_at: string; message_id: string};
export type MemoryHeader = {
  actor: string; updated_at: string | null; snapshot: string; spec_version: number | null; versions: number;
};
export type MemoryPage = {rows: (MemoryEntry | MemorySource | MemoryHeader)[]; has_more: boolean};
export type MemoryEdit = Partial<Omit<MemoryEntry, "status" | "updated_by" | "updated_at" | "source_revision">> & {
  kind: MemoryEntry["kind"];
  action: "add" | "update" | "start" | "complete" | "cancel" | "reopen" | "confirm" | "withdraw";
};

export interface ProjectSummary {
  is_primary?: boolean;
  has_plan?: boolean;
  running?: boolean;
  executing?: boolean;
  discussing?: boolean;
  title: string;
  session_state: "active" | "archived" | "trashed";
  harness_config: ProjectHarnessConfig;
  workspace_path: string;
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

export type DialogMode = "chat" | "plan" | "assistant";
export type Attachment = { name: string; mime: string; data: string };
// Omitted = PM decides, [] = PM only, names = exactly those advisors on this turn.
export type Consultation = {consultants?: string[]};
export type Turn = { text: string; attachments: Attachment[] } & (
  ({mode: DialogMode; auto_execute?: never} & Consultation) | {mode: "plan"; auto_execute: true; consultants?: never}
);
export interface DispatchPreview {
  proposal: Pick<RequirementBrief, "summary" | "change_intent" | "risk_signals" | "selected_members" | "acceptance_criteria">;
  routes: {instance_id: string; binding: RoleHarnessBinding; source: "instance" | "role" | "tier" | "default"}[];
  context_key: string;
  decision_refs: Record<string, number>;
}
export type DraftPlan = {
  revision: number; token: string; snapshot: string; content: string; write_scope: string[];
  dispatch_preview?: DispatchPreview | null;
};
export interface ExtraRework {
  review_id: string;
  snapshot_hash: string;
  order_ids: string[];
  attempts: number;
  note?: string;
}
export type QueuedTurn = Consultation & {queued_id: string; text: string; mode: DialogMode; paused: boolean};
export type QueueAction = {workspace: string; created_at: string; queued_id: string} & (
  ({queue_action: "add"; mode: DialogMode; text: string} & Consultation) | {queue_action: "send"; automatic: boolean} |
  {queue_action: "cancel" | "pause"}
);
export type DialogAction = Turn | QueueAction | { plan: DraftPlan; rework_limit?: number; redispatch_key?: string } |
  { resume: true; extra_rework?: ExtraRework; verification_key?: string } | { deliver: true };

export interface Delivery {
  status: "running" | "failed" | "completed";
  stage: string;
  summary: string;
  commit?: string | null;
  retryable: boolean;
}

export type HistoryKind = "messages" | "events";

export type HistoryPage = {
  project_id: string;
  workspace: string;
  created_at: string;
  before_seq: number;
  offset: number;
} & ({kind: "messages"; rows: ConversationMessage[]} | {kind: "events"; rows: ProjectEvent[]});

export interface ProjectDetailResponse {
  /** Sequence numbers before the contiguous tails. Older board milestones may also be present. */
  history?: {limit: number; message_offset: number; event_offset: number};
  created_at: string;
  pending_turns?: QueuedTurn[];
  /** Local only. Wait for the reconciled queue and activity flags before dispatching the next turn. */
  queueSyncing?: boolean;
  candidate_changed?: boolean;
  plan_warnings?: string[];
  dispatch_issue?: string;
  redispatch?: {key: string; writer_model: string; qa_model: string; reviewer_model: string; criteria_count: number};
  grants?: TaskGrant[];
  memory_counts?: Record<string, number>;
  help_exchanges?: HelpExchange[];
  answer_orders?: WorkOrder[];
  auto_delivery_enabled?: boolean;
  delivery_ready?: boolean;
  delivery?: Delivery | null;
  extra_rework_order_ids?: string[];
  current_order_ids?: string[];
  workflow: { mode: DialogMode | "execute"; plan: DraftPlan | null; consultants: string[]; follow_up: string };
  title: string;
  session_state: ProjectSummary["session_state"];
  harness_config: ProjectHarnessConfig;
  workspace_path: string;
  baseline_runs: BaselineRun[];
  latest_changeset: ChangeSet | null;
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
  executing: boolean;
  discussing: boolean;
  resume_available?: boolean;
  verification_resume?: {key: string; changed_files: number; passed_checks: number; criteria_count: number; reason?: "launch" | "report"};
  verification_preparation?: {
    order_id: string; attempt_id: string; spec_version: number; snapshot: string; after_seq: number; created_at: string;
  };
  workspace_busy?: boolean;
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

export interface FeatureSettings {
  devops_enabled: boolean;
  qa_enabled: boolean;
  security_enabled: boolean;
  docs_enabled: boolean;
  work_orders_enabled: boolean;
}

export interface FeaturesResponse {
  settings: FeatureSettings;
}

export interface ConfigResponse {
  primary_project_id?: string | null;
  primary_created_at?: string | null;
  auto_delivery_enabled?: boolean;
  custom_api: Omit<CustomAPIConfigView, "masked_api_key"> & { masked_api_key?: string };
  default_workspace: string;
  workspace_restore_failed?: boolean;
  recent_workspaces: string[];
  workspace: string;
  features?: FeatureSettings;
  llm: {
    configured: boolean;
    provider_mode: "openai_official" | "openai_compatible" | "unconfigured";
    base_url: string | null;
    model: string;
  };
  demo_scenarios: DemoScenarioMeta[];
}

export interface CreateProjectPayload extends Consultation {
  primary_workspace?: string;
  workflow?: DialogMode;
  auto_execute?: true;
  attachments?: Attachment[];
  harness_config?: ProjectHarnessConfig;
  workspace_path?: string;
  create_workspace_if_missing?: boolean;
  change_intent?: ChangeIntent;
  user_request?: string;
  project_id?: string | null;
  mode: "demo" | "live";
  demo_scenario?: string | null;
  interactive?: boolean;
  sync?: boolean;
}
