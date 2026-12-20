import { useEffect, useMemo, useRef, useState } from "react";
import { ArrowDown, ArrowLeft, CheckCircle2, ChevronDown, Network, Paperclip, Play, Square, X } from "lucide-react";
import { stopProject } from "../api/client";
import { currentOrders, resumeLabel } from "../utils/progress";
import { automaticHint, creationOptions, deliveryHint, deliveryInfo, type ComposerMode } from "../utils/delivery";
import { ActivitySummaryCard, ExecutionProgress, TurnActivity } from "./ChatActivity";
import { InlineApprovalCard } from "./InlineApprovalCard";
import { MemberThread } from "./MemberThread";
import { ReworkCard } from "./ReworkCard";
import { AgentMessage } from "./AgentMessage";
import type {
  Attachment, DialogAction, Turn,
  ConfigResponse,
  CreateProjectPayload,
  HarnessesResponse,
  ProjectDetailResponse,
} from "../types/api";
import {
  STEP_LABELS,
  defaultHarness,
  modelLabel,
  formatTime,
  isHumanActor,
  memberLabel,
  shortHash,
  statusLabel,
} from "../utils/format";
import { BotAvatar, type BotMood } from "./BotAvatar";
import {
  ArrowUpIcon,
  ChevronDownIcon,
  FolderIcon,
  MenuIcon,
  PanelRightIcon,
  PlusIcon,
  RefreshIcon,
  SparkIcon,
} from "./Icons";

const LIVE_STEPS = [
  {step: 3, title: "准备"},
  {step: 4, title: "执行"},
  {step: 5, title: "验收"},
];
const LIGHTWEIGHT_STEPS = [
  {step: 3, title: "准备"},
  {step: 4, title: "直接执行"},
  {step: 5, title: "完成"},
];

function basename(path: string): string {
  return path.split(/[\\/]/).filter(Boolean).pop() || path;
}

function ReviewSummary({text, detail}: {text: string; detail: ProjectDetailResponse}) {
  const latest = detail.view.latest_review?.summary === text;
  const orders = latest ? currentOrders(detail) : [];
  const byOrder = new Map(detail.deliverables.map(d => [d.order_id, d]));
  const results = orders.map(o => byOrder.get(o.order_id));
  const files = new Set(results.flatMap(d => d?.changed_files ?? []));
  // Keep the full original report, including verification caveats, in the disclosure.
  const summary = results.length === 1 && results[0]?.summary;
  const preview = summary && text.includes(summary) && summary.match(/^[^。\n]{1,160}。/)?.[0];
  return <div className="review-summary">
    <strong><CheckCircle2 size={16} aria-hidden/>代码已验收{files.size > 0 && <> · 变更 {files.size} 个文件</>}</strong>
    {preview && <AgentMessage text={preview}/>}
    <details><summary>完整执行记录<ChevronDown size={14} aria-hidden/></summary>
      <AgentMessage text={text}/>
    </details>
  </div>;
}

interface ChatStageProps {
  config: ConfigResponse | null;
  engines: HarnessesResponse | null;
  detail: ProjectDetailResponse | null;
  activeBotId: string;
  drawerOpen: boolean;
  streamConnected: boolean;
  busy: boolean;
  switchDisabled: boolean;
  onSwitchWorkspace: () => void;
  onOpenSettings: (role: string) => void;
  onConfigureEngines: () => void;
  onOpenMobileSidebar: () => void;
  onOpenBoard: () => void;
  hidden: boolean;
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

async function attachment(file: File): Promise<Attachment> {
  const image = ["image/jpeg", "image/png", "image/webp"].includes(file.type);
  if (file.size > (image ? 2097152 : 32768)) throw Error("图片上限 2 MB，文本文件上限 32 KB");
  const data = new Uint8Array(await file.arrayBuffer());
  if (!image) new TextDecoder("utf-8", {fatal: true}).decode(data);
  let content = "";
  for (let i = 0; i < data.length; i += 8192) content += String.fromCharCode(...data.subarray(i, i+8192));
  return {name: file.name, mime: image ? file.type : "text/plain", data: btoa(content)};
}

export function ChatStage({
  config,
  engines,
  detail,
  activeBotId,
  drawerOpen,
  streamConnected,
  busy,
  switchDisabled,
  onSwitchWorkspace,
  onOpenSettings,
  onConfigureEngines,
  onOpenMobileSidebar,
  onOpenBoard,
  hidden,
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
    const fromOrder = currentOrders(detail).find(
      (o) => o.instance_id === activeBotId
    );
    const roleId = fromBrief?.role_id ?? fromOrder?.role_id ?? activeBotId;
    return { roleId, fromBrief };
  }, [detail, isPmChannel, activeBotId]);

