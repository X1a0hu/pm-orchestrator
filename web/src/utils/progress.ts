import type { FeatureSettings, ProjectDetailResponse, ProjectEvent, WorkOrder } from "../types/api";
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

// Match the host's verification cursor. A discussion can outlive a page
// refresh, but it must neither advance QA nor hide a real execution error.
function verificationBackground(event: ProjectEvent) {
  const type = event.event_type;
  return type === "queue.changed" || type.startsWith("conversation.") || type.startsWith("consult.") ||
    type === "harness.activity" && event.payload.lane === "discussion";
}

// SSE can deliver the resume and worker events before the corresponding GET.
// Only follow the uninterrupted start of this exact QA order. A failure,
// approval or any unfamiliar transition immediately ends the display override.
function verificationHandoff(events: ProjectEvent[], index: number, qa: WorkOrder) {
  if (!qa.attempt_id) return null;
  let attempt: string | undefined;
  let started = false;
  for (let i = index; i >= 0; i--) {
    const event = events[i];
    const {event_type: type, actor, payload} = event;
    if (event.project_id !== qa.project_id) return null;
    if (verificationBackground(event)) continue;
    if (type === "project.resumed") {
      const ids = payload.order_ids;
      return (i === index || started) && actor === "pm" && payload.phase === "verification" && payload.snapshot === qa.base_snapshot &&
        Array.isArray(ids) && ids.length === 1 && ids[0] === qa.order_id ? event : null;
    }
    if (started || actor !== qa.instance_id) return null;
    if (type === "harness.activity") continue;
    if (!["work.started", "model.bound", "work.routed", "qa.regression", "qa.report_retry"].includes(type) ||
        payload.order_id !== qa.order_id || typeof payload.attempt_id !== "string" || !payload.attempt_id ||
        payload.attempt_id === qa.attempt_id || attempt && attempt !== payload.attempt_id ||
        payload.snapshot !== undefined && payload.snapshot !== qa.base_snapshot) return null;
    if (type === "work.started") {
      if (payload.version !== qa.spec_version || payload.snapshot !== qa.base_snapshot) return null;
      started = true;
    }
    attempt = payload.attempt_id;
  }
  return null;
}

// The host keeps the original QA checkpoint intact until it starts new work.
// These labels only describe the current attempt and never enable an action.
export function verificationSetup(detail: ProjectDetailResponse | null) {
  if (!detail?.executing || detail.view.status !== "blocked" || detail.candidate_changed ||
      detail.view.pending_approvals?.length || !detail.view.current_snapshot || !detail.view.project_id ||
      !detail.view.current_spec_version) return null;
  const orders = currentOrders(detail);
  if (orders.some(order => order.status === "in_progress")) return null;
  const blocked = orders.filter(order => order.status === "blocked");
  const qa = blocked[0];
  if (blocked.length !== 1 || qa.project_id !== detail.view.project_id || qa.role_id !== "qa" || qa.phase !== "verification" ||
      qa.spec_version !== detail.view.current_spec_version || qa.base_snapshot !== detail.view.current_snapshot) return null;
  const events = detail.events ?? [];
  let index = events.length - 1;
  while (index >= 0 && events[index].project_id === qa.project_id && verificationBackground(events[index])) index--;
  const event = events[index];
  if (!event || event.project_id !== qa.project_id) return null;
  const marker = detail.verification_preparation;
  if (marker && event.seq === marker.after_seq &&
      Number.isSafeInteger(marker.after_seq) && Number.isFinite(Date.parse(marker.created_at)) &&
      marker.order_id === qa.order_id && qa.attempt_id && marker.attempt_id === qa.attempt_id &&
      marker.snapshot === qa.base_snapshot && marker.spec_version === qa.spec_version) {
    return {qa, start: marker, comparing: false, label: "正在准备验收", summary: "PM 已收到请求，正在核对验收条件"};
  }
  if (event.actor === "pm" && typeof event.payload.source_run_id === "string" &&
      event.payload.source_run_id && event.payload.spec_version === qa.spec_version && event.payload.candidate_snapshot === qa.base_snapshot) {
    if (event.event_type === "baseline.recheck_started") return {qa, start: event, comparing: true, label: "基线复测中",
      summary: "正在隔离副本中复测改动前的基线，完成后将继续独立验收"};
    if (["baseline.completed", "baseline.recheck_skipped"].includes(event.event_type)) {
      return {qa, start: event, comparing: false, label: "正在准备验收", summary: "PM 正在核对验收条件"};
    }
  }
  const start = verificationHandoff(events, index, qa);
  return start && {qa, start, comparing: false, label: "正在同步验收进度", summary: "PM 已恢复验收，正在同步最新工单"};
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
  let start: Pick<ProjectEvent, "created_at"> | undefined = round[0];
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
  const setup = verificationSetup(detail);
  if (setup) {
    start = setup.start;
    stage = setup.comparing ? "正在复测改动前的基线" : setup.label;
  }
  const submitted = orders.filter(o => o.status === "awaiting_review" || o.status === "accepted").length;
  const blocked = orders.filter(o => o.status === "blocked" && o !== setup?.qa).length;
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
  const last = setup && !setup.comparing ? undefined : round.at(-1);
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
