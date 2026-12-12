import { useEffect, useMemo, useRef, useState } from "react";
import type {
  ApprovalRequest,
  ConfigResponse,
  CreateProjectPayload,
  HarnessesResponse,
  ProjectDetailResponse,
  RoleManifest,
} from "../types/api";
import {
  STEP_LABELS,
  activityLabel,
  defaultHarness,
  modelLabel,
  formatTime,
  isHumanActor,
  memberLabel,
  roleLabel,
  shortHash,
  statusLabel,
} from "../utils/format";
import { BotAvatar, type BotMood } from "./BotAvatar";
import {
  ArrowUpIcon,
  CheckIcon,
  ChevronDownIcon,
  FolderIcon,
  MenuIcon,
  PanelRightIcon,
  PlusIcon,
  RefreshIcon,
  ShieldIcon,
  SparkIcon,
} from "./Icons";

function basename(path: string): string {
  return path.split(/[\\/]/).filter(Boolean).pop() || path;
}

interface ChatStageProps {
  config: ConfigResponse | null;
  engines: HarnessesResponse | null;
  detail: ProjectDetailResponse | null;
  roles: RoleManifest[];
  activeBotId: string;
  drawerOpen: boolean;
  streamConnected: boolean;
  busy: boolean;
  switchDisabled: boolean;
  onSwitchWorkspace: () => void;
  onOpenSettings: (role: string) => void;
  onOpenMobileSidebar: () => void;
  onToggleDrawer: () => void;
  onOpenNewDialog: () => void;
  onRefresh: () => void;
  onSelectBot: (instanceId: string) => void;
  onQuickCreate: (payload: CreateProjectPayload) => Promise<void>;
  onAnswer: (answer: string) => Promise<void>;
  onIterate: (feedback: string) => Promise<void>;
  onDecideApproval: (
    approvalId: string,
    payload: { approved: boolean; approver: string; reason: string }
  ) => Promise<void>;
}

interface QuickChoice {
  key: string;
  label: string;
  description: string;
  value: string;
}

function buildQuickChoices(detail: ProjectDetailResponse): QuickChoice[] {
  const status = detail.view.status;
  if (status === "clarifying" && detail.demo_scenario === "full_team") {
    return [
      {
        key: "A",
        label: "普通成员允许只读查看，并同步更新文档与 CHANGELOG",
        description: "在接口契约中开放 member/read (200)，同时指定 docs 唯一维护 CHANGELOG.md",
        value: "普通成员允许只读查看权限矩阵，并同步更新接口文档与 CHANGELOG。",
      },
      {
        key: "B",
        label: "仅管理员可访问，同步更新接口文档与 CHANGELOG",
        description: "最小权限原则：普通成员读取与写入均返回 403，同步交付文档更新",
        value: "仅管理员可访问权限矩阵，同步更新接口文档与 CHANGELOG。",
      },
      {
        key: "C",
        label: "仅管理员可访问，本次暂不更新 CHANGELOG",
        description: "收紧接口访问范围，保持最小文档改动范围",
        value: "仅管理员可访问权限矩阵，不需要更新 CHANGELOG。",
      },
    ];
  }
  if (status === "clarifying") {
    return [
      {
        key: "A",
        label: "按最小权限与保守默认值推进，保留完整测试验证",
        description: "由主 Agent 固化默认边界并立即进入方案协商",
        value: "按最小权限与保守默认值推进，并确保完整覆盖异常场景验证。",
      },
      {
        key: "B",
        label: "优先保证向后兼容，同步更新相关使用说明",
        description: "不破坏既有接口约定，补充文档与回归用例",
        value: "优先保证向后兼容，并同步更新对应使用说明与回归测试。",
      },
    ];
  }
  return [
    {
      key: "A",
      label: "采用更严格的错误处理与显式状态码约定",
      description: "锁定接口正常与异常样例并要求成员按新版重新签核",
      value: "采用显式状态码与严格异常边界约定，按此修订规格并重新签核。",
    },
    {
      key: "B",
      label: "优先保证前端交互平滑，空数据返回 200 空集合",
      description: "将 4xx 保留给非法输入与越权场景",
      value: "空数据统一返回 200 空集合，将 4xx 保留给非法参数与越权场景。",
    },
  ];
}