  const followBottom = useRef(true);
  const [unread, setUnread] = useState(false);
  function showLatest() {
    const el = scrollRef.current;
    if (el) el.scrollTop = el.scrollHeight;
    followBottom.current = true;
    setUnread(false);
  }

  useEffect(() => {
    if (hidden || !scrollRef.current) return;
    if (isPmChannel) showLatest();
    else scrollRef.current.scrollTop = 0;
  }, [activeBotId, hidden, isPmChannel, detail?.view.project_id]);

  useEffect(() => {
    if (hidden || !isPmChannel) return;
    if (followBottom.current) showLatest();
    else setUnread(true);
  }, [detail?.messages.length, detail?.view.pending_approvals.length, detail?.events.at(-1)?.seq,
      detail?.view.status, detail?.delivery?.status, detail?.running, isPmChannel, hidden]);

  const status = detail?.view.status ?? "empty";
  const canAnswer = status === "clarifying" || status === "waiting_user";
  const canIterate = status === "completed";
  const live = detail?.mode !== "demo";
  const workOrdersEnabled = config?.features?.work_orders_enabled ?? true;
  const devopsEnabled = config?.features?.devops_enabled ?? true;
  const qaEnabled = config?.features?.qa_enabled ?? true;
  const securityEnabled = config?.features?.security_enabled ?? true;
  const docsEnabled = config?.features?.docs_enabled ?? true;
  const lightweight = live && !workOrdersEnabled;
  const disabledModuleNames = [
    !devopsEnabled && "运维",
    !qaEnabled && "测试",
    !securityEnabled && "安全审查",
    !docsEnabled && "文档",
    !workOrdersEnabled && "工单返工",
  ].filter(Boolean) as string[];
  const [selectedMode, setSelectedMode] = useState<ComposerMode | null>(null);
  const [reworkLimit, setReworkLimit] = useState(5);
  const executing = !!detail?.executing;
  const resumePhase = detail?.resume_available ? resumeLabel(detail) : "";
  const discussing = !!detail?.discussing;
  const deliveryEnabled = live && (detail ? !!detail.auto_delivery_enabled : !!config?.auto_delivery_enabled);
  const delivery = detail && deliveryInfo(detail);
  const delivering = !!delivery && detail?.delivery?.status === "running";
  const releaseStep = deliveryEnabled && lightweight;
  const approvalPending = !!detail?.view.pending_approvals.length || ["waiting_approval", "reconciling_operation"].includes(status);
  const scopeLocked = live && (executing || delivering || approvalPending);
  const planning = executing && detail?.workflow.mode === "plan" && status === "plan";
  const executionView = !planning && (detail?.workflow.mode === "execute" || scopeLocked);
  const hasConfirmedPlan = scopeLocked || detail?.events.some(e => e.event_type === "plan.confirmed");
  const replan = executionView && !scopeLocked && !resumePhase && ["blocked", "stopped"].includes(status);
  const planLabel = hasConfirmedPlan ? "下一版计划" : "计划";
  const plan = detail?.workflow.mode === "plan" && status === "plan" ? detail.workflow.plan : null;
  const confirmationRef = useRef<HTMLDivElement>(null);
  const [files, setFiles] = useState<Attachment[]>([]);
  const [readingFiles, setReadingFiles] = useState(false);
  const [queue, setQueue] = useState<Turn[]>([]);
  const [queueError, setQueueError] = useState("");
  const autoAvailable = deliveryEnabled && !scopeLocked && !discussing && !detail?.running &&
    !detail?.workspace_busy && !queue.length;
  const mode = scopeLocked || (selectedMode === "auto" && !autoAvailable) ? "chat" :
    selectedMode ?? (!detail || detail.workflow.mode === "plan" ? "plan" : "chat");
  useEffect(() => {
    if (!autoAvailable && selectedMode === "auto") setSelectedMode(null);
  }, [autoAvailable, selectedMode]);
  const [stoppingExecution, setStoppingExecution] = useState(false);
  const [stoppingDiscussion, setStoppingDiscussion] = useState(false);
  const fileRef = useRef<HTMLInputElement>(null);
  const composerEnabled = !busy && !submitting && !readingFiles && !stoppingDiscussion && isPmChannel &&
    (!detail ? !!config : live || (!detail.running && (canAnswer || canIterate)));
  const hasDraft = !!composerText.trim() || !!files.length;
  const canManagePlan = !!detail && live && composerEnabled && !scopeLocked && !detail.running && !queue.length;
  const canExecute = canManagePlan && !!plan && !hasDraft && !detail?.workspace_busy;
  const canDeliver = canManagePlan && !!delivery?.action && !detail?.workspace_busy && !discussing;

