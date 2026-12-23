import { Fragment, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import {
  ArrowDown, ArrowLeft, ArrowUp, CheckCircle2, ChevronDown, ClipboardCheck, Cpu, FolderOpen,
  LayoutDashboard, Menu, PanelRight, Paperclip, Play, Plus, RefreshCw, Rocket, Send, Square, X,
} from "lucide-react";
import { ChatWelcome, Starters } from "./ChatWelcome";
import { DayStamp, MessageByline } from "./MessageTools";
import { TurnQueue } from "./TurnQueue";
import { useConsultation } from "./ConsultantPicker";
import { ConsultationCard } from "./ConsultationCard";
import { advisorId, consultationRounds } from "../utils/consultation";
import { resumedQANotices, verificationLabel } from "../utils/verification";
import { stopProject, type MessageHit } from "../api/client";
import { MessageContext } from "./MessageSearch";
import { messageCursor } from "../api/projectSync";
import { EarlierHistory } from "./EarlierHistory";
import { currentOrders, resumeLabel } from "../utils/progress";
import { ticketContext } from "../utils/workOrders";
import { automaticHint, creationOptions, deliveryHint, deliveryInfo, type ComposerMode } from "../utils/delivery";
import { ActivitySummaryCard, ExecutionProgress, TurnActivity } from "./ChatActivity";
import { InlineApprovalCard } from "./InlineApprovalCard";
import { inspectionOptions, MemberThread } from "./MemberThread";
import { ReworkCard } from "./ReworkCard";
import { DispatchPreviewCard } from "./DispatchPreviewCard";
import { AgentMessage } from "./AgentMessage";
import type {
  Attachment, DialogAction, QueuedTurn, RoleManifest, Turn,
  ConfigResponse,
  CreateProjectPayload,
  HarnessesResponse,
  ProjectDetailResponse,
} from "../types/api";
import {
  STEP_LABELS,
  defaultHarness,
  modelDisplay,
  isHumanActor,
  memberLabel,
  routedEvent,
  routingSummary,
  shortHash,
  statusLabel,
} from "../utils/format";
import { BotAvatar, type BotMood } from "./BotAvatar";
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
const DEMO_SHORT_LABELS = ["需求", "选角", "协商", "执行", "审校"];

function basename(path: string): string {
  return path.split(/[\\/]/).filter(Boolean).pop() || path;
}

// A streamed card can grow between pinLatest and its scroll event. A new
// gap alone does not indicate that the reader scrolled up to older messages.
export function shouldFollowLatest(el: Pick<HTMLElement, "scrollTop" | "scrollHeight" | "clientHeight">,
                                   previousTop: number, following: boolean, readingAction = false) {
  const gap = el.scrollHeight - el.scrollTop - el.clientHeight;
  // A focused confirmation can be just a few pixels taller than the pane.
  // Preserve its heading until the reader actually reaches the end.
  return readingAction ? gap <= 1 : gap < 64 || (following && el.scrollTop >= previousTop);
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
    <strong><CheckCircle2 size={16} aria-hidden/>开发自测通过，未经独立复核{files.size > 0 && <> · 变更 {files.size} 个文件</>}</strong>
    {preview && <AgentMessage text={preview}/>}
    <details><summary>完整执行记录<ChevronDown size={14} aria-hidden/></summary>
      <AgentMessage text={text}/>
    </details>
  </div>;
}

interface ChatStageProps {
  roles: RoleManifest[];
  searchHit?: MessageHit | null;
  onClearSearch?: () => void;
  primaryId?: string;
  onOpenPrimary: () => void;
  config: ConfigResponse | null;
  engines: HarnessesResponse | null;
  checkingEngines?: boolean;
  detail: ProjectDetailResponse | null;
  activeBotId: string;
  drawerOpen: boolean;
  streamConnected: boolean;
  busy: boolean;
  switchDisabled: boolean;
  onSwitchWorkspace: () => void;
  onDraftChange?: (hasDraft: boolean) => void;
  onOpenSettings: (role: string) => void;
  onConfigureEngines: (page?: "engines" | "features") => void;
  onOpenMobileSidebar: () => void;
  onOpenBoard: () => void;
  hidden: boolean;
  pmActionRequest?: number;
  backgroundQueue?: boolean;
  onToggleDrawer: () => void;
  onInspectMember?: (id: string) => void;
  onOpenNewDialog: () => void;
  onRefresh: () => void;
  onEarlier: () => Promise<void>;
  onSelectBot: (instanceId: string) => void;
  onQuickCreate: (payload: CreateProjectPayload) => Promise<void>;
  onDialog: (action: DialogAction) => Promise<void>;
  onAnswer: (answer: string) => Promise<void>;
  onIterate: (feedback: string) => Promise<void>;
  onDecideApproval: (
    approvalId: string,
    payload: { approved: boolean; approvalToken?: string; reason: string }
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
  roles = [],
  searchHit,
  onClearSearch,
  primaryId,
  onOpenPrimary,
  config,
  engines,
  checkingEngines,
  detail,
  activeBotId,
  drawerOpen,
  streamConnected,
  busy,
  switchDisabled,
  onSwitchWorkspace,
  onDraftChange,
  onOpenSettings,
  onConfigureEngines,
  onOpenMobileSidebar,
  onOpenBoard,
  hidden,
  pmActionRequest = 0,
  backgroundQueue = false,
  onToggleDrawer,
  onInspectMember,
  onOpenNewDialog,
  onRefresh,
  onEarlier,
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

  const composer = useRef<HTMLTextAreaElement>(null);
  function fillComposer(text: string) {
    setComposerText(text);
    setComposerError("");
    composer.current?.focus();
  }
  useLayoutEffect(() => {
    // field-sizing isn't supported on every browser. Grow on input and shrink after a send.
    const input = composer.current;
    if (!input || hidden || window.CSS?.supports("field-sizing", "content")) return;
    input.style.height = "auto";
    input.style.height = input.scrollHeight + "px";
  }, [composerText, hidden, activeBotId]);

  const isPmChannel = !detail || activeBotId === "pm";

  const activeMember = useMemo(() => {
    if (!detail || isPmChannel) return null;
    if (detail.workflow.mode !== "execute" && inspectionOptions(detail).has(advisorId(activeBotId))) {
      return {roleId: activeBotId, advisor: true};
    }
    const fromBrief = detail.brief?.selected_members.find(
      (m) => m.instance_id === activeBotId
    );
    const fromOrder = currentOrders(detail).find(
      (o) => o.instance_id === activeBotId
    );
    const roleId = fromBrief?.role_id ?? fromOrder?.role_id ?? activeBotId;
    return { roleId, fromBrief, fromOrder };
  }, [detail, isPmChannel, activeBotId]);

  const followBottom = useRef(true);
  const pmScrollTop = useRef(0);
  const anchor = useRef<{row: Element; top: number} | null>(null);
  const latestMessage = detail && messageCursor(detail);
  const located = detail && searchHit && searchHit.project_id === detail.view.project_id && searchHit.created_at === detail.created_at
    ? searchHit : null;
  const priorCount = detail?.history?.message_offset ?? 0;
  const foundRow = useRef<HTMLDivElement>(null);
  const [unread, setUnread] = useState(false);
  function pinLatest(el: HTMLDivElement) {
    el.scrollTop = el.scrollHeight;
    pmScrollTop.current = el.scrollTop;
  }

  function showLatest() {
    if (located) onClearSearch?.();
    anchor.current = null;
    const el = scrollRef.current;
    if (el) pinLatest(el);
    followBottom.current = true;
    setUnread(false);
  }

  async function earlierMessages() {
    const row = scrollRef.current?.querySelector(".bubble-row");
    if (row) anchor.current = {row, top: row.getBoundingClientRect().top};
    try { await onEarlier(); }
    catch (err) { anchor.current = null; throw err; }
  }

  useLayoutEffect(() => {
    const saved = anchor.current;
    anchor.current = null;
    // Measure the same keyed row on each side of the prepend. New messages or
    // activity below it must not contribute to the scroll adjustment.
    if (saved && scrollRef.current?.contains(saved.row)) {
      scrollRef.current.scrollTop += saved.row.getBoundingClientRect().top - saved.top;
    }
  }, [detail?.messages[0]?.message_id]);

  useLayoutEffect(() => {
    const el = scrollRef.current;
    if (hidden || !el) return;
    if (!isPmChannel) {
      el.scrollTop = 0;
      return;
    }
    // Restore a reader's position on return. Follow new layout only at the
    // end of the conversation, including delayed Markdown and composer growth.
    if (followBottom.current) pinLatest(el);
    else el.scrollTop = pmScrollTop.current;
    const resize = new ResizeObserver(() => {
      if (followBottom.current) pinLatest(el);
    });
    resize.observe(el);
    if (el.firstElementChild) resize.observe(el.firstElementChild);
    return () => resize.disconnect();
  }, [activeBotId, hidden, isPmChannel, detail?.view.project_id]);

  // Only explicit links to pending PM actions take the reader away from a
  // saved scroll position. Focus the explanation, never a confirmation button.
  const handledRequest = useRef(pmActionRequest);
  useLayoutEffect(() => {
    if (hidden || !isPmChannel || handledRequest.current === pmActionRequest) return;
    handledRequest.current = pmActionRequest;
    const card = scrollRef.current?.querySelector<HTMLElement>(".redispatch-card, .approval-card");
    if (!card) return;
    anchor.current = null;
    followBottom.current = false;
    setUnread(false);
    card.focus({preventScroll: true});
    card.scrollIntoView({block: "start"});
  }, [pmActionRequest, hidden, isPmChannel]);

  // A deep result can predate thousands of messages. Reuse its safe excerpt
  // until paging reaches the actual row. Keep the live SSE cursors untouched.
  const earlierHit = !!located && located.seq <= priorCount;
  useLayoutEffect(() => {
    const row = foundRow.current;
    if (!located || !row || hidden || !isPmChannel) return;
    followBottom.current = false;
    row.focus({preventScroll: true});
    row.scrollIntoView({block: "center"});
  }, [located, earlierHit, hidden, isPmChannel]);

  useEffect(() => {
    if (!followBottom.current) setUnread(true);
  }, [latestMessage, detail?.view.pending_approvals.length, detail?.events.at(-1)?.seq,
      detail?.view.status, detail?.delivery?.status, detail?.running]);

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
  const [editingPlan, setEditingPlan] = useState(false);
  const manualMode = useRef<ComposerMode | null>(null);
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
  const {retry: retryPlan, resume: verification, setup, ready, liveLabel} =
    useMemo(() => ticketContext(detail, config?.features), [detail, config?.features]);
  const recovered = useMemo(() => resumedQANotices(detail), [detail]);
  const pendingQA = ready || setup?.qa;
  // A later report failure can follow an older launch error. Collapse only
  // the exact system notice from the same QA order and the matching review.
  const reportInterrupted = verification?.reason === "report" || !!setup?.qa.blocked_reason &&
    !setup.qa.blocked_reason.startsWith("invalid model selection (");
  const priorLaunch = reportInterrupted && pendingQA && detail?.events.find(event =>
    event.event_type === "work.blocked" && event.payload.order_id === pendingQA.order_id &&
    String(event.payload.reason).startsWith("invalid model selection ("));
  const launchReason = reportInterrupted ? priorLaunch && priorLaunch.payload.reason : pendingQA?.blocked_reason;
  const matchingErrors = launchReason ? detail?.messages.filter(msg => msg.role === "system" && msg.kind === "error" &&
    msg.content === launchReason) : undefined;
  const lastReview = detail?.view.latest_review;
  const pausedReview = reportInterrupted && pendingQA && lastReview && lastReview.spec_version === pendingQA.spec_version &&
    lastReview.snapshot_hash === pendingQA.base_snapshot && lastReview.reviewed_attempts?.[pendingQA.order_id] === pendingQA.attempt_id
    ? lastReview : null;
  const waitingForAction = !!(retryPlan || verification);
  const planLabel = hasConfirmedPlan ? "下一版计划" : "计划";
  const plan = detail?.workflow.mode === "plan" && status === "plan" ? detail.workflow.plan : null;
  const confirmationRef = useRef<HTMLDivElement>(null);
  const [files, setFiles] = useState<Attachment[]>([]);
  const [readingFiles, setReadingFiles] = useState(false);
  const queue = detail?.pending_turns ?? [];
  const firstQueued = queue[0];
  const queuePending = queue.length > 0 || !!detail?.queueSyncing;
  const waitingForQueue = useRef("");
  const enqueueAttempt = useRef<{key: string; id: string} | null>(null);
  const [queueHold, setQueueHold] = useState<{id: string; error?: string} | null>(null);
  const held = !!firstQueued && queueHold?.id === firstQueued.queued_id;
  const queueError = held ? queueHold?.error : "";
  const autoAvailable = deliveryEnabled && !scopeLocked && !discussing && !detail?.running &&
    !detail?.workspace_busy && !queuePending;
  const primaryChannel = detail ? detail.view.project_id === primaryId : !primaryId;
  const assistantAvailable = live && !scopeLocked && (!executionView || canIterate);
  const mode = scopeLocked || (selectedMode === "auto" && !autoAvailable) ||
    (selectedMode === "assistant" && !assistantAvailable) ? "chat" :
    selectedMode ?? (primaryChannel && assistantAvailable ? "assistant" : !detail || detail.workflow.mode === "plan" ? "plan" : "chat");
  useEffect(() => {
    if ((!autoAvailable || hidden || !isPmChannel) && selectedMode === "auto") setSelectedMode(null);
  }, [autoAvailable, selectedMode, hidden, isPmChannel]);
  const editing = editingPlan && mode === "plan";
  const [stoppingExecution, setStoppingExecution] = useState(false);
  const [stoppingDiscussion, setStoppingDiscussion] = useState(false);
  const fileRef = useRef<HTMLInputElement>(null);
  const composerEnabled = !busy && !submitting && !readingFiles && !stoppingDiscussion && isPmChannel &&
    (!detail ? !!config : live || (!detail.running && (canAnswer || canIterate)));
  const defaults = defaultHarness(engines);
  const detecting = !detail && !!checkingEngines;
  const canStartLive = engines?.defaults || engines?.harnesses.some(h => h.authenticated) || config?.llm.configured;
  const needsSetup = !detail && !detecting && (!engines || !canStartLive);
  const consultation = useConsultation({roles, engines, config: detail?.harness_config ?? defaults,
    workspace: detail?.workspace_path !== config?.workspace ? detail?.workspace_path : undefined,
    disabled: !composerEnabled, enabled: live && mode !== "auto" && !detecting && !needsSetup,
    input: composer, text: composerText, setText: value => { setComposerText(value); setComposerError(""); },
    onSettings: onOpenSettings});
  const consultants = consultation.selected;
  const hasDraft = !!composerText.trim() || !!files.length;
  useEffect(() => {
    onDraftChange?.(hasDraft || editing || !!consultants);
    return () => onDraftChange?.(false);
  }, [hasDraft, editing, consultants, onDraftChange]);
  const canManagePlan = !!detail && live && composerEnabled && !scopeLocked && !detail.running && !queuePending;
  const canEditPlan = canManagePlan && !!plan && !hasDraft && !editing && mode !== "auto" && !detail?.workspace_busy;
  const canExecute = canEditPlan && !detail?.dispatch_issue;
  const recoveryHint = hasDraft || consultants ? "请先处理输入框里的草稿或咨询对象。" :
    mode === "auto" ? "请先关闭输入框的自动交付模式。" : "";
  const canRecover = canManagePlan && waitingForAction && !recoveryHint && !editing;
  const canDeliver = canManagePlan && !!delivery?.action && !detail?.workspace_busy && !discussing;
  const queueFollowUp = detail?.workflow.mode === "execute" &&
    (firstQueued?.mode === "chat" || (firstQueued?.mode === "assistant" && !canIterate));
  const queueReady = (!hidden || backgroundQueue) && composerEnabled && live && detail?.session_state === "active" && !discussing &&
    !detail.queueSyncing && (queueFollowUp || !(scopeLocked || detail.workspace_busy));

  useEffect(() => { if (!executing) setStoppingExecution(false); }, [executing]);
  useEffect(() => { if (!discussing) setStoppingDiscussion(false); }, [discussing]);
  async function processQueue(item: QueuedTurn, action: "send" | "pause" | "cancel", automatic = false) {
    if (!detail || waitingForQueue.current || submitting) return;
    waitingForQueue.current = item.queued_id;
    setSubmitting(true);
    const head = item.queued_id === firstQueued?.queued_id;
    // A 202 or a lost reply may leave the same head visible. Never replay an
    // accepted send automatically, and never let a previous head block its successor.
    if (head) setQueueHold({id: item.queued_id});
    try {
      const target = {queued_id: item.queued_id, workspace: detail.workspace_path, created_at: detail.created_at};
      await onDialog(action === "send" ? {...target, queue_action: action, automatic} : {...target, queue_action: action});
    } catch (err) {
      const message = err instanceof Error ? err.message : "排队操作失败";
      if (head) setQueueHold({id: item.queued_id, error: message});
      else setComposerError(message);
    } finally {
      waitingForQueue.current = "";
      setSubmitting(false);
    }
  }

  useEffect(() => {
    if (!queueReady || !firstQueued || firstQueued.paused || held) return;
    void processQueue(firstQueued, "send", true);
  }, [queueReady, firstQueued, held]);

  async function stop(lane: "execution" | "discussion") {
    if (!detail) return;
    const setStopping = lane === "execution" ? setStoppingExecution : setStoppingDiscussion;
    setStopping(true);
    try {
      const result = await stopProject(detail.view.project_id, lane, detail.created_at);
      if (lane === "discussion") {
        if (firstQueued) setQueueHold({id: firstQueued.queued_id});
        onRefresh();
      }
      if (!result.stopping) { setStopping(false); onRefresh(); }
    }
    catch (err) { setComposerError(String(err)); setStopping(false); }
  }

  async function confirmPlan(retry = false) {
    if (retry ? !retryPlan || !canRecover : !canExecute) return;
    setSubmitting(true);
    setComposerError("");
    try {
      if (retry && retryPlan && detail?.redispatch) {
        await onDialog({plan: retryPlan, rework_limit: reworkLimit, redispatch_key: detail.redispatch.key});
      } else if (!retry && plan) {
        await onDialog(workOrdersEnabled ? {plan, rework_limit: reworkLimit} : {plan});
      }
      setSelectedMode(primaryChannel ? null : "chat");
    }
    catch (err) { setComposerError(String(err)); if (retry) onRefresh(); }
    finally { setSubmitting(false); }
  }

  async function resumeExecution() {
    if (!detail?.resume_available || !canManagePlan) return;
    if (detail.verification_resume && (!verification || !canRecover)) return;
    setSubmitting(true);
    setComposerError("");
    try {
      await onDialog({resume: true, verification_key: verification?.key});
      setSelectedMode("chat");
      if (verification) {
        followBottom.current = true;
        setUnread(false);
      }
    }
    catch (err) { setComposerError(String(err)); if (verification) onRefresh(); }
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

  const shouldQueue = discussing || queuePending;

  const composerPlaceholder = detecting ? "可以先写下需求…" : needsSetup ? "输入需求，配置引擎后发送…" : !isPmChannel ? "回到 PM 继续对话" : !live ? "回复 PM…" :
    mode === "auto" ? "描述本次需求，发送后自动开工…" : consultants?.length ? "想请这些成员一起看什么？" :
    shouldQueue ? "补充消息，排队发送…" : plan && mode === "assistant" ? "继续追问，或选「规划」修改计划…" :
    verification && mode === "chat" ? "点击上方「继续验收」恢复任务…" : retryPlan && mode === "chat" ? "开工请确认上方派工…" :
    mode === "assistant" ? "向 PM 提问，或输入 @ 点名成员…" : mode === "plan" ?
      plan ? "调整计划…" : hasConfirmedPlan ? "下一版想做什么？" : "用一句话描述你的想法…" :
    hasConfirmedPlan ? "和 PM 讨论下一版的改进…" : "和 PM 聊聊你的想法…";

  async function sendMessage(generatePlan = false) {
    if (detecting || consultation.invalid) return;
    if (generatePlan && (!canManagePlan || hasDraft || plan)) return;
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
          primary_workspace: !primaryId && mode !== "auto" ? config?.workspace : undefined,
          ...creationOptions(mode), attachments: files, consultants,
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
          const turnMode = generatePlan ? "plan" : mode;
          const key = JSON.stringify([turnMode, text, consultants]);
          const retry = enqueueAttempt.current?.key === key;
          if (shouldQueue || retry) {
            if (files.length) throw new Error("附件仅在本轮使用。请等前面的消息处理完后再发送，本次输入仍保留。");
            // Keep the same id if acknowledgement was lost. No attachment bytes or executable actions are serialized.
            if (enqueueAttempt.current?.key !== key) {
              const bytes = crypto.getRandomValues(new Uint8Array(16));
              enqueueAttempt.current = {key, id: Array.from(bytes, b => b.toString(16).padStart(2, "0")).join("")};
            }
            await onDialog({queue_action: "add", queued_id: enqueueAttempt.current.id, text, mode: turnMode, consultants,
              workspace: detail.workspace_path, created_at: detail.created_at});
            enqueueAttempt.current = null;
          } else {
            const turn: Turn = {text, mode: turnMode, attachments: files, consultants};
            await onDialog(turn);
          }
        }
        if (generatePlan) setSelectedMode("plan");
      } else if (canAnswer) {
        await onAnswer(text);
      } else if (canIterate) {
        await onIterate(text);
      }
      showLatest();
      setEditingPlan(false);
      consultation.reset();
      setComposerText("");
      setFiles([]);
    } catch (err) {
      setComposerError(err instanceof Error ? err.message : "发送失败，请重试");
    } finally {
      setSubmitting(false);
    }
  }

  const headerRoleId = isPmChannel ? "pm" : activeMember?.roleId ?? activeBotId;
  const StageTitle = detail ? "h1" : "span";
  const headerMood: BotMood = !detail
    ? "idle"
    : detail.running
    ? "working"
    : waitingForAction || status === "clarifying" ||
      status === "waiting_user" ||
      status === "waiting_approval"
    ? "waiting"
    : status === "blocked"
    ? "alert"
    : "idle";

  const rounds = useMemo(() => consultationRounds(detail?.events ?? [], discussing || planning), [detail?.events, discussing, planning]);
  const modelTarget = activeMember?.advisor ? advisorId(activeBotId) : activeBotId;
  const dispatchEvent = detail && routedEvent(detail.events, activeMember?.fromOrder);
  const demoTitle = config?.demo_scenarios?.find(item => item.id === detail?.demo_scenario)?.title ?? detail?.demo_scenario ?? "离线演练";
  const {full: modelPillText, short: shortModel} = !live ? {full: "演示 · " + demoTitle, short: demoTitle}
    : dispatchEvent ? {
      full: routingSummary(dispatchEvent).model,
      short: String(dispatchEvent.payload.model || "引擎默认模型"),
    } : modelDisplay(engines, detail?.harness_config ?? defaults, activeMember?.roleId ?? "pm", modelTarget,
      activeMember?.fromOrder?.routing_tier ?? activeMember?.fromBrief?.routing_tier);
  const chooseModel = () => {
    if (needsSetup) return onConfigureEngines();
    if (detail?.mode === "demo") return onOpenNewDialog();
    onOpenSettings(activeMember || detail?.harness_config.role_bindings[activeBotId] ? modelTarget : "");
  };
  const activeWorkspacePath = detail?.workspace_path || config?.workspace || "";
  const workspaceTitle = config?.workspace && activeWorkspacePath !== config.workspace
    ? "项目目录 · " + activeWorkspacePath + "\n切换工作区 · " + config.workspace
    : "切换工作区 · " + activeWorkspacePath;

  const modelScope = dispatchEvent ? "本轮派工模型" : detail ? "当前会话模型" : "新会话默认模型";
  const modelTitle = live ? modelScope + " · " + modelPillText : modelPillText + " · 新建任务";
  const modelButton = !needsSetup && !detecting && <button type="button" className="composer-engine-pill"
    aria-label={modelTitle} title={modelTitle} onClick={chooseModel}>
    <Cpu className="engine-icon" size={17} aria-hidden/>
    <span className="model-full">{modelPillText}</span><span className="model-short">{shortModel}</span><ChevronDown size={14}/>
  </button>;
  const modeLabel = mode === "auto" ? "自动交付" : mode === "plan" ? planLabel : mode === "assistant" ? "智能" : "对话";
  const stageStatus = liveLabel || (planning ? "PM 正在规划" : verification ? "可继续验收" :
    retryPlan ? "重新派工待确认" : executionView ? delivery?.title ?? statusLabel(status) :
    plan && mode !== "auto" ? planLabel + " v" + plan.revision + " 待确认" : modeLabel);
  const starters = !detail && mode !== "auto" && <Starters
    scenarios={config?.demo_scenarios ?? []} offline={needsSetup} busy={busy}
    canFill={composerEnabled && !hasDraft} onFill={(text, next) => {
      setSelectedMode(next);
      fillComposer(text);
    }} onDemo={item => {
      setComposerError("");
      void onQuickCreate({
        mode: "demo", demo_scenario: item.id, user_request: item.request,
        interactive: item.supports_interactive, sync: false,
      }).catch(err => setComposerError(err instanceof Error ? err.message : "启动演示失败"));
    }}/>;
  const authorRoles = useMemo(() => new Map([
    ...(detail?.brief?.selected_members ?? []), ...(detail?.view.work_orders ?? []),
  ].map(member => [member.instance_id, member.role_id])), [detail?.brief, detail?.view.work_orders]);
  const reviewSettings = !!detail?.plan_warnings?.length && <div className="dispatch-checks" role="status">
    {detail.plan_warnings.map(warning => <p key={warning}>{warning}</p>)}
    <div>
      {(!workOrdersEnabled || !qaEnabled || !securityEnabled) && <button type="button" className="btn"
        onClick={() => onConfigureEngines("features")}>模块开关</button>}
      <button type="button" className="btn" onClick={() => onOpenSettings("review")}>选择终审模型</button>
    </div>
  </div>;
  const retryLimit = <label className="rework-row">每单自动返工上限
    <select className="select" value={reworkLimit} disabled={submitting}
      onChange={e => setReworkLimit(Number(e.target.value))}>
      {Array.from({length: 20}, (_, i) => <option key={i} value={i+1}>{i+1} 次</option>)}
    </select>
    <span>连续两次验收无改善会提前暂停</span>
  </label>;

  return (
    <section className={"main-stage chat-stage" + (isPmChannel ? "" : " is-member")} aria-label="主协作对话画布" style={hidden ? {display: "none"} : undefined}>
      <header className="stage-header">
        <div className="stage-header-left">
          <button
            type="button"
            className="icon-btn mobile-menu-btn"
            aria-label="打开侧栏"
            onClick={onOpenMobileSidebar}
          >
            <Menu size={19} />
          </button>
          <BotAvatar
            roleId={headerRoleId}
            instanceId={activeBotId}
            size={32}
            mood={headerMood}
          />
          <div className="stage-title-stack">
            <StageTitle className="stage-title" title={isPmChannel ? detail?.title || detail?.view.user_request : activeBotId}>
              {isPmChannel
                ? detail
                  ? detail.title || detail.view.user_request || "PM 主控室"
                  : primaryId || mode === "auto" ? "新会话" : "PM 主控室"
                : memberLabel(activeMember?.roleId ?? activeBotId, activeBotId)}
            </StageTitle>
            <span className="stage-subtitle">
              {isPmChannel && primaryId && primaryId === detail?.view.project_id && "主会话 · "}
              {isPmChannel && detail?.mode === "demo" && "离线演练 · "}
              {isPmChannel ? stageStatus : <>
                <span className="member-session">{detail?.title || detail?.view.user_request || "成员工作记录"}</span>
                <span className="member-model">{shortModel}</span>
              </>}
            </span>
          </div>
        </div>

        <div className="stage-header-right">
          {!isPmChannel && detail && <>
            <button type="button" className="header-pill back-to-pm" aria-label="回到 PM 对话"
              onClick={() => onSelectBot("pm")}><ArrowLeft size={14} aria-hidden/>PM</button>
            {modelButton}
          </>}
          {detail && <button type="button" className="icon-btn chat-board" aria-label="打开智能看板"
            title="智能看板" onClick={onOpenBoard}><LayoutDashboard size={17}/></button>}
          <button type="button" className="icon-btn chat-refresh" aria-label="刷新状态" title="刷新状态" onClick={onRefresh}>
            <RefreshCw size={16}/>
          </button>
          <button type="button" className="header-pill new-task" aria-label="新建任务" title="新建任务" onClick={onOpenNewDialog}>
            <Plus size={16}/><span>新建任务</span>
          </button>
          {detail && <button type="button" className="icon-btn inspector-toggle"
            aria-label={drawerOpen ? "收起右侧检查器" : "展开右侧检查器"} aria-pressed={drawerOpen}
            title={drawerOpen ? "收起检查器" : "查看记忆、用量与进度"} onClick={onToggleDrawer}>
            <PanelRight size={18}/>
          </button>}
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
                (waitingForAction || detail.view.status === "clarifying" ||
                  detail.view.status === "waiting_user" ||
                  detail.view.status === "waiting_approval");
              const bad =
                current &&
                ((release && detail.delivery?.status === "failed") || (detail.view.status === "blocked" && !waitingForAction && !setup) ||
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
                <li key={item.step} className={cls} aria-current={current ? "step" : undefined} title={item.title}>
                  <span className="step-mark" aria-hidden/>
                  <span className={!live ? "demo-full-step" : undefined}>{release ? "测试与发布" : item.title}</span>
                  {!live && <span className="demo-short-step" aria-hidden>{DEMO_SHORT_LABELS[index]}</span>}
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
              {liveLabel ? "验收中" : executing ? "研发进行中" : verification ? "待验收" : retryPlan ? "等待确认派工" : verificationLabel(detail)}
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
            <span className={streamConnected ? "sync-status is-connected" : "sync-status"}>
              {streamConnected ? "已同步" : "同步中"}
            </span>
          </div>
        </div>
      ) : null}

      <div className={detail ? "conversation-body" : "conversation-body is-empty"}>
      {!detail ? (
        <>
          <ChatWelcome primaryId={primaryId} onOpenPrimary={onOpenPrimary} mode={mode} needsSetup={needsSetup}/>
          {needsSetup && starters}
        </>
      ) : isPmChannel ? (
        <div className="chat-scroll" ref={scrollRef} onScroll={event => {
          const el = event.currentTarget;
          if (!el.clientHeight) return;
          const readingAction = document.activeElement?.matches(".redispatch-card, .approval-card") &&
            el.contains(document.activeElement);
          followBottom.current = shouldFollowLatest(el, pmScrollTop.current, followBottom.current, readingAction);
          pmScrollTop.current = el.scrollTop;
          if (anchor.current) anchor.current.top = anchor.current.row.getBoundingClientRect().top;
          if (followBottom.current) setUnread(false);
        }}>
          <div className="chat-column">
            {located && earlierHit && <div className="message-hit located-excerpt" ref={foundRow} tabIndex={-1}>
              <strong>更早的消息摘录 · 第 {located.seq} 条</strong>
              <div className="message-hit-context"><MessageContext hit={located}/></div>
            </div>}
            <EarlierHistory label="加载更早的消息" remaining={priorCount} onEarlier={earlierMessages} />
            {detail.messages.map((msg, index) => {
              // Keep past notices in history when another turn moves the release card away.
              if (delivery && !planning && index === detail.messages.length - 1 && msg.role === "system" &&
                  ["status", "error"].includes(msg.kind) && msg.content === detail.delivery?.summary) return null;
              const human = isHumanActor(msg.actor, msg.role);
              const found = located?.seq === priorCount + index + 1;
              const round = human && rounds.get(msg.message_id);
              const isError = msg.kind === "error";
              const previous = recovered.get(msg.message_id);
              const launchError = isError && !found && msg.role === "system" &&
                (previous === "launch" || matchingErrors?.length === 1 && matchingErrors[0] === msg);
              const interruptedReview = !found && msg.role === "pm" && msg.kind === "review_summary" &&
                (previous === "review" || pausedReview?.verdict === "blocked" && msg.content === "终审 blocked：" + pausedReview.summary);
              const roleId = authorRoles.get(msg.actor) ?? msg.actor;
              const name = msg.actor === "pm" ? "PM 主助手" : msg.actor === "system" ? "系统" : memberLabel(roleId, msg.actor);
              const questions = Array.isArray(msg.metadata?.questions)
                ? (msg.metadata.questions as string[])
                : [];
              return (
                <Fragment key={msg.message_id}>
                <DayStamp date={msg.created_at} previous={detail.messages[index - 1]?.created_at}/>
                <div ref={found ? foundRow : undefined} tabIndex={found ? -1 : undefined} data-located={found || undefined} className={
                    human
                      ? "bubble-row bubble-row--user"
                      : "bubble-row bubble-row--bot"
                  }
                >
                  {!human && <MessageByline actor={msg.actor} roleId={roleId} name={name}
                    date={msg.created_at} text={msg.content || questions.join("\n")}/>}
                  <div
                    className={
                      isError && !launchError
                        ? "bubble bubble--error"
                        : human
                        ? "bubble bubble--user"
                        : msg.kind === "plan" ? "bubble bubble--bot plan-document" : "bubble bubble--bot"
                    }
                  >
                    {launchError || interruptedReview ? <div className="review-summary"><details
                      onToggle={event => { if (event.currentTarget.open) followBottom.current = false; }}>
                      <summary>{interruptedReview ? "上次终审缺少 QA 报告 · 查看完整记录" : reportInterrupted || previous === "launch"
                        ? "首次启动错误已修正 · 查看原始记录" : "上次验收未启动 · 查看原始错误"}<ChevronDown size={14} aria-hidden/></summary>
                      {interruptedReview ? <AgentMessage text={msg.content}/> : <div>{msg.content}</div>}
                    </details></div> : human || isError ? <div>{msg.content}</div> :
                      msg.kind === "review_summary" && msg.metadata.lightweight && msg.metadata.code_accepted && msg.content.length > 220
                        ? <ReviewSummary text={msg.content} detail={detail}/>
                        : <AgentMessage text={msg.content || questions.join("\n")} />}
                    {Array.isArray(msg.metadata.attachments) && <small>{msg.metadata.attachments.join(" · ")}</small>}
                    {human && Array.isArray(msg.metadata.consultants) && !msg.metadata.consultants.length && <small>仅 PM 回答</small>}
                    {msg.kind === "plan" && msg.metadata.revision !== plan?.revision && Array.isArray(msg.metadata.scope) && <div className="plan-scope">
                      方案 v{String(msg.metadata.revision)} · 写入范围：{msg.metadata.scope.join("、")}
                    </div>}
                    {!discussing && msg === detail.messages[detail.messages.length - 1] &&
                      Array.isArray(msg.metadata.choices) && <div className="dialog-options">
                        {msg.metadata.choices.map((option: string) =>
                          <button type="button" className="btn" key={option} disabled={!composerEnabled || hasDraft || editing || mode === "auto"}
                            onClick={() => fillComposer(option)}>{option}</button>)}
                      </div>}
                  </div>
                </div>
                {round && <ConsultationCard round={round} onExpand={() => { followBottom.current = false; }}
                  onInspect={onInspectMember}
                  onInvite={live && composerEnabled && !editing && mode !== "auto" && !files.length && !consultants ? ids => {
                    if (!hasDraft) setSelectedMode(assistantAvailable ? "assistant" : "chat");
                    consultation.select(ids);
                  } : undefined}/>}
                </Fragment>
              );
            })}

            {(!setup || setup.comparing) && <TurnActivity detail={detail} connected={streamConnected} onExpand={() => { followBottom.current = false; }} />}
            {executionView && !waitingForAction && !setup && detail.view.work_orders.length > 0 && (
              <ActivitySummaryCard detail={detail} lightweight={lightweight} onSelectBot={onSelectBot} />
            )}
            {verification && <section className="execution-confirm redispatch-card" tabIndex={-1} aria-label="恢复独立验收">
              <div className="confirmation-heading"><ClipboardCheck size={16} aria-hidden/>
                <h2>开发改动已保留</h2><span>待验收 · {shortHash(detail.view.current_snapshot)}</span>
              </div>
              <p>{verification.reason === "report"
                ? "上次 QA 已启动，但报告格式有误，尚未形成有效验收证据。继续后会在同一份代码上重新核验。"
                : "上次 QA 因模型和思考强度冲突未能启动。参数已修正，可直接继续独立验收。"}</p>
              <dl className="redispatch-team">
                <div><dt>已修改</dt><dd>{verification.changed_files} 个文件</dd></div>
                <div><dt>开发自测通过</dt><dd>{verification.passed_checks} 项</dd></div>
                <div><dt>待验收</dt><dd>{verification.criteria_count} 项</dd></div>
              </dl>
              <details onToggle={event => { if (event.currentTarget.open) followBottom.current = false; }}>
                <summary>查看改动文件和验收要求</summary>
                <ul>{detail.deliverables.find(d => d.result_snapshot === detail.view.current_snapshot && d.changed_files.length &&
                  d.spec_version === detail.view.current_spec_version)?.changed_files.map(path => <li key={path}>{path}</li>)}</ul>
                <ul>{detail.specs.at(-1)?.acceptance_criteria.filter(c => pendingQA?.criteria_ids.includes(c.id))
                  .map(c => <li key={c.id}>{c.id} · {c.description}</li>)}</ul>
              </details>
              <div className="delivery-note">如需返工，PM 会按原计划调度。{deliveryEnabled && "验收和自动测试通过后，将部署到生产环境并推送代码。"}</div>
              {recoveryHint && <p className="field-helper">{recoveryHint}</p>}
              <div className="dialog-options">
                <button type="button" className="btn btn--primary" disabled={!canRecover}
                  onClick={() => void resumeExecution()}><Play size={14} aria-hidden/>继续验收</button>
              </div>
            </section>}
            {retryPlan && detail.redispatch ? <section className="execution-confirm redispatch-card" tabIndex={-1} aria-label="重新派工确认">
              <div className="confirmation-heading"><RefreshCw size={16} aria-hidden/>
                <h2>按原计划重新派工</h2><span>工作区未变化 · {shortHash(retryPlan.snapshot)}</span>
              </div>
              <p>上次开发成员仅有读取权限，未写入文件。PM 已修正分工，确认后再开工。</p>
              <dl className="redispatch-team">
                <div><dt>开发</dt><dd>{detail.redispatch.writer_model}</dd></div>
                {detail.redispatch.qa_model === detail.redispatch.reviewer_model ?
                  <div><dt>独立代码验收与终审</dt><dd>{detail.redispatch.reviewer_model}</dd></div> : <>
                    <div><dt>独立代码验收</dt><dd>{detail.redispatch.qa_model}</dd></div>
                    <div><dt>终审</dt><dd>{detail.redispatch.reviewer_model}</dd></div>
                  </>}
              </dl>
              <details onToggle={event => { if (event.currentTarget.open) followBottom.current = false; }}>
                <summary>原计划 v{retryPlan.revision} · {retryPlan.write_scope.length} 个文件 · {detail.redispatch.criteria_count} 项验收</summary>
                <p className="redispatch-plan">{retryPlan.content}</p>
                <strong>仅可编辑以下现有文件</strong>
                <ul>{retryPlan.write_scope.map(path => <li key={path}>{path}</li>)}</ul>
                <strong>独立 QA 在完整隔离副本中核验</strong>
                <p>如需先评审方案，该步骤沿用会话的 QA 模型设置。</p>
                <ul>{detail.brief?.acceptance_criteria.map(c => <li key={c.id}>{c.id} · {c.description}</li>)}</ul>
              </details>
              {retryLimit}
              {deliveryEnabled && <div className="delivery-note">{deliveryHint}</div>}
              {recoveryHint && <p className="field-helper">{recoveryHint}</p>}
              <div className="dialog-options">
                <button type="button" className="btn" onClick={() => onOpenSettings("review")}>选择终审模型</button>
                <button type="button" className="btn btn--primary" disabled={!canRecover}
                  onClick={() => void confirmPlan(true)}><Play size={14} aria-hidden/>确认并重新派工</button>
              </div>
            </section> : replan && detail.dispatch_issue && !detail.running && <section className="execution-confirm" aria-label="派工诊断">
              <div className="confirmation-heading"><ClipboardCheck size={17} aria-hidden/><h2>上次派工缺少写入权限</h2></div>
              <div className="field-helper">{detail.dispatch_issue}</div>
              {reviewSettings}
              <div className="dialog-options">
                <button type="button" className="btn btn--primary" disabled={!canManagePlan || hasDraft || !!detail.workspace_busy || mode === "auto"}
                  onClick={() => void sendMessage(true)}>重新规划</button>
              </div>
            </section>}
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
              <div className="confirmation-heading">
                <ClipboardCheck size={17} aria-hidden/><h2>{planLabel} v{plan.revision} · 待确认</h2>
                <span>快照 {shortHash(plan.snapshot)}</span>
              </div>
              <div>允许写入：{plan.write_scope.join("、")}</div>
              {detail.dispatch_issue ? <div role="alert" className="delivery-note">{detail.dispatch_issue}</div> :
                plan.dispatch_preview && <DispatchPreviewCard preview={plan.dispatch_preview} />}
              {reviewSettings}
              {deliveryEnabled && <div className="delivery-note">{deliveryHint}</div>}
              {workOrdersEnabled ? retryLimit : (
                <div className="field-helper">
                  轻量直接执行模式（已停用{disabledModuleNames.join("、")}，确认后直接写入允许范围）。执行后按项核对开发自测，本轮不派发独立 QA。
                </div>
              )}
              {editing ? <p className="field-helper" role="status">正在编辑计划，按回车换行。提交修改后请重新核对计划。</p> :
                mode === "auto" ? <p className="field-helper">关闭自动交付后，可编辑或确认此计划。</p> :
                hasDraft && <p className="field-helper">先发送或清空输入内容，再编辑或确认计划。</p>}
              <div className="dialog-options">
                <button type="button" className="btn" disabled={!canEditPlan} onClick={() => {
                  manualMode.current = selectedMode; setEditingPlan(true); setSelectedMode("plan"); fillComposer(plan.content);
                }}>编辑计划</button>
                <button type="button" className="btn btn--primary" disabled={!canExecute} onClick={() => void confirmPlan()}>确认并开工</button>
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
          <MemberThread detail={detail} activeBotId={activeBotId} activeMember={activeMember} connected={streamConnected}
            features={config?.features} />
        </div>
      )}

      {isPmChannel && <div className="composer-dock">
        {(unread || located) && <button type="button" className="jump-latest" onClick={showLatest}>
          <ArrowDown size={14} aria-hidden/>{detail?.view.pending_approvals.length ? "有待处理审批，前往查看" :
            located ? "已定位搜索结果，回到最新" : "有新进展，回到最新"}
        </button>}
        <form className="composer-shell" onSubmit={event => {
          event.preventDefault();
          if (mode !== "auto") void sendMessage();
        }}>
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
          {isPmChannel && live && detail?.resume_available && !detail.verification_resume && !approvalPending && !detail.running &&
            <div className="execution-strip">
              <span>{resumePhase}已暂停 · 可从断点继续</span>
              <button type="button" className="resume-execution" disabled={!canManagePlan}
                onClick={() => void resumeExecution()}><Play size={13} />继续{resumePhase}</button>
            </div>}
          {queue.length > 0 && <TurnQueue queue={queue} processing={waitingForQueue.current} pausedByError={!!queueError}
            held={held} locked={scopeLocked} busy={submitting} stopping={stoppingDiscussion} ready={queueReady}
            discussing={discussing} onAction={processQueue}/>}
          {queueError && <div role="alert" className="composer-hint composer-hint--error">排队已暂停，{queueError}</div>}
          <div className="composer-pill" data-mode={mode} data-editing={editing}>
            {mode === "auto" && <p className="delivery-note" role="status">{automaticHint}</p>}
            {plan && mode === "chat" && !scopeLocked && <p className="delivery-note" role="status">
              发送对话会清除待确认计划。想保留这版计划，请用「智能」追问。
            </p>}
            {consultation.chips}
            {consultation.suggestions}
            {!!files.length && <div className="composer-files">
              {files.map((file,i) => <button type="button" className="btn" key={i} aria-label={"移除附件 " + file.name}
                onClick={() => setFiles(items => items.filter((_,n) => i !== n))}>
                <Paperclip size={14}/><span>{file.name}</span><X size={14}/>
              </button>)}
            </div>}
            <label htmlFor="pm-composer" className="visually-hidden">
              给 PM 发消息
            </label>
            <textarea
              ref={composer}
              id="pm-composer"
              rows={1}
              className="composer-textarea"
              placeholder={composerPlaceholder}
              value={composerText}
              {...consultation.inputProps}
              onKeyDown={(event) => {
                if (consultation.handleKey(event)) return;
                if (mode !== "auto" && !editing && event.key === "Enter" && !event.shiftKey && !event.nativeEvent.isComposing) {
                  event.preventDefault();
                  event.currentTarget.form?.requestSubmit();
                }
              }}
              disabled={!composerEnabled}
            />
            <div className="composer-toolbar">
              {live && !detecting && !needsSetup && <>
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
                <button type="button" className="icon-btn add-file" aria-label="添加图片或文本文件" title="添加图片或文本文件" disabled={!composerEnabled} onClick={() => fileRef.current?.click()}><Paperclip size={17}/></button>
                {consultation.picker}
                {editing ? <button type="button" className="btn cancel-edit" disabled={!composerEnabled} onClick={() => {
                  setEditingPlan(false); setSelectedMode(manualMode.current); fillComposer("");
                }}>取消编辑</button> : mode !== "auto" && <div className="dialog-modes" role="group" aria-label="工作模式">
                  {scopeLocked ? <span className="next-discussion">讨论下一版</span> : <>
                    {assistantAvailable && <button type="button" aria-pressed={mode === "assistant"}
                      title="由 PM 判断直接回答或起草计划，确认后才开工" onClick={() => setSelectedMode("assistant")}>智能</button>}
                    {(["chat", "plan"] as const).map(id => <button key={id} type="button" aria-pressed={mode === id}
                      onClick={() => setSelectedMode(id)}>{id === "chat" ? "对话" : "规划"}</button>)}
                  </>}
                </div>}
              </>}
              <div className="toolbar-spacer"/>
              {modelButton}
              {discussing && live && <button type="button" className="icon-btn" title="停止回复并暂停排队，保留待发消息"
                aria-label="停止回复" disabled={stoppingDiscussion} onClick={() => void stop("discussion")}>
                <Square size={15} fill="currentColor"/>
              </button>}
              {detecting ? <span className="field-helper" role="status">正在检测引擎…</span> : needsSetup ? (
                <button type="button" className="btn btn--primary" onClick={() => onConfigureEngines()}>配置引擎</button>
              ) : mode === "auto" ? (
                <button type="button" className="btn btn--delivery" disabled={!composerEnabled || !composerText.trim()}
                  onClick={() => void sendMessage()}><Rocket size={15}/>发送并自动交付</button>
              ) : editing ? (
                <button type="submit" className="btn btn--primary" disabled={!composerEnabled || !composerText.trim() || consultation.invalid}>
                  {shouldQueue ? "排队提交" : "提交修改"}
                </button>
              ) : <button type="submit" className="send-circle-btn" disabled={!composerEnabled || !hasDraft || consultation.invalid}
                aria-label={shouldQueue ? "排队发送" : live && mode === "plan" ? (plan ? "更新计划" : "生成计划") : "发送消息"}>
                <ArrowUp size={19} strokeWidth={2.4}/>
              </button>}
            </div>
          </div>
          <div className="composer-context-bar" aria-label="工作区与计划操作">
            {activeWorkspacePath && <button type="button" className="composer-folder-pill" disabled={switchDisabled}
              title={workspaceTitle} onClick={onSwitchWorkspace}>
              <FolderOpen size={14}/><span className="composer-folder-name">{basename(activeWorkspacePath)}</span><ChevronDown size={12}/>
            </button>}
            {deliveryEnabled && !detecting && !needsSetup && !scopeLocked && !editing && <button type="button" className="auto-mode"
              aria-pressed={mode === "auto"} disabled={!autoAvailable || !composerEnabled || !!consultants}
              title={consultants ? "恢复 PM 按需邀请后可使用自动交付" : automaticHint} onClick={() => {
                if (mode === "auto") setSelectedMode(manualMode.current);
                else { manualMode.current = selectedMode; setSelectedMode("auto"); }
              }}><Rocket size={14}/>{mode === "auto" ? "关闭自动交付" : "自动交付"}</button>}
            {plan && !detail?.running && <button type="button" className="plan-action"
              onClick={() => confirmationRef.current?.scrollIntoView({block: "end"})}>
              <ClipboardCheck size={14}/>查看计划
            </button>}
            {live && detail && !scopeLocked && mode !== "auto" && !plan && !verification && !hasDraft && !editing &&
              !(replan && detail.dispatch_issue && !retryPlan) && (
              <button type="button" className="plan-action create-plan" disabled={!canManagePlan || !!detail.workspace_busy}
                title="请 PM 根据已有讨论生成计划" onClick={() => void sendMessage(true)}>
                <Send size={13}/>{replan ? "重新规划" : hasConfirmedPlan ? "规划下一版" : "生成计划"}
              </button>
            )}
            {!detail && !detecting && !needsSetup && <span className="key-hint">{mode === "auto" ? "Enter 换行，点击按钮发送" : "Enter 发送 · Shift + Enter 换行"}</span>}
          </div>
          {composerError && <div role="alert" className="composer-hint composer-hint--error">{composerError}</div>}
        </form>
      </div>}
      {!needsSetup && starters}
      </div>
    </section>
  );
}
