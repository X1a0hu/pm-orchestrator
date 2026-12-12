import { useEffect, useMemo, useRef, useState } from "react";
import { Paperclip, Square, X } from "lucide-react";
import { stopProject } from "../api/client";
import type {
  Attachment, DialogAction, DialogMode, Turn,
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
  onDialog: (action: DialogAction) => Promise<void>;
  onAnswer: (answer: string) => Promise<void>;
  onIterate: (feedback: string) => Promise<void>;
  onDecideApproval: (
    approvalId: string,
    payload: { approved: boolean; approver: string; reason: string }
  ) => Promise<void>;
}

function TurnActivity({ detail }: { detail: ProjectDetailResponse }) {
  const [now, setNow] = useState(Date.now);
  useEffect(() => {
    if (!detail.running) return;
    const timer = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, [detail.running]);
  let start = detail.events.length - 1;
  while (start >= 0 && !["conversation.started", "plan.confirmed", "project.started"].includes(detail.events[start].event_type)) start--;
  if (start < 0) return detail.running ? <div className="turn-progress">正在连接…</div> : null;
  const events = detail.events.slice(start);
  const end = detail.running ? now : Date.parse(events[events.length - 1].created_at);
  const elapsed = Math.max(0, Math.round((end - Date.parse(events[0].created_at)) / 1000));
  const lines = events.map(e => {
    switch (e.event_type) {
      case "conversation.started": return "PM 收到消息";
      case "conversation.indexed": return "已查看项目目录 · " + e.payload.count + " 个文件";
      case "conversation.read": return "已读取 " + e.payload.path;
      case "consult.started": return "正在咨询" + roleLabel(e.actor);
      case "consult.completed": return roleLabel(e.actor) + "已回复";
      case "consult.failed": return roleLabel(e.actor) + "暂时不可用";
      case "conversation.synthesizing": return "正在汇总建议";
      case "harness.activity": return activityLabel(e);
      case "team.selected": return "已组建团队";
      case "project.stopped": return "已停止";
      case "project.error": return "本轮未完成";
      case "work.created": return "已分派工单 · " + e.actor;
      default: return "";
    }
  }).filter(Boolean);
  if (!lines.length) return null;
  return <details className="turn-progress">
    <summary>{detail.running ? lines[lines.length - 1] : "本轮活动"} · {elapsed}s</summary>
    {lines.map((line, i) => <div key={i}>{line}</div>)}
  </details>;
}

async function attachment(file: File): Promise<Attachment> {
  const image = ["image/jpeg", "image/png", "image/webp"].includes(file.type);
  if (file.size > (image ? 2097152 : 32768)) throw Error("图片上限 2 MB，文本文件上限 32 KB");
  const data = new Uint8Array(await file.arrayBuffer());
  if (!image) new TextDecoder("utf-8", {fatal: true}).decode(data);
  let content = "";
  for (let i = 0; i < data.length; i += 8192) content += String.fromCharCode(...data.subarray(i, i+8192));
  return {name: file.name, mime: image ? file.type : "text/plain", data: btoa(content)};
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
  onDialog,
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
  const live = detail?.mode !== "demo";
  const [selectedMode, setSelectedMode] = useState<DialogMode | null>(null);
  const mode = selectedMode ?? (detail?.workflow.mode === "plan" ? "plan" : "chat");
  const executing = detail?.workflow.mode === "execute";
  const plan = detail?.workflow.mode === "plan" && status === "plan" ? detail.workflow.plan : null;
  const [confirming, setConfirming] = useState("");
  const [files, setFiles] = useState<Attachment[]>([]);
  const [queue, setQueue] = useState<Turn[]>([]);
  const [stopping, setStopping] = useState(false);
  const fileRef = useRef<HTMLInputElement>(null);
  const composerEnabled = !busy && !submitting && isPmChannel &&
    (!detail ? !!engines : live ? !["waiting_approval","reconciling_operation"].includes(status)
      : !detail.running && (canAnswer || canIterate));

  useEffect(() => {
    if (detail?.running) return;
    setStopping(false);
    if (!detail || !composerEnabled || !queue.length || composerError) return;
    const next = queue[0];
    setSubmitting(true);
    void onDialog(next).then(() => setQueue(items => items.slice(1)))
      .catch(err => setComposerError(err.message)).finally(() => setSubmitting(false));
  }, [detail?.running, composerEnabled, queue, composerError]);

  async function stop() {
    if (!detail) return;
    setStopping(true);
    setQueue([]);
    try { await stopProject(detail.view.project_id); }
    catch (err) { setComposerError(String(err)); setStopping(false); }
  }

  async function confirmPlan() {
    if (!plan || detail?.running || confirming !== plan.token) return;
    setSubmitting(true);
    setComposerError("");
    try { await onDialog({plan}); setSelectedMode("chat"); }
    catch (err) { setComposerError(String(err)); }
    finally { setSubmitting(false); setConfirming(""); }
  }

  const defaults = defaultHarness(engines);
  const canStartLive = engines?.defaults || engines?.harnesses.some(h => h.authenticated) || config?.llm.configured;

  const composerPlaceholder = !isPmChannel ? "回到 PM 继续对话" :
    status === "waiting_approval" ? "等待审批" : detail?.running ? "补充消息，排队发送…" :
    live ? (mode === "plan" ? "描述目标或调整计划…" : "和 PM 聊聊你的想法…") : "回复 PM…";

  async function handleComposerSubmit(event: React.FormEvent) {
    event.preventDefault();
    const text = composerText.trim() || (files.length ? "请查看附件" : "");
    if (!text || !composerEnabled) return;
    setComposerError("");
    setSubmitting(true);
    try {
      if (!detail) {
        if (canStartLive) {
          await onQuickCreate({
            mode: "live",
            workflow: mode, attachments: files,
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
      } else if (live) {
        const turn = {text, mode, attachments: files};
        if (detail.running) setQueue(items => [...items, turn]);
        else await onDialog(turn);
      } else if (canAnswer) {
        await onAnswer(text);
      } else if (canIterate) {
        await onIterate(text);
      }
      setComposerText("");
      setFiles([]);
      setConfirming("");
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
                  ? executing ? statusLabel(status) : mode === "chat" ? "对话" : "规划"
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
      {detail && executing ? (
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
                    <div>{isError ? "本轮未完成，详情见右侧执行日志。" : msg.kind === "decision_needed"
                      ? questions[0] || "团队未能完成评审，已暂停执行。" : msg.content}</div>
                    {Array.isArray(msg.metadata.attachments) && <small>{msg.metadata.attachments.join(" · ")}</small>}
                    {msg.kind === "plan" && <div className="plan-scope">
                      计划 v{String(msg.metadata.revision)} · 写入范围：{String(msg.metadata.scope)}
                    </div>}
                    {!detail.running && msg === detail.messages[detail.messages.length - 1] &&
                      Array.isArray(msg.metadata.choices) && <div className="dialog-options">
                        {msg.metadata.choices.map((option: string) =>
                          <button type="button" className="btn" key={option} onClick={() => setComposerText(option)}>{option}</button>)}
                      </div>}
                  </div>
                </div>
              );
            })}

            {(executing || detail.events.some(e => e.event_type === "conversation.started")) && <TurnActivity detail={detail} />}
            {executing && detail.view.work_orders.length > 0 && <ActivitySummaryCard detail={detail} onSelectBot={onSelectBot} />}
            {plan && !detail.running && <div className="dialog-options">
              <button className="btn" onClick={() => {
                setSelectedMode("plan"); setComposerText(plan.content); setConfirming("");
              }}>编辑计划</button>
              <button className="btn btn--primary" disabled={!!composerText || !!files.length || submitting}
                onClick={() => setConfirming(plan.token)}>执行计划 v{plan.revision}</button>
            </div>}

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

          {queue.map((item,i) => <div className="pending-turn" key={i}>
            <span>排队中 · {item.text}</span>
            <button type="button" className="icon-btn" title="取消排队" onClick={() => setQueue(items => items.filter((_,n) => i !== n))}><X size={14}/></button>
          </div>)}
          {plan && confirming === plan.token && !detail?.running && <div className="execution-confirm">
            <strong>确认执行计划 v{plan.revision}？</strong>
            <div>允许写入：{plan.write_scope.join("、")} · 快照 {shortHash(plan.snapshot)}</div>
            <div className="dialog-options">
              <button type="button" className="btn" onClick={() => setConfirming("")}>取消</button>
              <button type="button" className="btn btn--primary" disabled={submitting || !!composerText || !!files.length} onClick={confirmPlan}>确认执行</button>
            </div>
          </div>}
          <div className="composer-pill">
            {files.map((file,i) => <button type="button" className="btn" key={i}
              onClick={() => setFiles(items => items.filter((_,n) => i !== n))}>{file.name}<X size={14}/></button>)}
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
                if (event.key === "Enter" && !event.shiftKey && !event.nativeEvent.isComposing) {
                  event.preventDefault();
                  event.currentTarget.form?.requestSubmit();
                }
              }}
              disabled={!composerEnabled}
            />
            <div className="composer-toolbar">
            {live && isPmChannel && (detail || canStartLive) && <>
              <input ref={fileRef} hidden type="file" multiple accept="image/png,image/jpeg,image/webp,text/*,.json,.md,.ts,.tsx,.py,.csv"
                onChange={async e => {
                  const added = Array.from(e.target.files ?? []);
                  e.target.value = "";
                  if (added.length + files.length > 3) return setComposerError("最多添加 3 个附件");
                  try {
                    const loaded = await Promise.all(added.map(attachment));
                    setFiles(items => [...items, ...loaded]); setComposerError("");
                  } catch (err) { setComposerError(String(err)); }
                }}/>
              <button type="button" className="icon-btn" title="添加图片或文本文件" disabled={!composerEnabled} onClick={() => fileRef.current?.click()}><Paperclip size={16}/></button>
              <div className="dialog-modes" aria-label="工作模式">
                {(["chat", "plan"] as const).map(id => <button key={id} type="button" aria-pressed={mode === id && !(executing && detail?.running)}
                  onClick={() => {setSelectedMode(id); setConfirming("");}}>{id === "chat" ? "对话" : "规划"}</button>)}
                <button type="button" aria-pressed={!!executing && !!detail?.running} disabled={!plan || !!detail?.running || !!composerText || !!files.length}
                  title={plan ? "确认计划与写入范围" : "需要可执行的计划"} onClick={() => plan && setConfirming(plan.token)}>执行</button>
              </div>
            </>}
            <div className="toolbar-spacer"/>
            {detail?.running && live && <button type="button" className="icon-btn" title="停止并清空排队消息" aria-label="停止执行" disabled={stopping} onClick={stop}>
              <Square size={15} fill="currentColor"/>
            </button>}
            <button
              type="submit"
              className="send-circle-btn"
              aria-label={detail?.running ? "排队发送" : "发送消息"}
              disabled={!composerEnabled || (!composerText.trim() && !files.length)}
            >
              <ArrowUpIcon size={16} />
            </button>
            </div>
          </div>
          {composerError && <div role="alert" className="composer-hint composer-hint--error">{composerError}</div>}
        </form>
      </div>
    </section>
  );
}