  useEffect(() => { if (!executing) setStoppingExecution(false); }, [executing]);
  useEffect(() => { if (!discussing) setStoppingDiscussion(false); }, [discussing]);
  useEffect(() => {
    if (discussing) return;
    if (!detail || !composerEnabled || !queue.length || queueError) return;
    const next = queue[0];
    if (scopeLocked && next.mode === "plan") return;
    setSubmitting(true);
    void onDialog(next).then(() => setQueue(items => items.filter(item => item !== next)))
      .catch(err => setQueueError(err instanceof Error ? err.message : "发送失败"))
      .finally(() => setSubmitting(false));
  }, [discussing, scopeLocked, composerEnabled, queue, queueError]);

  async function stop(lane: "execution" | "discussion") {
    if (!detail) return;
    const setStopping = lane === "execution" ? setStoppingExecution : setStoppingDiscussion;
    setStopping(true);
    try {
      const result = await stopProject(detail.view.project_id, lane);
      if (lane === "discussion") {
        setQueue([]);
        setQueueError("");
      }
      if (!result.stopping) { setStopping(false); onRefresh(); }
    }
    catch (err) { setComposerError(String(err)); setStopping(false); }
  }

  async function confirmPlan() {
    if (!plan || !canExecute) return;
    setSubmitting(true);
    setComposerError("");
    try {
      await onDialog(workOrdersEnabled ? {plan, rework_limit: reworkLimit} : {plan});
      setSelectedMode("chat");
    }
    catch (err) { setComposerError(String(err)); }
    finally { setSubmitting(false); }
  }

  async function resumeExecution() {
    if (!detail?.resume_available || !canManagePlan) return;
    setSubmitting(true);
    setComposerError("");
    try { await onDialog({resume: true}); setSelectedMode("chat"); }
    catch (err) { setComposerError(String(err)); }
    finally { setSubmitting(false); }
  }

  async function deliverAcceptedVersion() {
    if (!canDeliver) return;
    setSubmitting(true);
    setComposerError("");
    try {
      await onDialog({deliver: true});
    } catch (err) {
      setComposerError(err instanceof Error ? err.message : "交付请求失败，请刷新后核对状态");
    } finally {
      setSubmitting(false);
    }
  }

  const defaults = defaultHarness(engines);
  const canStartLive = engines?.defaults || engines?.harnesses.some(h => h.authenticated) || config?.llm.configured;
  const needsSetup = !detail && (!engines || !canStartLive);
  const shouldQueue = discussing || queue.length > 0;

  const composerPlaceholder = needsSetup ? "输入需求，配置引擎后发送，或选择上方离线演练…" : !isPmChannel ? "回到 PM 继续对话" : !live ? "回复 PM…" :
    mode === "auto" ? "描述本次需求，发送后自动开工…" :
    shouldQueue ? "补充消息，排队发送…" : mode === "plan" ?
      plan ? "调整计划…" : hasConfirmedPlan ? "下一版想做什么？" : "用一句话描述你的想法…" :
    hasConfirmedPlan ? "和 PM 讨论下一版的改进…" : "和 PM 聊聊你的想法…";

