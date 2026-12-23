import type { HarnessBackend, HarnessesResponse, ProjectHarnessConfig, ProjectEvent, ReasoningEffort, RoutingTier, WorkOrder } from "../types/api";

const engines: Record<HarnessBackend, string> = {
  codex: "Codex", antigravity: "Antigravity", custom_api: "Custom API",
};

// Match the host even before the catalog arrives or when a model ID was typed manually.
export function presetEffort(backend: HarnessBackend, model?: string | null) {
  if (backend !== "antigravity") return undefined;
  return /^(?:gemini|claude)-[\w.-]+-(none|low|medium|high|xhigh|max)$/.exec(model?.trim() ?? "")?.[1] as ReasoningEffort | undefined;
}

// The engine picker advertises Gemini support. Historical routes keep the
// actual engine and model names, including non-Gemini Antigravity models.
export function engineChoiceLabel(backend: HarnessBackend, displayName?: string) {
  if (backend === "antigravity") return "Antigravity · Gemini";
  return displayName ?? (backend === "custom_api" ? "自定义接口" : engines[backend]);
}

export const routingTierLabels: Record<RoutingTier, string> = {
  fast: "快捷", balanced: "均衡", deep: "深入",
};

const routingSources: Record<string, string> = {
  instance: "成员指定", role: "角色指定", tier: "任务档位", default: "会话默认", independent: "独立复核备选",
};

// Never infer a historical route from the current model settings.
export function routedEvent(events: ProjectEvent[], order?: WorkOrder) {
  return order?.attempt_id ? events.find(e => e.event_type === "work.routed" &&
    e.payload.order_id === order.order_id && e.payload.attempt_id === order.attempt_id) : undefined;
}

export function routingSummary(event: ProjectEvent) {
  return describeRoute(event.payload);
}

export function describeRoute(p: Record<string, unknown>) {
  const tier = routingTierLabels[p.requested_tier as RoutingTier];
  const source = routingSources[String(p.source)] || "派工记录";
  const label = tier && p.source === "tier" ? tier + "档" : source;
  const model = [engines[p.backend as HarnessBackend], p.model || "引擎默认模型", p.effort,
    p.service_tier === "priority" ? "Fast" : ""].filter(Boolean).join(" · ");
  const suggestion = tier && p.source !== "tier" ? "建议" + tier + "档，采用" + source : label;
  return {label, model, suggestion, reason: typeof p.routing_reason === "string" ? p.routing_reason : ""};
}

export function engineLabel(config: ProjectHarnessConfig) {
  return [...Object.values(config.role_bindings), ...Object.values(config.tier_bindings ?? {})]
    .some(b => b.backend !== config.default_backend)
    ? "混合引擎" : engines[config.default_backend];
}

export function defaultHarness(data: HarnessesResponse | null): ProjectHarnessConfig {
  return data?.defaults ?? {
    default_backend: data?.harnesses.find(h => h.authenticated)?.backend ?? "custom_api",
    default_model: null, role_bindings: {},
  };
}

export function modelDisplay(data: HarnessesResponse | null, config: ProjectHarnessConfig, role = "", instance = "",
                             routingTier?: RoutingTier | null) {
  const binding = config.role_bindings[instance] ?? config.role_bindings[role] ??
    (routingTier && config.tier_bindings?.[routingTier]);
  const backend = binding?.backend ?? config.default_backend;
  const engine = data?.harnesses.find(h => h.backend === backend);
  const model = (binding ? binding.model : config.default_model) || engine?.default_model;
  const effort = (binding ? binding.effort : config.default_effort) ?? engine?.default_effort;
  const cap = backend === "codex" && !binding && config.default_effort && data?.codex_effort_caps?.[role];
  const levels = ["none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"];
  const effortLabel = cap && effort && levels.indexOf(cap) < levels.indexOf(effort) ? "角色上限 " + cap : effort;
  const tier = (binding ? binding.service_tier : config.default_service_tier) ?? engine?.default_service_tier;
  const full = [engines[backend], model, presetEffort(backend, model) ? null : effortLabel,
    tier === "priority" ? "Fast" : null].filter(Boolean).join(" · ");
  return {full, short: model || engines[backend]};
}

export function modelLabel(...args: Parameters<typeof modelDisplay>) {
  return modelDisplay(...args).full;
}

