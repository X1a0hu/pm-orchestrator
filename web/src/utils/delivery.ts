import type { DialogMode, ProjectDetailResponse } from "../types/api";
import { staleReview } from "./verification";

export type ComposerMode = DialogMode | "auto";

export const automaticHint = "仅本次发送。PM 将自动规划并开工，验收后测试、部署到生产环境并推送代码。";
export const deliveryHint = "确认开工后，验收通过的版本将自动测试、部署到生产环境并推送代码。";

export function creationOptions(mode: ComposerMode) {
  return mode === "auto" ? {workflow: "plan", auto_execute: true} as const : {workflow: mode};
}

const stages = [
  ["prepare", "准备交付"], ["tests", "运行测试"], ["commit", "提交代码"],
  ["deploy", "部署到生产环境"], ["verify", "验证线上服务"], ["push", "推送代码"],
];

export function deliveryStage(stage: string) {
  if (stage === "rollback") return "回滚部署";
  if (stage === "completed") return "交付完成";
  const index = stages.findIndex(([key]) => key === stage);
  return index === -1 ? stage : `${index + 1}/${stages.length} ${stages[index][1]}`;
}

export function deliveryInfo(detail: ProjectDetailResponse) {
  if (detail.mode !== "live" || !detail.auto_delivery_enabled || staleReview(detail)) return null;
  const {delivery, view} = detail;
  const ready = detail.delivery_ready && view.status === "completed" && view.code_accepted &&
    !view.deployed_to_production && !view.pending_approvals.length && !detail.running;
  if (!delivery) {
    if (!ready) return null;
    return {title: "代码已验收，等待交付", action: "交付当前版本"};
  }
  if (delivery.status === "completed") return {title: "交付完成", action: ""};
  const failed = delivery.status === "failed";
  const stage = deliveryStage(delivery.stage);
  return {
    title: [failed ? "交付失败" : "交付中", stage].filter(Boolean).join(" · "),
    action: ready && failed && delivery.retryable ? "重新交付" : "",
  };
}
