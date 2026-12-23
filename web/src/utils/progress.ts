import type { FeatureSettings, ProjectDetailResponse, ProjectEvent } from "../types/api";
import { activityAction, memberLabel, statusLabel } from "./format";

const stages: Record<string, string> = {
  "project.started": "分析需求",
  "plan.confirmed": "组建团队",
  "project.resumed": "从断点恢复",
  "team.replanning": "PM 正在检查权限并重新派工",
  "team.sandboxed": "已修正沙盒权限",
  "team.selected": "团队已就绪",
  "plan.dispatching": "拆分任务",
  "project.planning": "整理方案",
  "spec.reviewing": "评审方案",
  "spec.review_started": "评审方案",
  "spec.resolving": "PM 正在处理评审异议",
  "spec.resolved": "已修订争议条款",
  "spec.locked": "规格已锁定",
  "baseline.recheck_skipped": "原始基线无法比较",
  "baseline.completed": "基线检查结束",
  "batch.started": "分派工单",
  "work.created": "分派工单",
  "work.started": "正在执行",
  "work.rework": "工单返工",
  "work.reverify": "重新验证",
  "project.reviewed": "评审结束",
};

export function isDiscussion(event: ProjectEvent) {
  return event.payload.lane === "discussion" || event.event_type.startsWith("conversation.") ||
    event.event_type.startsWith("consult.") || event.actor.startsWith("consult:");
}

// Only a server-verified offer can supersede the old batch's status in the current conversation.
function idleBatch(detail: ProjectDetailResponse, features?: FeatureSettings) {
  return detail.mode === "live" && detail.session_state === "active" && detail.workflow.mode === "execute" &&
    detail.view.status === "blocked" && !detail.view.pending_approvals.length && !detail.running && !detail.executing &&
    !detail.discussing && !detail.pending_turns?.length && !detail.candidate_changed && !detail.workspace_busy &&
    detail.delivery?.status !== "running" && features?.work_orders_enabled !== false && features?.qa_enabled !== false;
}

export function redispatchPlan(detail: ProjectDetailResponse | null, features?: FeatureSettings) {
  return detail?.redispatch && detail.dispatch_issue && !detail.resume_available && idleBatch(detail, features)
    ? detail.workflow.plan : null;
}

export function verificationResume(detail: ProjectDetailResponse | null, features?: FeatureSettings) {
  return detail?.verification_resume?.key && detail.resume_available && detail.workflow.plan && idleBatch(detail, features)
    ? detail.verification_resume : null;
}

export function currentOrders(detail: ProjectDetailResponse) {
  if (detail.current_order_ids) {
    const ids = new Set(detail.current_order_ids);
    return detail.view.work_orders.filter(order => ids.has(order.order_id));
  }
  // Older servers don't include the current batch in project details.
  for (let i = detail.events.length - 1; i >= 0; i--) {
    const event = detail.events[i];
    if (event.event_type === "batch.started") {
      const ids = event.payload.previous_orders;
      const previous = new Set(Array.isArray(ids) ? ids : []);
      return detail.view.work_orders.filter(order => !previous.has(order.order_id));
    }
    if (event.event_type === "plan.confirmed") return [];
  }
  return detail.view.work_orders.filter(order => order.spec_version === detail.view.current_spec_version);
}

// The host deliberately keeps the blocked QA order intact while comparing
// the pre-edit tests. Only a live comparison of this candidate supersedes
// that old status for display. It cannot authorize another resume.
export function baselineRecheck(detail: ProjectDetailResponse | null) {
  if (!detail?.executing || detail.view.status !== "blocked" || detail.candidate_changed ||
      detail.view.pending_approvals?.length || !detail.view.current_snapshot) return null;
  const events = detail.events ?? [];
  let index = events.length - 1;
  while (index >= 0 && (isDiscussion(events[index]) || events[index].event_type === "queue.changed")) index--;
  const event = events[index];
  if (!event || event.event_type !== "baseline.recheck_started" || event.actor !== "pm" ||
      event.project_id !== detail.view.project_id || typeof event.payload.source_run_id !== "string" || !event.payload.source_run_id ||
      event.payload.spec_version !== detail.view.current_spec_version ||
      event.payload.candidate_snapshot !== detail.view.current_snapshot) return null;
  const orders = currentOrders(detail);
  if (orders.some(order => order.status === "in_progress")) return null;
  const blocked = orders.filter(order => order.status === "blocked");
  const qa = blocked[0];
  return blocked.length === 1 && qa.project_id === detail.view.project_id && qa.role_id === "qa" && qa.phase === "verification" &&
    qa.spec_version === detail.view.current_spec_version && qa.base_snapshot === detail.view.current_snapshot
    ? {qa, event} : null;
}