function InlineAskCard({
  detail,
  disabled,
  onSubmitAnswer,
}: {
  detail: ProjectDetailResponse;
  disabled: boolean;
  onSubmitAnswer: (answer: string) => Promise<void>;
}) {
  const [customText, setCustomText] = useState("");
  const [sending, setSending] = useState(false);
  const [error, setError] = useState("");

  const isClarifying = detail.view.status === "clarifying";
  const questions = detail.awaiting_input?.questions ?? [];
  const blockedReason = detail.awaiting_input?.blocked_reason ?? "";
  const choices = buildQuickChoices(detail);

  async function send(value: string) {
    if (!value.trim() || sending || disabled) return;
    setError("");
    setSending(true);
    try {
      await onSubmitAnswer(value.trim());
      setCustomText("");
    } catch (err) {
      setError(err instanceof Error ? err.message : "提交失败，请重试");
    } finally {
      setSending(false);
    }
  }

  return (
    <div className="ask-card" role="group" aria-label="PM 等待你的答复">
      <div className="ask-card-kicker">
        <span className="ask-card-kicker-left">
          <BotAvatar roleId="pm" size={18} mood="waiting" />
          <span>
            {isClarifying ? "PM 请求需求澄清" : "方案协商未收敛，需要你拍板"}
          </span>
        </span>
        <span className="chip chip--warn">等待输入</span>
      </div>

      <div>
        <h3 className="ask-card-title">
          {isClarifying
            ? "动工前先确认以下关键边界："
            : "请对下列冲突给出最终产品决策："}
        </h3>
        {blockedReason ? (
          <p className="ask-card-subtitle">{blockedReason}</p>
        ) : (
          <p className="ask-card-subtitle">
            直接点选下方建议方案，或在卡片底部输入你自己的答复。
          </p>
        )}
      </div>

      {questions.length > 0 ? (
        <ol className="ask-question-items">
          {questions.map((q, idx) => (
            <li key={idx}>{q}</li>
          ))}
        </ol>
      ) : null}

      <div className="ask-choices" role="group" aria-label="快速答复选项">
        {choices.map((choice) => (
          <button
            key={choice.key}
            type="button"
            className="ask-choice-btn"
            disabled={disabled || sending}
            onClick={() => void send(choice.value)}
          >
            <span className="choice-keycap">{choice.key}</span>
            <span className="ask-choice-copy">
              <span>{choice.label}</span>
              <span className="ask-choice-desc">{choice.description}</span>
            </span>
          </button>
        ))}
      </div>

      <form
        className="ask-inline-form"
        onSubmit={(event) => {
          event.preventDefault();
          void send(customText);
        }}
      >
        <label htmlFor="ask-card-custom-input" className="visually-hidden">
          输入你自己的回答
        </label>
        <input
          id="ask-card-custom-input"
          type="text"
          className="ask-inline-input"
          placeholder="输入你自己的回答…"
          value={customText}
          onChange={(event) => {
            setCustomText(event.target.value);
            if (error) setError("");
          }}
          disabled={disabled || sending}
        />
        <button
          type="submit"
          className="send-circle-btn"
          aria-label="提交回答"
          disabled={disabled || sending || !customText.trim()}
        >
          <ArrowUpIcon size={15} />
        </button>
      </form>

      {error ? (
        <span className="field-helper field-helper--error">{error}</span>
      ) : null}
    </div>
  );
}