const activity: Record<string, string> = {
  "transport.fallback": "已切换备用通道",
  init: "初始化", "turn.started": "开始执行", "turn.completed": "执行结束",
  "turn.progress": "正在处理", "turn.rate_limited": "请求受到限流",
  test_command: "运行测试", build_command: "构建项目",
  "item.started": "开始处理", "item.completed": "处理完成", step_update: "更新进度",
  command_execution: "执行命令", run_command: "执行命令", file_change: "修改文件",
  read_file: "读取文件", view_file: "查看文件", write_file: "写入文件", write_to_file: "写入文件",
  edit_file: "编辑文件", replace_file_content: "替换文件内容", list_files: "列出文件",
  search_files: "搜索文件", grep_search: "搜索内容",
};

const channels: Record<string, string> = {
  app_server: "App Server", acp: "ACP", exec: "exec", headless: "Headless", sdk: "SDK",
};

export function activityAction({payload}: ProjectEvent) {
  if (payload.summary === "turn.timeout") {
    if (payload.timeout_kind === "idle") return "长时间无响应，调用超时";
    if (payload.timeout_kind === "total") return "已达单次调用时限";
    return "调用超时";
  }
  const action = activity[String(payload.tool_name)] || activity[String(payload.summary)] || "执行中";
  const done = payload.tool_name && payload.summary === "item.completed" ? "完成" : "";
  return action + done;
}

export function activityLabel(event: ProjectEvent) {
  const {payload} = event;
  const timing = typeof payload.elapsed_seconds === "number" && typeof payload.total_timeout_seconds === "number"
    ? `调用 ${payload.elapsed_seconds}s / 上限 ${payload.total_timeout_seconds}s` : null;
  return [engines[payload.backend as HarnessBackend], channels[String(payload.transport)],
    payload.effort, activityAction(event), timing].filter(Boolean).join(" · ");
}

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
    chat: "对话",
    plan: "规划",
    stopped: "已停止",
    clarifying: "待需求澄清",
    planning: "准备中",
    waiting_user: "待用户拍板",
    execution: "执行中",
    waiting_approval: "待人工审批",
    reconciling_operation: "待核对外部操作",
    completed: "已完成",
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

export const ROLE_LABELS: Record<string, string> = {
  pm: "项目经理",
  review: "代码终审",
  architect: "系统架构师",
  implementer: "开发工程师",
  ui: "界面设计师",
  qa: "测试工程师",
  security: "安全审查员",
  devops: "运维工程师",
  docs: "文档工程师",
};

export function roleLabel(roleId: string): string {
  if (roleId.startsWith("consult:")) {
    const id = roleId.slice("consult:".length);
    return (Object.hasOwn(ROLE_LABELS, id) ? ROLE_LABELS[id] : id) + " · 顾问";
  }
  return Object.hasOwn(ROLE_LABELS, roleId) ? ROLE_LABELS[roleId] : roleId;
}

export function memberLabel(roleId: string, instanceId?: string): string {
  const base = roleLabel(roleId);
  if (!instanceId || instanceId === roleId) {
    return base;
  }
  const aliases: Record<string, string> = {
    frontend: "前端开发",
    "implementer-frontend": "前端开发",
    backend: "后端开发",
    "implementer-backend": "后端开发",
    fullstack: "全栈开发",
    "implementer-fullstack": "全栈开发",
  };
  const lowered = instanceId.toLowerCase();
  if (Object.hasOwn(aliases, lowered)) {
    return aliases[lowered];
  }
  if (instanceId.includes("@")) {
    const head = instanceId.split("@")[0];
    return `${roleLabel(head)}（支援）`;
  }
  if (lowered.startsWith(`${roleId.toLowerCase()}-`)) {
    const suffix = instanceId.slice(roleId.length + 1);
    if (/^\d+$/.test(suffix)) {
      const index = Number(suffix);
      return index === 1 || !Number.isSafeInteger(index) ? base : `${base} ${index}号`;
    }
    if (Object.hasOwn(aliases, suffix.toLowerCase())) {
      return aliases[suffix.toLowerCase()];
    }
    return `${base}（${suffix}）`;
  }
  return Object.hasOwn(ROLE_LABELS, lowered) ? ROLE_LABELS[lowered] : instanceId;
}
