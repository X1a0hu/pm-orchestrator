import type { FeatureSettings, ProjectDetailResponse, WorkOrder, WorkOrderStatus } from "../types/api";
import { memberLabel, roleLabel, statusLabel } from "./format";
import { baselineRecheck, currentOrders, executionProgress, redispatchPlan, verificationResume } from "./progress";

export type TicketStatus = WorkOrderStatus | "verifying" | "ready" | "redispatch";

// Prioritize active work without reordering rows as status updates arrive.
const priority: TicketStatus[] = ["verifying", "in_progress", "ready", "redispatch", "rework", "blocked", "pending", "awaiting_review", "accepted"];

export function ticketLabel(status: string) {
  if (status === "redispatch") return "上次受阻";
  return status === "verifying" ? "验收中" : status === "ready" ? "待验收" : statusLabel(status);
}

export function ticketStatus(order: WorkOrder, recovery?: "verification" | "redispatch"): TicketStatus {
  if (order.status === "blocked") {
    if (recovery === "verification" && order.role_id === "qa") return "ready";
    if (recovery === "redispatch") return "redispatch";
  }
  return order.phase === "verification" && order.status === "in_progress" ? "verifying" : order.status;
}

// The saved order remains blocked until PM has checked the candidate. All
// current-session views share its display status, without changing the log.
export function ticketContext(detail: ProjectDetailResponse | null, features?: FeatureSettings) {
  const current = detail?.view.work_orders?.length ? currentOrders(detail) : [];
  const resume = verificationResume(detail, features);
  const ready = resume && current.find(order => order.role_id === "qa" && order.status === "blocked");
  const comparing = baselineRecheck(detail);
  const retry = redispatchPlan(detail, features);
  const status = (order: WorkOrder) => ticketStatus(order,
    order === ready || order === comparing?.qa ? "verification" : retry && current.includes(order) ? "redispatch" : undefined);
  const progress = detail?.executing && detail.view.status === "execution" && !detail.candidate_changed &&
    !detail.view.pending_approvals?.length && current.some(o => o.status === "in_progress" && o.phase === "verification")
    ? executionProgress(detail) : null;
  const liveLabel = comparing ? "基线复测中" :
    progress?.verifying && !progress.blocked ? progress.resubmitting ? "正在重新生成报告" : "独立验收中" : "";
  const label = ready ? "可继续验收" : retry ? "重新派工待确认" : liveLabel;
  return {current, ready, resume, comparing, retry, status, liveLabel, label, resubmitting: !!progress?.resubmitting};
}

function searchOrder(order: WorkOrder, query: string, detail: ProjectDetailResponse) {
  const includes = (value: string) => value?.toLowerCase().includes(query);
  const member = [memberLabel(order.role_id, order.instance_id), roleLabel(order.role_id), order.instance_id, order.role_id].find(includes);
  if (member) return {label: "成员", text: member};
  if (includes(order.order_id)) return {label: "编号", text: order.order_id};
  const writable = order.write_scope.find(includes);
  if (writable) return {label: "写入", text: writable};
  const readable = order.read_scope?.find(includes);
  if (readable) return {label: "读取", text: readable};
  const spec = detail.specs.find(item => item.version === order.spec_version);
  const id = order.criteria_ids.find(includes);
  if (id) return {label: "验收", text: id};
  const criterion = spec?.acceptance_criteria.find(c => order.criteria_ids.includes(c.id) && includes(c.description));
  if (criterion) return {label: criterion.id, text: criterion.description};
  const task = [order.title, order.goal].find(includes);
  if (task) return {label: "任务", text: task};
}

interface OrderFilters {
  showHistory?: boolean;
  query?: string;
  statusFilter?: string;
  selectedId?: string;
  features?: FeatureSettings;
}

export function workOrderList(detail: ProjectDetailResponse | null, filters: OrderFilters) {
  const {showHistory, query, statusFilter = "all", selectedId, features} = filters;
  const {current, ready, retry, status, liveLabel} = ticketContext(detail, features);
  const ids = new Set(current.map(o => o.order_id));
  const history = (detail?.view.work_orders ?? []).filter(o => !ids.has(o.order_id)).reverse();
  const historical = !!showHistory && history.length > 0;
  const scope = historical ? history : current;
  const term = query?.trim().toLowerCase();
  const results = scope.map(order => ({
    order, status: status(order),
    match: term && detail ? searchOrder(order, term, detail) : undefined,
  })).filter(item => !term || item.match);
  const options = priority.map(status => ({status, count: results.filter(item => item.status === status).length}))
    .filter(option => option.count || option.status === statusFilter);
  const visible = statusFilter === "all" ? results : results.filter(item => item.status === statusFilter);
  const active = visible.find(item => item.order.order_id === selectedId) ?? (historical ? visible[0] :
    priority.map(status => visible.find(item => item.status === status)).find(Boolean) ?? visible[0]);
  const canResume = detail?.mode === "live" && detail.session_state === "active" && detail.resume_available &&
    !detail.verification_resume && !detail.running && !detail.executing && !detail.workspace_busy && !detail.candidate_changed &&
    !detail.queueSyncing && !detail.pending_turns?.length && detail.delivery?.status !== "running" &&
    !["waiting_approval", "reconciling_operation"].includes(detail.view.status);
  const next = ready ? "继续验收" : retry ? "确认派工" :
    detail?.view.pending_approvals.length ? "查看审批" : canResume ? "继续任务" : "";
  return {current, history, historical, scope, results, visible, active, options, next, liveLabel};
}
