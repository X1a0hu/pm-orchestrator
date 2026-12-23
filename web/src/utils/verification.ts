import type { CriterionStatus, ModelIdentity, ProjectDetailResponse, ProjectEvent, TaskGrant } from "../types/api";
import { statusLabel } from "./format";
import { currentOrders } from "./progress";

// The recovery offer disappears as soon as PM takes over. Match each old
// notice to its completed attempt and subsequent QA-only resume, even after
// a page reload. A later error with identical text must stay visible.
export function resumedQANotices(detail: ProjectDetailResponse | null) {
  const notices = new Map<string, "launch" | "review">();
  if (!detail?.view.current_snapshot || !detail.events?.length || detail.candidate_changed) return notices;
  const {project_id, current_snapshot, current_spec_version} = detail.view;
  const qa = currentOrders(detail).find(order => order.role_id === "qa" && order.phase === "verification" &&
    order.project_id === project_id && order.base_snapshot === current_snapshot && order.spec_version === current_spec_version);
  if (!qa) return notices;
  let start: ProjectEvent | undefined, blocked: ProjectEvent | undefined, end: ProjectEvent | undefined;
  for (const event of detail.events) {
    if (event.project_id !== project_id) continue;
    const {event_type: type, actor, payload} = event;
    if (type === "batch.started" || type === "plan.confirmed") {
      notices.clear();
      start = blocked = end = undefined;
    } else if (type === "work.started" && payload.order_id === qa.order_id) {
      start = actor === qa.instance_id && payload.version === current_spec_version && payload.snapshot === current_snapshot &&
        payload.attempt_id ? event : undefined;
      blocked = end = undefined;
    } else if (start && type === "work.blocked" && actor === qa.instance_id && payload.order_id === qa.order_id &&
        (!payload.attempt_id || payload.attempt_id === start.payload.attempt_id)) {
      blocked = event;
      end = undefined;
    } else if (blocked && (type === "project.error" || type === "project.reviewed")) {
      end = event;
    } else if (type === "project.resumed") {
      if (start && blocked && end && actor === "pm" && payload.phase === "verification" && payload.snapshot === current_snapshot &&
          Array.isArray(payload.order_ids) && payload.order_ids.length === 1 && payload.order_ids[0] === qa.order_id) {
        const result = end.payload;
        const reason = blocked.payload.reason;
        const launch = end.event_type === "project.error" && end.actor === "system" && typeof reason === "string" &&
          reason.startsWith("invalid model selection (") && result.error === reason;
        const review = end.event_type === "project.reviewed" && end.actor === "pm" && result.verdict === "blocked" &&
          result.snapshot === current_snapshot && Array.isArray(result.failed) && !result.failed.length &&
          (result.reviewed_attempts as Record<string, unknown> | undefined)?.[qa.order_id] === start.payload.attempt_id;
        const from = Date.parse(blocked.created_at), until = Date.parse(end.created_at);
        const matching = detail.messages.filter(msg => {
          const time = Date.parse(msg.created_at);
          if (msg.project_id !== project_id || !(from <= time && time <= until)) return false;
          return launch && msg.role === "system" && msg.actor === "system" && msg.kind === "error" && msg.content === reason ||
            review && msg.role === "pm" && msg.actor === "pm" && msg.kind === "review_summary" &&
            msg.metadata?.verdict === "blocked" && msg.content.startsWith("终审 blocked：");
        });
        if (matching.length === 1) notices.set(matching[0].message_id, launch ? "launch" : "review");
      }
      start = blocked = end = undefined;
    }
  }
  return notices;
}

export function staleReview(detail: ProjectDetailResponse) {
  const {latest_review: review, current_snapshot, current_spec_version} = detail.view;
  const attempts = review?.reviewed_attempts;
  const orders = detail.view.work_orders ?? [];
  const changedAttempt = attempts && orders.some(o => attempts[o.order_id] && attempts[o.order_id] !== o.attempt_id);
  return !!detail.candidate_changed || !!changedAttempt || !!review && (review.snapshot_hash !== current_snapshot ||
    review.spec_version !== current_spec_version || !detail.view.code_accepted && review.code_accepted);
}

export function criterionLabel(item: CriterionStatus) {
  if (item.status !== "verified") return statusLabel(item.status);
  if (item.assurance === "self_check") return "开发自测通过";
  if (item.assurance === "independent") return "独立验证通过";
  if (item.assurance === "manual") return "人工确认";
  return "已通过（历史记录）";
}

export function verificationLabel(detail: ProjectDetailResponse) {
  const review = detail.view.latest_review;
  if (staleReview(detail)) return "需重新验证";
  if (!detail.view.code_accepted) {
    if (!review?.execution_complete) return "未完成";
    return review.criteria_statuses.some(c => c.status === "failed") ? "检查未通过" : "已执行，待核验";
  }
  const covered = review?.criteria_statuses.filter(c => c.status === "verified") ?? [];
  if (covered.length && covered.every(c => c.assurance === "independent")) return "独立验证通过";
  if (covered.length && covered.every(c => c.assurance === "self_check")) return "开发自测通过";
  if (covered.some(c => c.assurance === "self_check")) return "部分验收项仅自测";
  return "历史通过记录，需核对依据";
}

export function modelSource(identity?: ModelIdentity | null) {
  if (!identity || identity.source === "unknown") return "未确认模型";
  const source = identity.source === "runtime" ? "引擎回报" : "显式绑定";
  const models = identity.observed_models?.length ? identity.observed_models.join("、") : identity.model;
  return models + " · " + identity.backend + " · " + source;
}

export function grantLabel(grant: TaskGrant, detail: ProjectDetailResponse) {
  if (grant.revoked_at) return "已撤销";
  if (!(Date.parse(grant.expires_at) > Date.now())) return "已过期";
  if (!detail.executing) return "已失效";
  const current = [...(detail.grants ?? [])].reverse().find(other => other.order_id === grant.order_id);
  if (current && current.attempt_id !== grant.attempt_id) return "已失效";
  return "执行中";
}