  async function sendMessage(generatePlan = false) {
    if (generatePlan && !canManagePlan) return;
    if (mode === "auto" && (!autoAvailable || generatePlan || !composerText.trim())) return;
    const text = composerText.trim() || (generatePlan
      ? replan ? "请核对上次未完成的原因和当前文件，保留已完成的改动，重新规划剩余工作。"
        : hasConfirmedPlan ? "请根据后续讨论和补充需求，整理下一版方案。" : "请根据已有讨论生成最小可行计划。"
      : files.length ? "请查看附件" : "");
    if (!text || !composerEnabled) return;
    setComposerError("");
    setSubmitting(true);
    try {
      if (!detail) {
        if (needsSetup) {
          onConfigureEngines();
          return;
        }
        await onQuickCreate({
          mode: "live",
          ...creationOptions(mode), attachments: files,
          harness_config: defaults,
          workspace_path: config?.workspace,
          user_request: text,
          interactive: true,
          sync: false,
        });
      } else if (live) {
        if (mode === "auto") {
          // Never queue or replay an authorization to edit and publish.
          setSelectedMode("chat");
          await onDialog({text, mode: "plan", auto_execute: true, attachments: files});
        } else {
          const turn: Turn = {text, mode: generatePlan ? "plan" : mode, attachments: files};
          if (shouldQueue) setQueue(items => [...items, turn]);
          else await onDialog(turn);
        }
        if (generatePlan) setSelectedMode("plan");
      } else if (canAnswer) {
        await onAnswer(text);
      } else if (canIterate) {
        await onIterate(text);
      }
      showLatest();
      setComposerText("");
      setFiles([]);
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

  const modelPillText =
    detail?.mode === "demo"
      ? `演示 · ${detail.demo_scenario ?? "demo"}`
      : detail || canStartLive
      ? modelLabel(engines, detail?.harness_config ?? defaults, activeMember?.roleId ?? "pm", activeBotId)
      : "配置引擎";
  const chooseModel = () => {
    if (needsSetup) return onConfigureEngines();
    if (detail?.mode === "demo") return onOpenNewDialog();
    const bindings = (detail?.harness_config ?? defaults).role_bindings;
    onOpenSettings(bindings[activeBotId] ? activeBotId : activeMember?.roleId ?? "");
  };
  const activeWorkspacePath = detail?.workspace_path || config?.workspace || "";

  const demoScenarios = config?.demo_scenarios ?? [];

  return (
    <section className={`main-stage chat-stage${isPmChannel ? "" : " is-member"}`} aria-label="主协作对话画布" style={hidden ? {display: "none"} : undefined}>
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
                  ? detail.title || detail.view.user_request || "PM 主控室"
                  : "新会话"
                : memberLabel(activeMember?.roleId ?? activeBotId, activeBotId)}
            </span>
            <span className="stage-subtitle">
              {isPmChannel
                ? detail
                  ? planning ? "PM 正在规划" : executionView ? delivery?.title ?? statusLabel(status) : mode === "auto" ? "自动交付" : mode === "chat" ? "对话" : planLabel
                  : mode === "auto" ? "自动交付" : mode === "plan" ? planLabel : "对话"
                : detail?.title || detail?.view.user_request || "成员工作记录"}
            </span>
          </div>
        </div>

        <div className="stage-header-right">
          {detail && <button type="button" className="icon-btn" aria-label="打开智能看板"
            title="智能看板" onClick={onOpenBoard}><Network size={16} /></button>}
          {!isPmChannel && detail ? (
            <button
              type="button"
              className="header-pill back-to-pm" aria-label="回到 PM 对话"
              onClick={() => onSelectBot("pm")}
            >
              <ArrowLeft size={14} aria-hidden/>PM
            </button>
          ) : null}

          <button
            type="button"
            className="header-pill new-task" aria-label="新建任务"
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

      {/* Keep the five internal stages visible in the teaching scenarios. */}
      {detail && executionView ? (
        <div className="step-rail" aria-label="研发进度与交付状态">
          <ol className="step-rail-steps">
            {(live ? (lightweight ? LIGHTWEIGHT_STEPS : LIVE_STEPS) : STEP_LABELS).map((item, index) => {
              const release = releaseStep && item.step === 5;
              const done = release ? detail.delivery?.status === "completed" || detail.view.deployed_to_production
                : status === "completed" || item.step < detail.current_step;
              const current = !done && (index === 0 || item.step === detail.current_step || (release && status === "completed"));
              const warn =
                current &&
                (detail.view.status === "clarifying" ||
                  detail.view.status === "waiting_user" ||
                  detail.view.status === "waiting_approval");
              const bad =
                current &&
                ((release && detail.delivery?.status === "failed") || detail.view.status === "blocked" ||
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
                <li key={item.step} className={cls} aria-current={current ? "step" : undefined}>
                  <span className="mono-xs">0{index + 1}</span>
                  <span>{release ? "测试与发布" : item.title}</span>
                </li>
              );
            })}
          </ol>

          <div className="step-rail-right">
            <span
              className={
                detail.view.code_accepted ? "chip chip--ok" : "chip"
              }
            >
              {lightweight
                ? (detail.view.code_accepted ? "代码已完成" : executing ? "研发进行中" : "代码未完成")
                : `代码验收：${detail.view.code_accepted ? "已通过" : "未完成"}`}
            </span>
            {(deliveryEnabled || devopsEnabled || detail.view.deployed_to_production || !live) && (
              <span
                className={
                  detail.view.deployed_to_production ? "chip chip--ok" : "chip"
                }
              >
                生产部署：{detail.view.deployed_to_production ? "已发布" : "未部署"}
              </span>
            )}
            <span className={streamConnected ? "chip chip--accent" : "chip"}>
              {streamConnected ? "已同步" : "同步中"}
            </span>
          </div>
        </div>
      ) : null}

      {/* Main Content Area: Welcome Screen OR Chat Stream */}
      {!detail ? (
        <div className="welcome-stage">
          <BotAvatar roleId="pm" size={62} mood="idle" />
          <h1 className="welcome-title">想让项目经理帮你做什么？</h1>

          <div className="starter-grid" aria-label="快捷离线体验场景">
            {demoScenarios.map((item) => (
              <button
                key={item.id}
                type="button"
                className="starter-card"
                disabled={busy}
                onClick={() => {
                  setComposerError("");
                  void onQuickCreate({
                    mode: "demo",
                    demo_scenario: item.id,
                    user_request: item.request,
                    interactive: item.supports_interactive,
                    sync: false,
                  }).catch(err => setComposerError(err instanceof Error ? err.message : "启动演示失败"));
                }}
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
                    离线演练
                  </span>
                </div>
                <span className="starter-card-desc">{item.description}</span>
              </button>
            ))}
          </div>
        </div>
      ) : isPmChannel ? (
        <div className="chat-scroll" ref={scrollRef} onScroll={event => {
          const el = event.currentTarget;
          followBottom.current = el.scrollHeight - el.scrollTop - el.clientHeight < 64;
          if (followBottom.current) setUnread(false);
        }}>
          <div className="chat-column">
            {detail.events[0] ? (
              <div className="chat-day-stamp">
                {formatTime(detail.events[0].created_at)}
              </div>
            ) : null}

            {detail.messages.map((msg, index) => {
              // Keep past notices in history when another turn moves the release card away.
              if (delivery && !planning && index === detail.messages.length - 1 && msg.role === "system" &&
                  ["status", "error"].includes(msg.kind) && msg.content === detail.delivery?.summary) return null;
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
                      <span>{msg.actor === "pm" ? "PM" : msg.actor === "system" ? "系统" : msg.actor}</span>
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
                        : msg.kind === "plan" ? "bubble bubble--bot plan-document" : "bubble bubble--bot"
                    }
                  >
                    {human || isError ? <div>{msg.content}</div> :
                      msg.kind === "review_summary" && msg.metadata.lightweight && msg.metadata.code_accepted && msg.content.length > 220
                        ? <ReviewSummary text={msg.content} detail={detail}/>
                        : <AgentMessage text={msg.content || questions.join("\n")} />}
                    {Array.isArray(msg.metadata.attachments) && <small>{msg.metadata.attachments.join(" · ")}</small>}
                    {msg.kind === "plan" && msg.metadata.revision !== plan?.revision && Array.isArray(msg.metadata.scope) && <div className="plan-scope">
                      方案 v{String(msg.metadata.revision)} · 写入范围：{msg.metadata.scope.join("、")}
                    </div>}
                    {!discussing && msg === detail.messages[detail.messages.length - 1] &&
                      Array.isArray(msg.metadata.choices) && <div className="dialog-options">
                        {msg.metadata.choices.map((option: string) =>
                          <button type="button" className="btn" key={option} onClick={() => setComposerText(option)}>{option}</button>)}
                      </div>}
                  </div>
                </div>
              );
            })}

            <TurnActivity detail={detail} connected={streamConnected} onExpand={() => { followBottom.current = false; }} />
            {executionView && detail.view.work_orders.length > 0 && (
              <ActivitySummaryCard detail={detail} lightweight={lightweight} onSelectBot={onSelectBot} />
            )}
            {delivery && !planning && <section className="delivery-card" aria-label="自动交付状态"
              data-status={detail.delivery?.status ?? "pending"}>
              <div role="status" aria-atomic="true">
                <strong>{delivery.title}</strong>
                {detail.delivery?.commit && <code title={detail.delivery.commit}>提交 {detail.delivery.commit.slice(0, 8)}</code>}
                {detail.delivery?.summary && <p>{detail.delivery.summary}</p>}
              </div>
              {delivery.action && <div className="delivery-actions">
                <span>测试、部署并推送已验收的版本</span>
                <button type="button" className="btn" disabled={!canDeliver}
                  onClick={deliverAcceptedVersion}>{delivery.action}</button>
              </div>}
            </section>}
            {detail.workflow.follow_up && <details className="next-ideas">
              <summary>下一版备忘</summary>
              <AgentMessage text={detail.workflow.follow_up} />
            </details>}
            {plan && !detail.running && <div key={plan.token} ref={confirmationRef} className="execution-confirm">
              <strong>{planLabel} v{plan.revision} · 快照 {shortHash(plan.snapshot)}</strong>
              <div>允许写入：{plan.write_scope.join("、")}</div>
              {deliveryEnabled && <div className="delivery-note">{deliveryHint}</div>}
              {workOrdersEnabled ? (
                <label className="rework-row">每单自动返工上限
                  <select className="select" value={reworkLimit} disabled={submitting}
                    onChange={e => setReworkLimit(Number(e.target.value))}>
                    {Array.from({length: 20}, (_, i) => <option key={i} value={i+1}>{i+1} 次</option>)}
                  </select>
                  <span>连续两次验收无改善会提前暂停</span>
                </label>
              ) : (
                <div className="field-helper">
                  轻量直接执行模式（已停用{disabledModuleNames.join("、")}，确认后直接写入允许范围）
                </div>
              )}
              <div className="dialog-options">
                <button type="button" className="btn" disabled={!canExecute} onClick={() => {
                  setSelectedMode("plan"); setComposerText(plan.content);
                }}>编辑计划</button>
                <button type="button" className="btn btn--primary" disabled={!canExecute} onClick={confirmPlan}>确认并开工</button>
              </div>
            </div>}

            {live && workOrdersEnabled && <ReworkCard detail={detail} disabled={!canManagePlan}
              onGrant={extra_rework => onDialog({resume: true, extra_rework})} />}
            {detail.view.pending_approvals.map((approval) => (
              <InlineApprovalCard
                key={approval.approval_id}
                approval={approval}
                disabled={executing || busy || submitting}
                onSubmit={(payload) =>
                  onDecideApproval(approval.approval_id, payload)
                }
              />
            ))}
          </div>
        </div>
      ) : (
        <div className="chat-scroll" ref={scrollRef}>
          <MemberThread detail={detail} activeBotId={activeBotId} activeMember={activeMember} connected={streamConnected} />
        </div>
      )}