export function resumeLabel(detail: ProjectDetailResponse) {
  if (verificationResume(detail)) return "验收";
  if (!currentOrders(detail).length) {
    for (let i = detail.events.length - 1; i >= 0; i--) {
      const type = detail.events[i].event_type;
      if (type === "plan.dispatch_interrupted") return "派工";
      if (["plan.confirmed", "team.selected", "batch.started"].includes(type)) break;
    }
    const status = detail.specs.at(-1)?.status;
    if (status === "blocked") return "评审";
    if (status === "reviewing") return "规划";
  }
  return "施工";
}

export function executionProgress(detail: ProjectDetailResponse) {
  // A discussion can arrive during any step, including a PM execution call.
  const events = detail.events;
  let first = events.length - 1;
  while (first >= 0 && !["plan.confirmed", "project.started"].includes(events[first].event_type)) first--;
  const round = events.slice(Math.max(0, first)).filter(e => !isDiscussion(e));
  let start = round[0];
  let stage = statusLabel(detail.view.status);
  let retry: ProjectEvent | undefined;
  const reviewers = new Set<string>();
  for (const event of round) {
    const type = event.event_type;
    if (type === "qa.report_retry") retry = event;
    else if (stages[type] || type === "work.blocked") retry = undefined;
    if (type === "project.resumed") start = event;
    if (type === "project.resumed" && event.payload.phase === "verification") stage = "继续验收";
    else if (type === "project.resumed" && event.payload.phase === "review") stage = "继续评审";
    else if (stages[type]) stage = stages[type];
    if (type === "spec.review_started") reviewers.add(event.actor);
    if (["spec.feedback", "spec.signature_reused", "spec.review_failed"].includes(type)) reviewers.delete(event.actor);
    if (["spec.locked", "spec.reviewing", "spec.resolving", "spec.resolved", "project.resumed"].includes(type)) reviewers.clear();
  }
  const orders = currentOrders(detail);
  const comparing = baselineRecheck(detail);
  if (comparing) {
    start = comparing.event;
    stage = "正在复测改动前的基线";
  }
  const submitted = orders.filter(o => o.status === "awaiting_review" || o.status === "accepted").length;
  const blocked = orders.filter(o => o.status === "blocked" && o !== comparing?.qa).length;
  const running = orders.filter(o => o.status === "in_progress");
  const workers = running.map(o => o.instance_id);
  const answering = detail.answer_orders?.find(a => a.status === "in_progress" &&
    orders.some(o => o.order_id === a.answer_for && o.instance_id === a.instance_id));
  const verificationWork = !answering && running.length > 0 && running.every(o => o.phase === "verification");
  // Legacy sessions can show the generic phase. Replacing the recorded verdict
  // or showing a retry requires the live orders to match the current candidate.
  const {current_snapshot, current_spec_version, project_id} = detail.view;
  const verifying = verificationWork && !detail.candidate_changed && !!project_id && !!current_snapshot &&
    !!current_spec_version && running.every(o => o.project_id === project_id && o.spec_version === current_spec_version &&
      o.base_snapshot === current_snapshot);
  const qa = running[0];
  const resubmitting = verifying && running.length === 1 && qa.role_id === "qa" && !!qa.attempt_id && !!retry &&
    retry.project_id === project_id && retry.actor === qa.instance_id && retry.payload.order_id === qa.order_id &&
    retry.payload.attempt_id === qa.attempt_id && retry.payload.snapshot === current_snapshot;
  if (verificationWork) stage = resubmitting ? "正在重新生成验收报告" : "独立验证";
  if (answering && detail.executing) {
    stage = "只读答疑";
    workers.push(answering.instance_id);
  }
  if (orders.length && !workers.length && submitted + blocked === orders.length)
    stage = detail.view.status === "blocked" ? statusLabel("blocked") : "等待审校";
  const roles = new Map(detail.brief?.selected_members.map(m => [m.instance_id, m.role_id]));
  for (const order of orders) roles.set(order.instance_id, order.role_id);
  const name = (actor: string) => actor === "pm" ? "PM" : memberLabel(roles.get(actor) ?? actor, actor);
  const active = (orders.length ? workers : [...reviewers]).map(name);
  const last = round.at(-1);
  const latest = last?.event_type === "harness.activity"
    ? name(last.actor) + " · " + activityAction(last)
    : "";
  return {start, last, latest, stage, active, submitted, blocked, total: orders.length, verifying, resubmitting};
}

export function duration(ms: number) {
  if (!Number.isFinite(ms)) return "";
  const seconds = Math.max(0, Math.floor(ms / 1000));
  const digits = (value: number) => String(value).padStart(2, "0");
  const hours = Math.floor(seconds / 3600);
  return (hours ? hours + ":" : "") + digits(Math.floor(seconds / 60) % 60) + ":" + digits(seconds % 60);
}
