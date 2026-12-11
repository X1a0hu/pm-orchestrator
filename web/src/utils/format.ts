export const STEP_LABELS = [
  { step: 1, title: "需求输入", detail: "提交原始需求与上下文" },
  { step: 2, title: "分析选角", detail: "拆解验收项与澄清问题" },
  { step: 3, title: "方案协商", detail: "双向评审与契约签核" },
  { step: 4, title: "契约施工", detail: "按边界实现与受控审批" },
  { step: 5, title: "证据审校", detail: "版本快照验证与交付" },
] as const;

export function statusLabel(status: string): string {
  const map: Record<string, string> = {
    created: "已创建",
    clarifying: "待需求澄清",
    planning: "方案协商中",
    waiting_user: "待用户拍板",
    execution: "工单施工中",
    waiting_approval: "待人工审批",
    reconciling_operation: "待核对外部操作",
    completed: "已完成交付",
    blocked: "已阻断",
    pending: "待执行",
    in_progress: "施工中",
    awaiting_review: "待终审",
    rework: "返工中",
    accepted: "已接受",
    drafting: "起草中",
    reviewing: "定向评审中",
    locked: "已锁定",
    approved: "已批准",
    rejected: "已拒绝",
    expired: "已过期",
    verified: "已验证",
    failed: "失败",
    unverified: "未验证",
    pending_dispatch: "待派发",
    dispatched_unknown: "已派发待核对",
    confirmed_succeeded: "已确认成功",
    confirmed_failed: "已确认失败",
    rolled_back: "已回滚",
  };
  return map[status] ?? status;
}

export type Tone = "neutral" | "person" | "instrument" | "ok" | "bad";

export function statusTone(status: string): Tone {
  if (
    status === "clarifying" ||
    status === "waiting_user" ||
    status === "waiting_approval" ||
    status === "rework"
  ) {
    return "person";
  }
  if (
    status === "completed" ||
    status === "accepted" ||
    status === "locked" ||
    status === "approved" ||
    status === "verified" ||
    status === "confirmed_succeeded"
  ) {
    return "ok";
  }
  if (
    status === "blocked" ||
    status === "reconciling_operation" ||
    status === "rejected" ||
    status === "expired" ||
    status === "failed" ||
    status === "confirmed_failed"
  ) {
    return "bad";
  }
  if (
    status === "planning" ||
    status === "execution" ||
    status === "in_progress" ||
    status === "awaiting_review" ||
    status === "reviewing" ||
    status === "dispatched_unknown"
  ) {
    return "instrument";
  }
  return "neutral";
}

export function shortHash(hash: string): string {
  if (!hash) return "未生成";
  return hash.length > 10 ? hash.slice(0, 10) : hash;
}

export function formatTime(iso: string): string {
  if (!iso) return "";
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return iso;
  return date.toLocaleString("zh-CN", {
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: false,
  });
}

export function eventStepNumber(eventType: string): number {
  if (eventType === "project.reviewed" || eventType === "project.completed") {
    return 5;
  }
  if (eventType === "project.clarifying" || eventType === "team.selected" || eventType === "team.blocked") {
    return 2;
  }
  const prefix = eventType.split(".")[0];
  const map: Record<string, number> = {
    project: 1,
    team: 2,
    user: 2,
    spec: 3,
    iteration: 3,
    batch: 4,
    work: 4,
    diff: 4,
    help: 4,
    approval: 4,
  };
  return map[prefix] ?? 4;
}

export function isHumanActor(actor: string, role?: string): boolean {
  if (role === "user") return true;
  const lowered = actor.toLowerCase();
  return lowered === "user" || lowered === "operator" || lowered === "human";
}

export function phaseLabel(phase: string): string {
  const map: Record<string, string> = {
    intake: "立项",
    planning: "规划",
    execution: "施工",
    verification: "验证",
    review: "终审",
    release: "发布",
  };
  return map[phase] ?? phase;
}