function InlineApprovalCard({
  approval,
  disabled,
  onSubmit,
}: {
  approval: ApprovalRequest;
  disabled: boolean;
  onSubmit: (payload: {
    approved: boolean;
    approver: string;
    reason: string;
  }) => Promise<void>;
}) {
  const [approver, setApprover] = useState("release-owner");
  const [reason, setReason] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState("");

  async function decide(approved: boolean) {
    if (!approver.trim()) {
      setError("请填写审批人名称。");
      return;
    }
    setError("");
    setSubmitting(true);
    try {
      await onSubmit({
        approved,
        approver: approver.trim(),
        reason: reason.trim(),
      });
    } catch (err) {
      setError(err instanceof Error ? err.message : "提交审批失败");
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <div className="ask-card" role="group" aria-label="高危操作人工审批卡片">
      <div className="ask-card-kicker">
        <span className="ask-card-kicker-left">
          <ShieldIcon size={15} />
          <span>受控高危操作门控</span>
        </span>
        <span className="chip chip--warn">{approval.target_environment}</span>
      </div>

      <div>
        <h3 className="ask-card-title">{approval.operation}</h3>
        <p className="ask-card-subtitle">
          由 {approval.requested_by} 发起，绑定当前代码快照，批准前不会执行任何生产动作。
        </p>
      </div>

      <dl className="approval-detail-box">
        <div className="approval-kv">
          <dt>绑定制品版本</dt>
          <dd className="mono">{shortHash(approval.artifact_version)}</dd>
        </div>
        <div className="approval-kv">
          <dt>过期时间</dt>
          <dd className="mono-xs">{formatTime(approval.expires_at)}</dd>
        </div>
        <div className="approval-kv">
          <dt>影响说明</dt>
          <dd>{approval.impact}</dd>
        </div>
        <div className="approval-kv">
          <dt>回滚预案</dt>
          <dd>{approval.rollback_plan}</dd>
        </div>
      </dl>

      <div className="approval-inputs">
        <input
          type="text"
          className="input"
          aria-label="审批人"
          placeholder="审批人"
          value={approver}
          onChange={(event) => setApprover(event.target.value)}
          disabled={disabled || submitting}
        />
        <input
          type="text"
          className="input"
          aria-label="审批备注"
          placeholder="审批备注（可选）"
          value={reason}
          onChange={(event) => setReason(event.target.value)}
          disabled={disabled || submitting}
        />
      </div>

      {error ? (
        <span className="field-helper field-helper--error">{error}</span>
      ) : null}

      <div className="card-actions">
        <button
          type="button"
          className="btn btn--danger"
          disabled={disabled || submitting}
          onClick={() => void decide(false)}
        >
          拒绝
        </button>
        <button
          type="button"
          className="btn btn--primary"
          disabled={disabled || submitting}
          onClick={() => void decide(true)}
        >
          <CheckIcon size={14} />
          <span>{submitting ? "正在执行…" : "批准并恢复"}</span>
        </button>
      </div>
    </div>
  );
}

function ActivitySummaryCard({
  detail,
  onSelectBot,
}: {
  detail: ProjectDetailResponse;
  onSelectBot: (instanceId: string) => void;
}) {
  const [expanded, setExpanded] = useState(false);
  const orders = detail.view.work_orders;
  if (orders.length === 0 && detail.specs.length === 0) return null;

  const acceptedCount = orders.filter((o) => o.status === "accepted").length;
  const freshEvidence = detail.evidence.filter(
    (e) => !e.stale && e.snapshot_hash === detail.view.current_snapshot
  );

  return (
    <div className="activity-run">
      <button
        type="button"
        className="activity-run-toggle"
        aria-expanded={expanded}
        onClick={() => setExpanded((prev) => !prev)}
      >
        <span className="activity-run-left">
          <SparkIcon size={14} />
          <span>
            协作执行摘要：规格 v{detail.view.current_spec_version}，
            {acceptedCount}/{orders.length} 工单已接受，
            {freshEvidence.length} 条有效快照证据
          </span>
        </span>
        <ChevronDownIcon size={14} />
      </button>

      {expanded ? (
        <div className="activity-run-body">
          {orders.map((order) => (
            <div key={order.order_id} className="activity-order-row">
              <div className="activity-order-main">
                <BotAvatar
                  roleId={order.role_id}
                  instanceId={order.instance_id}
                  size={20}
                />
                <button
                  type="button"
                  className="header-pill"
                  onClick={() => onSelectBot(order.instance_id)}
                >
                  {order.instance_id}
                </button>
                <span className="roster-preview">{order.goal}</span>
              </div>
              <span
                className={
                  order.status === "accepted"
                    ? "chip chip--ok"
                    : order.status === "blocked"
                    ? "chip chip--bad"
                    : "chip chip--accent"
                }
              >
                {statusLabel(order.status)}
              </span>
            </div>
          ))}
        </div>
      ) : null}
    </div>
  );
}

export function ChatStage({
  config,
  engines,
  detail,
  roles,
  activeBotId,
  drawerOpen,
  streamConnected,
  busy,
  switchDisabled,
  onSwitchWorkspace,
  onOpenSettings,
  onOpenMobileSidebar,
  onToggleDrawer,
  onOpenNewDialog,
  onRefresh,
  onSelectBot,
  onQuickCreate,
  onAnswer,
  onIterate,
  onDecideApproval,
}: ChatStageProps) {
  const [composerText, setComposerText] = useState("");
  const [composerError, setComposerError] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const scrollRef = useRef<HTMLDivElement | null>(null);

  const isPmChannel = !detail || activeBotId === "pm";

  const activeMember = useMemo(() => {
    if (!detail || isPmChannel) return null;
    const fromBrief = detail.brief?.selected_members.find(
      (m) => m.instance_id === activeBotId
    );
    const fromOrder = detail.view.work_orders.find(
      (o) => o.instance_id === activeBotId
    );
    const roleId = fromBrief?.role_id ?? fromOrder?.role_id ?? activeBotId;
    const manifest = roles.find((r) => r.id === roleId) ?? null;
    return { instanceId: activeBotId, roleId, fromBrief, fromOrder, manifest };
  }, [detail, isPmChannel, activeBotId, roles]);

  useEffect(() => {
    const el = scrollRef.current;
    if (el) {
      el.scrollTop = el.scrollHeight;
    }
  }, [
    detail?.messages.length,
    detail?.view.pending_approvals.length,
    detail?.view.status,
    activeBotId,
  ]);

  const status = detail?.view.status ?? "empty";
  const canAnswer = status === "clarifying" || status === "waiting_user";
  const canIterate = status === "completed";
  const canStartNewFromComposer = !detail;

  const composerEnabled =
    !busy &&
    !submitting &&
    ((canStartNewFromComposer && !!engines) ||
      (isPmChannel && !detail?.running && (canAnswer || canIterate)));

  const defaults = defaultHarness(engines);
  const canStartLive = engines?.defaults || engines?.harnesses.some(h => h.authenticated) || config?.llm.configured;

  const composerPlaceholder = !detail
    ? canStartLive
      ? "输入你的简短需求，直接启动多角色 AI 研发团队…"
      : "输入需求体验全角色离线演练，或点上方“+ 任务”选择演示场景…"
    : !isPmChannel
    ? `当前正在查看 ${memberLabel(activeMember?.roleId ?? activeBotId, activeBotId)} 的执行记录，切回 PM 主控室可继续对话…`
    : status === "clarifying"
    ? "回复 PM 的澄清问题，或直接点选上方卡片选项…"
    : status === "waiting_user"
    ? "输入你对冲突方案的最终拍板决定…"
    : status === "completed"
    ? "继续给 PM 发消息，发起下一轮增量改进…"
    : status === "waiting_approval"
    ? "请先在上方审批卡片中批准或拒绝高危操作…"
    : detail.running
    ? "团队正在执行当前阶段，稍候即可交互…"
    : `当前状态：${statusLabel(status)}`;

  async function handleComposerSubmit(event: React.FormEvent) {
    event.preventDefault();
    const text = composerText.trim();
    if (!text || !composerEnabled) return;
    setComposerError("");
    setSubmitting(true);
    try {
      if (!detail) {
        if (canStartLive) {
          await onQuickCreate({
            mode: "live",
            harness_config: defaults,
            workspace_path: config?.workspace,
            user_request: text,
            interactive: true,
            sync: false,
          });
        } else {
          await onQuickCreate({
            mode: "demo",
            demo_scenario: "full_team",
            user_request: text,
            interactive: true,
            sync: false,
          });
        }
      } else if (canAnswer) {
        await onAnswer(text);
      } else if (canIterate) {
        await onIterate(text);
      }
      setComposerText("");
    } catch (err) {
      setComposerError(err instanceof Error ? err.message : "发送失败，请重试");
    } finally {
      setSubmitting(false);
    }
  }

  const headerRoleId = isPmChannel ? "pm" : activeMember?.roleId ?? activeBotId;
  const headerMood: BotMood = !detail
    ? "idle"
    : detail.running
    ? "working"
    : status === "clarifying" ||
      status === "waiting_user" ||
      status === "waiting_approval"
    ? "waiting"
    : status === "blocked"
    ? "alert"
    : "idle";

  const currentActivity = detail?.running && [...detail.events].reverse().find(ev => ev.event_type === "harness.activity");
  const modelPillText =
    detail?.mode === "demo"
      ? `演示 · ${detail.demo_scenario ?? "demo"}`
      : detail || canStartLive
      ? modelLabel(engines, detail?.harness_config ?? defaults, activeMember?.roleId ?? "pm", activeBotId)
      : "离线演示可用";
  const chooseModel = () => {
    if (detail?.mode === "demo") return onOpenNewDialog();
    const bindings = (detail?.harness_config ?? defaults).role_bindings;
    onOpenSettings(bindings[activeBotId] ? activeBotId : activeMember?.roleId ?? "");
  };
  const activeWorkspacePath = detail?.workspace_path || config?.workspace || "";

  const demoScenarios = config?.demo_scenarios ?? [];

  return (
    <section className="main-stage" aria-label="主协作对话画布">
      {/* Grok Bot Top Bar */}
      <header className="stage-header">
        <div className="stage-header-left">
          <button
            type="button"
            className="icon-btn mobile-menu-btn"
            aria-label="打开团队花名册"
            onClick={onOpenMobileSidebar}
          >
            <MenuIcon size={16} />
          </button>
          <BotAvatar
            roleId={headerRoleId}
            instanceId={activeBotId}
            size={28}
            mood={headerMood}
          />
          <div className="stage-title-stack">
            <span className="stage-title">
              {isPmChannel
                ? detail
                  ? detail.title || "PM 主控室"
                  : "开始新的多角色研发协作"
                : memberLabel(activeMember?.roleId ?? activeBotId, activeBotId)}
            </span>
            <span className="stage-subtitle">
              {isPmChannel
                ? detail
                  ? `${statusLabel(detail.view.status)} · ${detail.view.project_id}`
                  : "像发消息一样指挥 PM 与多角色研发团队协同交付"
                : roleLabel(activeMember?.roleId ?? activeBotId)}
            </span>
          </div>
        </div>

        <div className="stage-header-right">
          {!isPmChannel && detail ? (
            <button
              type="button"
              className="header-pill"
              onClick={() => onSelectBot("pm")}
            >
              回到 PM 群聊
            </button>
          ) : null}

          <button
            type="button"
            className="header-pill"
            onClick={onOpenNewDialog}
          >
            <PlusIcon size={13} />
            <span>任务</span>
          </button>

          <button
            type="button"
            className="header-pill"
            title={detail?.mode === "demo" ? "新建任务" : "选择模型"}
            onClick={chooseModel}
          >
            <span>{modelPillText}</span>
          </button>

          <button
            type="button"
            className="icon-btn"
            aria-label="刷新状态"
            title="刷新状态"
            onClick={onRefresh}
          >
            <RefreshIcon size={15} />
          </button>

          {detail ? (
            <button
              type="button"
              className="icon-btn"
              aria-label={drawerOpen ? "收起右侧检查器" : "展开右侧检查器"}
              aria-pressed={drawerOpen}
              title={drawerOpen ? "收起右侧检查器" : "展开右侧检查器"}
              onClick={onToggleDrawer}
            >
              <PanelRightIcon size={16} />
            </button>
          ) : null}
        </div>
      </header>

      {/* Compact 5-step progress rail + separated Code/Prod accounting */}
      {detail ? (
        <div className="step-rail" aria-label="五步研发进度与双账本状态">
          <ol className="step-rail-steps">
            {STEP_LABELS.map((item) => {
              const done =
                detail.view.status === "completed" ||
                item.step < detail.current_step;
              const current =
                detail.view.status !== "completed" &&
                item.step === detail.current_step;
              const warn =
                current &&
                (detail.view.status === "clarifying" ||
                  detail.view.status === "waiting_user" ||
                  detail.view.status === "waiting_approval");
              const bad =
                current &&
                (detail.view.status === "blocked" ||
                  detail.view.status === "reconciling_operation");
              const cls = bad
                ? "step-pill step-pill--bad"
                : warn
                ? "step-pill step-pill--warn"
                : current
                ? "step-pill step-pill--active"
                : done
                ? "step-pill step-pill--done"
                : "step-pill";
              return (
                <li key={item.step} className={cls}>
                  <span className="mono-xs">0{item.step}</span>
                  <span>{item.title}</span>
                </li>
              );
            })}
          </ol>

          <div className="step-rail-right">
            {currentActivity && <span className="chip chip--accent">{activityLabel(currentActivity)}</span>}
            <span
              className={
                detail.view.code_accepted ? "chip chip--ok" : "chip"
              }
            >
              代码验收：{detail.view.code_accepted ? "已通过" : "未完成"}
            </span>
            <span
              className={
                detail.view.deployed_to_production ? "chip chip--ok" : "chip"
              }
            >
              生产部署：{detail.view.deployed_to_production ? "已发布" : "未部署"}
            </span>
            <span className={streamConnected ? "chip chip--accent" : "chip"}>
              {streamConnected ? "SSE 实时" : "同步中"}
            </span>
          </div>
        </div>
      ) : null}

      {/* Main Content Area: Welcome Screen OR Chat Stream */}
      {!detail ? (
        <div className="welcome-stage">
          <BotAvatar roleId="pm" size={62} mood="idle" />
          <h1 className="welcome-title">你好，我是 PM 主协调官</h1>
          <p className="welcome-desc">
            告诉我你想做什么，我会按交付物与风险精准拉起团队成员、先对齐双样例接口契约再施工，并在生产高危操作前停下等你审批。
          </p>

          <div className="starter-grid" aria-label="快捷离线体验场景">
            {demoScenarios.map((item) => (
              <button
                key={item.id}
                type="button"
                className="starter-card"
                disabled={busy}
                onClick={() =>
                  void onQuickCreate({
                    mode: "demo",
                    demo_scenario: item.id,
                    user_request: item.request,
                    interactive: item.supports_interactive,
                    sync: false,
                  })
                }
              >
                <div className="starter-card-head">
                  <span>{item.title}</span>
                  <span
                    className={
                      item.supports_interactive
                        ? "chip chip--accent"
                        : "chip"
                    }
                  >
                    {item.supports_interactive ? "交互问答" : item.id}
                  </span>
                </div>
                <span className="starter-card-desc">{item.description}</span>
              </button>
            ))}
          </div>
        </div>
      ) : isPmChannel ? (
        <div className="chat-scroll" ref={scrollRef}>
          <div className="chat-column">
            {detail.events[0] ? (
              <div className="chat-day-stamp">
                {formatTime(detail.events[0].created_at)}
              </div>
            ) : null}

            {detail.messages.map((msg) => {
              const human = isHumanActor(msg.actor, msg.role);
              const isError = msg.kind === "error";
              const questions = Array.isArray(msg.metadata?.questions)
                ? (msg.metadata.questions as string[])
                : [];
              return (
                <div
                  key={msg.message_id}
                  className={
                    human
                      ? "bubble-row bubble-row--user"
                      : "bubble-row bubble-row--bot"
                  }
                >
                  {!human ? (
                    <div className="bubble-author-row">
                      <BotAvatar
                        roleId={msg.actor === "pm" ? "pm" : "implementer"}
                        instanceId={msg.actor}
                        size={16}
                      />
                      <span>{msg.actor === "pm" ? "PM 主控官" : msg.actor}</span>
                      <span className="mono-xs">
                        {formatTime(msg.created_at)}
                      </span>
                    </div>
                  ) : null}

                  <div
                    className={
                      isError
                        ? "bubble bubble--error"
                        : human
                        ? "bubble bubble--user"
                        : "bubble bubble--bot"
                    }
                  >
                    <div>{msg.content}</div>
                    {questions.length > 0 ? (
                      <ol className="ask-question-items">
                        {questions.map((q, idx) => (
                          <li key={idx}>{q}</li>
                        ))}
                      </ol>
                    ) : null}
                  </div>
                </div>
              );
            })}

            <ActivitySummaryCard detail={detail} onSelectBot={onSelectBot} />

            {canAnswer && !detail.running ? (
              <InlineAskCard
                detail={detail}
                disabled={busy}
                onSubmitAnswer={onAnswer}
              />
            ) : null}

            {detail.view.pending_approvals.map((approval) => (
              <InlineApprovalCard
                key={approval.approval_id}
                approval={approval}
                disabled={detail.running || busy}
                onSubmit={(payload) =>
                  onDecideApproval(approval.approval_id, payload)
                }
              />
            ))}
          </div>
        </div>
      ) : (
        /* Dedicated Member Bot Thread View (when user clicks a teammate in the left roster!) */
        <div className="chat-scroll" ref={scrollRef}>
          <div className="chat-column">
            <div className="chat-day-stamp">
              成员工作轨迹 · {memberLabel(activeMember?.roleId ?? activeBotId, activeBotId)}
            </div>

            {activeMember?.fromBrief ? (
              <div className="bubble-row bubble-row--bot">
                <div className="bubble-author-row">
                  <BotAvatar
                    roleId={activeMember.roleId}
                    instanceId={activeBotId}
                    size={16}
                  />
                  <span>分工职责</span>
                </div>
                <div className="bubble bubble--bot">
                  <div>{activeMember.fromBrief.rationale}</div>
                  {activeMember.fromBrief.write_scope.length > 0 ? (
                    <div className="mono-xs">
                      写入范围：{activeMember.fromBrief.write_scope.join(", ")}
                    </div>
                  ) : (
                    <div className="mono-xs">写入范围：严格只读</div>
                  )}
                </div>
              </div>
            ) : null}

            {detail.proposals
              .filter((p) => p.instance_id === activeBotId)
              .map((proposal, idx) => (
                <div key={idx} className="bubble-row bubble-row--bot">
                  <div className="bubble-author-row">
                    <span>方案草案 · 第 {proposal.round_number} 轮</span>
                  </div>
                  <div className="bubble bubble--bot">
                    {proposal.design_summary}
                  </div>
                </div>
              ))}

            {Object.entries(detail.spec_reviews).flatMap(([version, reviews]) =>
              reviews
                .filter((r) => r.reviewer_instance_id === activeBotId)
                .flatMap((r) =>
                  r.clause_feedbacks.map((fb, idx) => (
                    <div
                      key={`${version}-${fb.clause_id}-${idx}`}
                      className="bubble-row bubble-row--bot"
                    >
                      <div className="bubble-author-row">
                        <span>
                          规格 v{version} 签核 · 条款 {fb.clause_id}
                        </span>
                        <span
                          className={
                            fb.decision === "approve"
                              ? "chip chip--ok"
                              : "chip chip--bad"
                          }
                        >
                          {fb.decision === "approve" ? "同意签核" : "提出异议"}
                        </span>
                      </div>
                      <div className="bubble bubble--bot">
                        <div>{fb.basis_or_conflict}</div>
                        {fb.resolution_condition ? (
                          <div className="ask-card-subtitle">
                            解除条件：{fb.resolution_condition}
                          </div>
                        ) : null}
                      </div>
                    </div>
                  ))
                )
            )}

            {detail.view.work_orders
              .filter((o) => o.instance_id === activeBotId)
              .map((order) => {
                const deliv = [...detail.deliverables]
                  .reverse()
                  .find((d) => d.order_id === order.order_id);
                return (
                  <div key={order.order_id} className="ask-card">
                    <div className="ask-card-kicker">
                      <span className="mono-xs">{order.order_id}</span>
                      <span
                        className={
                          order.status === "accepted"
                            ? "chip chip--ok"
                            : order.status === "blocked"
                            ? "chip chip--bad"
                            : "chip chip--accent"
                        }
                      >
                        {statusLabel(order.status)}
                      </span>
                    </div>
                    <h3 className="ask-card-title">{order.goal}</h3>
                    {order.blocked_reason ? (
                      <p className="ask-card-subtitle">
                        阻断原因：{order.blocked_reason}
                      </p>
                    ) : null}
                    {deliv ? (
                      <>
                        <div className="ask-card-subtitle">
                          改动文件：
                          <span className="mono-xs">
                            {deliv.changed_files.join(", ") || "无文件改动（只读）"}
                          </span>
                        </div>
                        {deliv.self_check_commands.map((cmd, i) => (
                          <pre key={i} className="code-block">
                            {`$ ${cmd.command}\n[exit=${cmd.exit_code} env=${cmd.environment}] ${cmd.stdout_excerpt || cmd.stderr_excerpt}`}
                          </pre>
                        ))}
                      </>
                    ) : null}
                  </div>
                );
              })}

            {detail.evidence
              .filter((e) => e.produced_by === activeBotId)
              .map((ev) => (
                <div key={ev.evidence_id} className="ask-card">
                  <div className="ask-card-kicker">
                    <span className="mono-xs">
                      验证证据 · {shortHash(ev.snapshot_hash)}
                    </span>
                    <span
                      className={
                        ev.stale
                          ? "chip"
                          : ev.passed
                          ? "chip chip--ok"
                          : "chip chip--bad"
                      }
                    >
                      {ev.stale ? "旧快照已失效" : ev.passed ? "验证通过" : "验证失败"}
                    </span>
                  </div>
                  <h3 className="ask-card-title">{ev.summary}</h3>
                  {ev.expected_vs_actual ? (
                    <p className="ask-card-subtitle">{ev.expected_vs_actual}</p>
                  ) : null}
                </div>
              ))}
          </div>
        </div>
      )}

      {/* Grok Bot Floating Bottom Pill Composer */}
      <div className="composer-dock">
        <form className="composer-shell" onSubmit={handleComposerSubmit}>
          {activeWorkspacePath ? (
            <div className="composer-context-bar" aria-label="当前工作区与引擎快捷切换">
              <button
                type="button"
                className="composer-folder-pill"
                disabled={switchDisabled}
                title={`当前目录：${activeWorkspacePath}（点击切换本地路径）`}
                onClick={onSwitchWorkspace}
              >
                <FolderIcon size={13} />
                <span className="composer-folder-name">
                  {basename(activeWorkspacePath)}
                </span>
                <span className="composer-folder-path mono-xs">
                  {activeWorkspacePath}
                </span>
                <ChevronDownIcon size={12} />
              </button>

              <button
                type="button"
                className="composer-engine-pill"
                title={detail?.mode === "demo" ? "新建任务" : "选择模型"}
                onClick={chooseModel}
              >
                <SparkIcon size={12} />
                <span>{modelPillText}</span>
              </button>
            </div>
          ) : null}

          <div className="composer-pill">
            <label htmlFor="grok-composer" className="visually-hidden">
              给 PM 发消息
            </label>
            <textarea
              id="grok-composer"
              rows={1}
              className="composer-textarea"
              placeholder={composerPlaceholder}
              value={composerText}
              onChange={(event) => {
                setComposerText(event.target.value);
                if (composerError) setComposerError("");
              }}
              onKeyDown={(event) => {
                if (event.key === "Enter" && !event.shiftKey) {
                  event.preventDefault();
                  event.currentTarget.form?.requestSubmit();
                }
              }}
              disabled={!composerEnabled}
            />
            <button
              type="submit"
              className="send-circle-btn"
              aria-label="发送消息"
              disabled={!composerEnabled || !composerText.trim()}
            >
              <ArrowUpIcon size={16} />
            </button>
          </div>
          <div
            className={
              composerError
                ? "composer-hint composer-hint--error"
                : "composer-hint"
            }
          >
            <span>
              {composerError ||
                (canAnswer
                  ? "按 Enter 发送答复，主 Agent 会立即收敛规格并推进施工。"
                  : canIterate
                  ? "按 Enter 发送增量指令，仅调度受影响成员并作废旧快照证据。"
                  : !detail
                  ? "按 Enter 直接启动协作，Shift + Enter 换行。"
                  : isPmChannel
                  ? "当前阶段由系统自动推进或等待上方审批卡片确认。"
                  : "点右上角“回到 PM 群聊”继续向主协调官发消息。")}
            </span>
            {detail ? (
              <span className="mono-xs">
                快照 {shortHash(detail.view.current_snapshot)}
              </span>
            ) : null}
          </div>
        </form>
      </div>
    </section>
  );
}
