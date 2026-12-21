import type { CriterionStatus, ModelIdentity, ProjectDetailResponse, TaskGrant } from "../types/api";
import { statusLabel } from "./format";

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
