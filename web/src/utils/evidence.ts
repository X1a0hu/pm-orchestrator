import type { CriterionStatus, ProjectDetailResponse, VerificationEvidence, WorkOrder } from "../types/api";
import { currentOrders } from "./progress";
import { staleReview } from "./verification";

interface HostCheck {
  command: string;
  exit_code: number;
  sandboxed: boolean;
  verification_eligible: boolean;
}

function isCheck(value: unknown): value is HostCheck {
  const check = value as Partial<HostCheck> | null;
  return typeof check?.command === "string" && Number.isInteger(check.exit_code) &&
    typeof check.sandboxed === "boolean" && typeof check.verification_eligible === "boolean";
}

// A QA worker can fail after the host ran checks but before handing in its
// report. Keep those receipts out of independent verification counts.
function undeliveredChecks(detail: ProjectDetailResponse, orders: Map<string, WorkOrder>) {
  const delivered = new Set((detail.deliverables ?? []).map(d => JSON.stringify([d.order_id, d.attempt_id])));
  return (detail.events ?? []).flatMap(event => {
    if (event.event_type !== "qa.regression" || event.project_id !== detail.view.project_id) return [];
    const {order_id, attempt_id, snapshot, checks, unavailable} = event.payload;
    if (!order_id || typeof order_id !== "string" || !attempt_id || typeof attempt_id !== "string" ||
        typeof snapshot !== "string" || !snapshot || delivered.has(JSON.stringify([order_id, attempt_id]))) return [];
    const commands = Array.isArray(checks) ? checks.filter(isCheck) : [];
    const missing = Array.isArray(unavailable) ? unavailable.filter((s): s is string => typeof s === "string") : [];
    if (!commands.length && !missing.length) return [];
    const order = orders.get(order_id);
    const historical = !!detail.candidate_changed || snapshot !== detail.view.current_snapshot ||
      order?.attempt_id !== attempt_id || order.instance_id !== event.actor || order.role_id !== "qa" ||
      order.spec_version !== detail.view.current_spec_version;
    return [{seq: event.seq, actor: event.actor, created: event.created_at, order_id, attempt_id, snapshot,
      commands, missing, historical}];
  }).reverse();
}

// A snapshot can be reused across batches. Keep the order and attempt together
// when identifying a record, including when the server reports an empty batch.
function historicalReason(detail: ProjectDetailResponse, orders: Map<string, WorkOrder>, item: VerificationEvidence) {
  const {project_id, current_snapshot, current_spec_version} = detail.view;
  if (item.stale) return "记录已失效";
  if (item.project_id !== project_id) return "项目不一致";
  if (detail.candidate_changed || item.snapshot_hash !== current_snapshot || item.artifact_version !== current_snapshot)
    return "候选快照已变化";
  if (item.spec_version && item.spec_version !== current_spec_version) return "规格版本已变化";
  const order = item.order_id && orders.get(item.order_id);
  if (!order || !item.attempt_id) return item.order_id && item.attempt_id ? "其他批次的工单" : "缺少执行轮次";
  if (order.attempt_id !== item.attempt_id) return "执行轮次已变化";
  if (order.spec_version !== current_spec_version || order.instance_id !== item.produced_by || order.role_id !== item.role_id)
    return "与本轮工单不一致";
  return "";
}

// Only the host can decide whether a command is a test. The UI also needs a
// matching receipt before showing a command-based independent pass. The API
// omits verification_eligible when true and criteria_ids for a general check.
function hasReceipt(item: VerificationEvidence, criterion: string) {
  if (item.check_kind === "static_inspection") return !item.commands?.length;
  const latest = new Map<string, typeof item.commands[number]>();
  for (const command of item.commands ?? []) {
    if (command.verification_eligible === false ||
        (command.criteria_ids?.length && !command.criteria_ids.includes(criterion))) continue;
    latest.set(JSON.stringify([command.command.trim(), command.environment]), command);
  }
  // A successful diagnostic can precede an edit within the same attempt.
  // It cannot satisfy the check by itself or cancel a failure. The host has
  // already classified the actual checks when it signed the evidence.
  const receipts = Array.from(latest.values());
  return receipts.some(command => !command.snapshot_hash || command.snapshot_hash === item.snapshot_hash) &&
    receipts.every(command => command.exit_code === 0 && (!command.attempt_id || command.attempt_id === item.attempt_id));
}

export function evidenceOverview(detail: ProjectDetailResponse) {
  const {view} = detail;
  const report = view.latest_review;
  const orders = new Map((view.work_orders ? currentOrders(detail) : []).map(order => [order.order_id, order]));
  const attempts = report?.reviewed_attempts;
  const historical = !!report && (staleReview(detail) || report.project_id !== view.project_id || detail.current_order_ids?.length === 0 ||
    !!attempts && (Object.entries(attempts).some(([id, attempt]) => orders.get(id)?.attempt_id !== attempt) ||
      Array.from(orders.values()).some(order => order.attempt_id && attempts[order.order_id] !== order.attempt_id)));
  const records = [...(detail.evidence ?? [])].reverse().map(item => ({item, history: historicalReason(detail, orders, item)}));
  const byId = new Map(records.map(record => [record.item.evidence_id, record]));
  const criteria = detail.specs?.find(spec => spec.version === view.current_spec_version)?.acceptance_criteria ?? [];
  const reviewed = new Map((historical ? [] : report?.criteria_statuses ?? []).map(item => [item.criterion_id, item]));
  // Surface the current checklist even before a report exists. A previous
  // report remains inspectable but cannot fill in results for the new scope.
  const ids = new Set([...criteria.map(rule => rule.id), ...reviewed.keys()]);
  const rules = new Map(criteria.map(rule => [rule.id, rule]));
  const rows = Array.from(ids, id => {
    const result = reviewed.get(id);
    const item: CriterionStatus = result ?? {criterion_id: id, status: "unverified", notes: "", evidence_ids: []};
    const links = item.evidence_ids.map(id => ({id, record: byId.get(id)}));
    // The PM report is authoritative. Avoid displaying an independent pass
    // if none of its cited records can be checked against this criterion.
    const missing = item.status === "verified" && item.assurance === "independent" && !links.some(({record}) =>
      record && !record.history && record.item.passed && !record.item.inconclusive &&
      record.item.criteria_ids.includes(id) && hasReceipt(record.item, id));
    return {item, rule: rules.get(id), links, missing, status: missing ? "unverified" as const : item.status};
  });
  const passed = rows.filter(row => row.status === "verified").length;
  const failed = rows.filter(row => row.status === "failed").length;
  const blocked = Array.from(orders.values()).filter(order => order.status === "blocked").map(order => order.blocked_reason);
  const reasons = [...new Set([...(historical ? [] : report?.blocking_reasons ?? []), ...blocked,
    view.status === "blocked" ? detail.dispatch_issue ?? "" : ""].filter(Boolean))];
  return {report, historical, records, rows, passed, failed, pending: rows.length - passed - failed, reasons,
    hostChecks: undeliveredChecks(detail, orders)};
}

export type EvidenceOverview = ReturnType<typeof evidenceOverview>;
export type EvidenceRecord = EvidenceOverview["records"][number];