      {isPmChannel && <div className="composer-dock">
        {unread && <button type="button" className="jump-latest" onClick={showLatest}>
          <ArrowDown size={14} aria-hidden/>有新进展，回到最新
        </button>}
        <form className="composer-shell" onSubmit={event => { event.preventDefault(); void sendMessage(); }}>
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
                title={detail?.mode === "demo" ? "新建任务" : "选择模型 · " + modelPillText}
                onClick={chooseModel}
              >
                <SparkIcon size={12} />
                <span>{modelPillText}</span>
              </button>
            </div>
          ) : null}

          {detail && scopeLocked && isPmChannel && <div className="execution-strip">
            {planning ? <strong>正在规划本次任务</strong> : delivering ? <strong>{delivery?.title}</strong> :
              executing ? <ExecutionProgress detail={detail} lightweight={lightweight}/> : <span>{statusLabel(status)}</span>}
            {executing && <button type="button" title="停止施工，保留对话" aria-label="停止施工"
              disabled={stoppingExecution} onClick={() => void stop("execution")}>
              <Square size={12} fill="currentColor"/>{stoppingExecution ? "正在停止" : "停止施工"}
            </button>}
          </div>}
          {isPmChannel && live && detail?.workspace_busy && !detail.running &&
            <div className="execution-strip" role="status">工作区正忙，空闲后会自动刷新。</div>}
          {isPmChannel && live && detail?.resume_available && !approvalPending && !detail.running &&
            <div className="execution-strip">
              <span>{resumePhase}已暂停 · 可从断点继续</span>
              <button type="button" className="resume-execution" disabled={!canManagePlan}
                onClick={() => void resumeExecution()}><Play size={13} />继续{resumePhase}</button>
            </div>}
          {queue.length > 0 && <div className="pending-turns">
            {queue.map((item,i) => <div className="pending-turn" key={i}>
              <span>{i === 0 && queueError ? "已暂停" : i === 0 && submitting ? "发送中" :
                scopeLocked && item.mode === "plan" ? "等待解除规划限制" : "排队中"} · {item.text}</span>
              {i === 0 && queueError && <button type="button" className="btn"
                disabled={!composerEnabled || discussing || (scopeLocked && item.mode === "plan")}
                onClick={() => setQueueError("")}>重试发送</button>}
              <button type="button" className="icon-btn" title="取消排队" disabled={i === 0 && submitting}
                onClick={() => {
                  setQueue(items => items.filter((_,n) => i !== n));
                  if (i === 0) setQueueError("");
                }}><X size={14}/></button>
            </div>)}
          </div>}
          {queueError && <div role="alert" className="composer-hint composer-hint--error">排队已暂停，{queueError}</div>}
          <div className="composer-pill">
            {mode === "auto" && <p className="delivery-note" role="status">{automaticHint}</p>}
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
                  setReadingFiles(true);
                  try {
                    const loaded = await Promise.all(added.map(attachment));
                    setFiles(items => [...items, ...loaded]); setComposerError("");
                  } catch (err) { setComposerError(String(err)); }
                  finally { setReadingFiles(false); }
                }}/>
              <button type="button" className="icon-btn" title="添加图片或文本文件" disabled={!composerEnabled} onClick={() => fileRef.current?.click()}><Paperclip size={16}/></button>
              <div className="dialog-modes" role="group" aria-label="工作模式">
                {scopeLocked ? <span className="next-discussion">讨论下一版</span> : <>
                {(["chat", "plan"] as const).map(id => <button key={id} type="button" aria-pressed={mode === id}
                  onClick={() => setSelectedMode(id)}>{id === "chat" ? "对话" : "规划"}</button>)}
                {deliveryEnabled && <button type="button" className="auto-mode" aria-pressed={mode === "auto"}
                  disabled={!autoAvailable || !composerEnabled}
                  title={automaticHint} onClick={() => setSelectedMode("auto")}>自动交付</button>}
                {detail && mode !== "auto" && !(mode === "plan" && hasDraft) && (plan && !hasDraft ? (
                  <button type="button" disabled={!canExecute}
                    onClick={() => confirmationRef.current?.scrollIntoView({block: "end"})}>查看计划</button>
                ) : (
                  <button type="button" disabled={!canManagePlan} onClick={() => void sendMessage(true)}>
                    {plan ? "更新计划" : replan ? "重新规划" : hasConfirmedPlan ? "规划下一版" : "生成计划"}
                  </button>
                ))}
                </>}
              </div>
            </>}
            <div className="toolbar-spacer"/>
            {discussing && live && <button type="button" className="icon-btn" title="停止回复并清空排队消息"
              aria-label="停止回复" disabled={stoppingDiscussion} onClick={() => void stop("discussion")}>
              <Square size={15} fill="currentColor"/>
            </button>}
            {needsSetup ? (
              <button type="button" className="btn btn--primary" onClick={onConfigureEngines}>配置引擎</button>
            ) : <button
              type="submit"
              className="send-circle-btn"
              aria-label={mode === "auto" ? "发送并自动交付" : shouldQueue ? "排队发送" : live && mode === "plan" ? (plan ? "更新计划" : "生成计划") : "发送消息"}
              disabled={!composerEnabled || !hasDraft || (mode === "auto" && !composerText.trim())}
            >
              <ArrowUpIcon size={16} />
            </button>}
            </div>
          </div>
          {composerError && <div role="alert" className="composer-hint composer-hint--error">{composerError}</div>}
        </form>
      </div>}
    </section>
  );
}
