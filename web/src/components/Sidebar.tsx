import { useEffect, useMemo, useRef, useState } from "react";
import {
  ChevronDown, ChevronRight, FileText, LayoutDashboard, ListChecks, LockKeyhole, MessagesSquare,
  PanelLeftClose, PanelLeftOpen, Search, Settings2, ShieldCheck, SlidersHorizontal,
  SquarePen, X, type LucideIcon,
} from "lucide-react";
import type {
  ConfigResponse, HarnessesResponse, ProjectDetailResponse, ProjectSummary, RoleManifest, RoutingTier, SessionChange,
} from "../types/api";
import { defaultHarness, memberLabel, modelLabel, statusLabel } from "../utils/format";
import { activeAdvisors, advisorStatus } from "../utils/consultation";
import { baselineRecheck, currentOrders, redispatchPlan, verificationResume } from "../utils/progress";
import { ticketLabel, ticketStatus } from "../utils/workOrders";
import { readPreference, savePreference } from "../utils/preferences";
import type { Skin } from "../utils/skin";
import { SkinPicker } from "./SkinPicker";
import { primarySession } from "../utils/primarySession";
import { SessionTree } from "./SessionTree";
import { MessageSearch } from "./MessageSearch";
import type { MessageHit } from "../api/client";
import { WorkspaceList, type WorkspaceNavigation } from "./WorkspaceList";
import { BotAvatar, type BotMood } from "./BotAvatar";

export type ActiveView = "chat" | "board" | "tasks" | "spec" | "evidence";

interface SidebarProps {
  engines?: HarnessesResponse | null;
  onSettings: () => void;
  onModels: (role: string, session?: boolean) => void;
  open: boolean;
  inactive?: boolean;
  skin: Skin;
  config: ConfigResponse | null;
  workspaceNavigation: WorkspaceNavigation;
  roles: RoleManifest[];
  projects: ProjectSummary[];
  selectedProjectId: string | null;
  detail: ProjectDetailResponse | null;
  activeView: ActiveView;
  activeBotId: string;
  onSelectProject: (projectId: string, view?: "chat" | "board", hit?: MessageHit) => void;
  onGoHome: () => void;
  onSelectBot: (instanceId: string) => void;
  onSelectView: (view: ActiveView) => void;
  onOpenNewDialog: (path?: string, demo?: boolean) => void;
  onSessionChange: SessionChange;
  onSkinChange: (skin: Skin) => void;
  onLogout?: () => void;
  onOpenMobile: () => void;
  onCloseMobile: () => void;
}

function moodForStatus(status: string, running = false): BotMood {
  if (["blocked", "failed", "interrupted", "reconciling_operation"].includes(status)) return "alert";
  if (["clarifying", "waiting", "waiting_user", "waiting_approval", "awaiting_review"].includes(status)) return "waiting";
  if (running || ["asking", "in_progress", "execution", "planning", "rework"].includes(status)) return "working";
  return ["accepted", "completed", "replied"].includes(status) ? "ok" : "idle";
}

function closeSessionMenu() {
  if (window.CSS?.supports("selector(:popover-open)")) {
    document.querySelector<HTMLElement>(".session-menu:popover-open")?.hidePopover();
  }
}

type Member = {instanceId: string; roleId: string; status: string; statusText?: string; subtitle: string; tier?: RoutingTier | null};

function participants(detail: ProjectDetailResponse | null, awaitingRedispatch: boolean, awaitingQA: boolean, comparing: boolean): Member[] {
  if (!detail) return [];
  if (detail.workflow.mode !== "execute") {
    const current = activeAdvisors(detail);
    if (current) return current.map(({role, state, model}) => ({
      instanceId: role, roleId: role, status: state, statusText: advisorStatus[state], subtitle: model,
    }));
    return (detail.workflow.consultants ?? []).map(id => ({
      instanceId: id, roleId: id, status: "idle", subtitle: "查看咨询记录",
    }));
  }
  const team = new Map<string, Member>();
  for (const m of detail.brief?.selected_members ?? []) {
    team.set(m.instance_id, {instanceId: m.instance_id, roleId: m.role_id, status: "pending", subtitle: m.rationale});
  }
  // Support orders can introduce a member after the brief has been accepted.
  for (const order of currentOrders(detail)) {
    const id = order.instance_id;
    const state = ticketStatus(order, awaitingQA || comparing ? "verification" : awaitingRedispatch ? "redispatch" : undefined);
    const retry = state === "ready";
    team.set(id, {instanceId: id, roleId: order.role_id, status: retry || state === "redispatch" ? "waiting" : order.status,
      statusText: ticketLabel(state),
      subtitle: retry && comparing ? "正在复测改动前的基线" :
        retry ? (detail.verification_resume?.reason === "report" ? "QA 报告无效，可继续验收" : "模型参数已修正，可继续验收")
        : order.blocked_reason || team.get(id)?.subtitle || order.goal});
  }
  return [...team.values()];
}

interface RailButtonProps {
  label: string;
  icon: LucideIcon;
  selected?: boolean;
  count?: number;
  onClick: () => void;
}

function RailButton({label, icon: Icon, selected, count, onClick}: RailButtonProps) {
  return <button type="button" className="rail-button" aria-current={selected ? "page" : undefined}
    title={label} aria-label={label} onClick={onClick}>
    <Icon size={19} aria-hidden/>
    <span>{label === "智能看板" ? "看板" : label.split("与")[0]}</span>
    {!!count && <b aria-label={count + " 条"}>{count > 99 ? "99+" : count}</b>}
  </button>;
}

function RosterGroup({kind, roster, startOpen = true, needle, engines, detail, selected: active, onModels, onSelectBot, onCloseMobile}: {
  kind: "available" | "plan" | "team"; roster: Member[]; startOpen?: boolean; needle: string;
  engines: HarnessesResponse | null; detail: ProjectDetailResponse | null; selected: string | null;
} & Pick<SidebarProps, "onModels" | "onSelectBot" | "onCloseMobile">) {
  const assigned = kind === "team";
  const key = "pm-orch-collapse-" + (assigned ? "roster" : kind);
  const [choice, setChoice] = useState(() => readPreference(key));
  const matches = roster.filter(m => !needle || [m.roleId, m.instanceId, memberLabel(m.roleId, m.instanceId)]
    .some(s => s.toLowerCase().includes(needle)));
  if (!matches.length) return null;
  const expanded = !!needle || (choice === null ? startOpen : choice === "0");
  const session = detail?.mode === "live";
  const heading = assigned ? detail?.workflow.mode === "execute" ? "协作成员" : "咨询成员"
    : kind === "plan" ? "计划成员" : "可用助手";
  return <div className="roster-group team-list">
    <button type="button" className="roster-group-head roster-group-toggle team-heading" aria-expanded={expanded}
      disabled={!!needle} onClick={() => {
        setChoice(expanded ? "1" : "0");
        savePreference(key, expanded ? "1" : "0");
      }}>
      <span className="roster-group-title">
        <ChevronDown size={14} className={expanded ? "group-chevron" : "group-chevron is-collapsed"}/>
        {heading}
      </span>
      {!expanded && <span className="team-stack">{matches.slice(0, 4).map(m =>
        <BotAvatar key={m.instanceId} roleId={m.roleId} instanceId={m.instanceId} size={20}/>)}</span>}
      <span className="group-count">{matches.length}</span>
    </button>
    {expanded && matches.map(m => {
      const name = memberLabel(m.roleId, m.instanceId);
      const binding = modelLabel(engines, session ? detail.harness_config : defaultHarness(engines), m.roleId, m.instanceId, m.tier);
      const purpose = assigned ? "查看成员记录" : session ? "设置当前会话模型" : "设置新会话默认模型";
      const selected = assigned && active === m.instanceId;
      return <button key={m.instanceId} type="button" className="roster-item" aria-current={selected ? "page" : undefined}
        title={name + " · " + purpose + " · " + (assigned ? m.subtitle : binding)}
        onClick={() => {
          if (assigned) onSelectBot(m.instanceId);
          else onModels(m.instanceId, session);
          onCloseMobile();
        }}>
        <BotAvatar roleId={m.roleId} instanceId={m.instanceId} size={34} mood={moodForStatus(m.status)}/>
        <span className="roster-item-body">
          <span className="roster-item-top"><span className="roster-name">{name}</span>
            {assigned && m.status !== "idle" && <small data-tone={moodForStatus(m.status)}>{m.statusText ?? statusLabel(m.status)}</small>}
          </span>
          <span className="roster-preview">{m.subtitle}</span>
        </span>
        <span className="visually-hidden">{purpose}</span>
        {!assigned && <SlidersHorizontal className="member-action" size={14} aria-hidden/>}
      </button>;
    })}
  </div>;
}

export function Sidebar({
  engines = null, onSettings, onModels, open, inactive, skin, config, workspaceNavigation, roles, projects, selectedProjectId,
  detail, activeView, activeBotId, onSelectProject, onGoHome, onSelectBot, onSelectView,
  onOpenNewDialog, onSessionChange, onSkinChange, onLogout, onOpenMobile, onCloseMobile,
}: SidebarProps) {
  const [query, setQuery] = useState("");
  const [searchMessages, setSearchMessages] = useState(false);
  const [collapsed, setCollapsed] = useState(() => readPreference("pm-orch-sidebar") === "compact");
  const search = useRef<HTMLInputElement>(null);
  const primary = primarySession(projects);
  const awaitingRedispatch = !!redispatchPlan(detail, config?.features);
  const awaitingQA = !!verificationResume(detail, config?.features);
  const comparing = !!baselineRecheck(detail);
  const team = useMemo(() => participants(detail, awaitingRedispatch, awaitingQA, comparing),
    [detail, awaitingRedispatch, awaitingQA, comparing]);
  const preview = detail?.workflow.mode === "plan" && !detail.dispatch_issue && detail.workflow.plan?.dispatch_preview;
  const assigned = team.length > 0;
  const available = roles.filter(r => r.id !== "pm").map(r => ({
    instanceId: r.id, roleId: r.id, status: "idle", subtitle: r.responsibilities?.[0]?.split(/[，。、；]/)[0] || "选择模型",
  }));
  const planned = preview ? preview.proposal.selected_members.map(m => ({
    instanceId: m.instance_id, roleId: m.role_id, status: "idle", subtitle: m.rationale, tier: m.routing_tier,
  })) : [];
  const needle = query.trim().toLowerCase();
  const canSearchMessages = !!config && !!needle && !workspaceNavigation?.disabled;
  const defaults = defaultHarness(engines);
  const provider = engines?.defaults || engines?.harnesses.some(h => h.authenticated)
    ? modelLabel(engines, defaults) : config?.llm.configured ? config.llm.model : "配置默认模型";
  const last = detail?.messages.at(-1);
  const pmStatus = comparing ? "execution" : detail?.view.status ?? "idle";
  const pmMood = awaitingRedispatch || awaitingQA ? "waiting" : moodForStatus(pmStatus, detail?.running);
  const pmLabel = awaitingQA ? "待验收" : awaitingRedispatch ? "待确认" : pmMood === "working" ? "工作中" : statusLabel(pmStatus);
  const pmSelected = activeView === "chat" && activeBotId === "pm";
  const pmCaption = detail?.title || detail?.view.user_request || (primary ? "新会话" : "提问、规划与协作");

  function collapse(next: boolean) {
    setCollapsed(next);
    savePreference("pm-orch-sidebar", next ? "compact" : "expanded");
  }
  useEffect(() => {
    function shortcut(event: KeyboardEvent) {
      if (!(event.ctrlKey || event.metaKey) || event.altKey || event.shiftKey || event.isComposing ||
        event.key.toLowerCase() !== "k" || document.querySelector("dialog[open]")) return;
      event.preventDefault();
      closeSessionMenu();
      const mobile = window.matchMedia("(max-width: 820px)").matches;
      if (mobile || inactive) onOpenMobile();
      if (!mobile) collapse(false);
      requestAnimationFrame(() => { search.current?.focus(); search.current?.select(); });
    }
    window.addEventListener("keydown", shortcut);
    return () => window.removeEventListener("keydown", shortcut);
  }, [onOpenMobile, inactive]);

  function go(view: ActiveView) {
    if (view === "chat") onSelectBot("pm");
    else onSelectView(view);
    onCloseMobile();
  }
  const common = {needle, engines, detail, selected: activeView === "chat" ? activeBotId : null,
    onSelectBot, onModels, onCloseMobile};

  return <aside className={"sidebar" + (open ? " is-open" : "") + (collapsed ? " is-compact" : "")}
    aria-label="团队联系人与项目侧边栏" inert={inactive}>
    <nav className="workspace-rail" aria-label="视图切换">
      <button type="button" className="icon-btn sidebar-fold" aria-expanded={!collapsed} aria-controls="workspace-roster"
        title={collapsed ? "展开侧栏" : "收起侧栏"} aria-label={collapsed ? "展开侧栏" : "收起侧栏"}
        onClick={() => collapse(!collapsed)}>
        {collapsed ? <PanelLeftOpen size={18}/> : <PanelLeftClose size={18}/>}
      </button>
      <button type="button" className="icon-btn mobile-menu-btn sidebar-dismiss" aria-label="关闭侧栏" onClick={onCloseMobile}><X size={18}/></button>
      <RailButton label="对话" icon={MessagesSquare} selected={activeView === "chat"} onClick={() => go("chat")}/>
      <RailButton label="智能看板" icon={LayoutDashboard} selected={activeView === "board"} onClick={() => go("board")}/>
      {config?.features?.work_orders_enabled !== false && <RailButton label="工单与进度" icon={ListChecks}
        selected={activeView === "tasks"} count={detail ? currentOrders(detail).length : 0} onClick={() => go("tasks")}/>}
      <RailButton label="方案与契约" icon={FileText} selected={activeView === "spec"} onClick={() => go("spec")}/>
      <RailButton label="证据与审批" icon={ShieldCheck} selected={activeView === "evidence"}
        count={detail?.view.pending_approvals.length} onClick={() => go("evidence")}/>
      <div className="rail-spacer"/>
      <button type="button" className="icon-btn rail-models" title="新会话默认模型" aria-label="新会话默认模型" onClick={() => onModels("")}><SlidersHorizontal size={18}/></button>
      {onLogout && <button type="button" className="icon-btn rail-models" title="锁定退出" aria-label="锁定退出" onClick={onLogout}><LockKeyhole size={17}/></button>}
      <SkinPicker skin={skin} onChange={onSkinChange}/>
      <button type="button" className="icon-btn" title="引擎与 API" aria-label="引擎与 API" onClick={onSettings}><Settings2 size={19}/></button>
    </nav>
    <div className="workspace-roster" id="workspace-roster">
      <div className="sidebar-top">
        <button type="button" className="sidebar-brand" title="返回首页" onClick={() => { onGoHome(); onCloseMobile(); }}>
          <img src="/icon.svg?v=306ff00b7d" width="21" height="21" alt=""/>PM Orchestrator
        </button>
        <button type="button" className="icon-btn" aria-label="新建会话" title="新建会话"
          onClick={() => { onOpenNewDialog(); onCloseMobile(); }}>
          <SquarePen size={17}/>
        </button>
      </div>
      <div className="sidebar-search-wrap">
        <div className="search-box">
          <Search size={15} aria-hidden/>
          <input id="roster-search" ref={search} type="search" className="search-input" aria-label="搜索工作区、会话或成员，按回车搜索消息"
            aria-keyshortcuts="Control+k Meta+k" placeholder="搜索会话、成员或消息" value={query}
            onKeyDown={event => {
              if (event.key === "Enter" && !event.nativeEvent.isComposing && event.nativeEvent.keyCode !== 229 && canSearchMessages) {
                event.preventDefault();
                setSearchMessages(true);
              }
            }}
            onChange={event => setQuery(event.target.value)}/>
          {query ? <button type="button" className="icon-btn clear-search" aria-label="清空搜索" onClick={() => {
            setQuery(""); search.current?.focus();
          }}><X size={14}/></button> : <kbd aria-hidden="true">{typeof navigator !== "undefined" && /Mac|iPhone|iPad/.test(navigator.platform) ? "⌘ K" : "Ctrl K"}</kbd>}
        </div>
        {config && needle && <button type="button" className="search-messages-btn" aria-haspopup="dialog"
          disabled={!canSearchMessages} onClick={() => setSearchMessages(true)}>
          <MessagesSquare size={15} aria-hidden/>搜索消息<span>当前工作区</span><kbd aria-hidden="true">Enter</kbd>
        </button>}
        {config && searchMessages && <MessageSearch initial={query.trim()} workspace={config.workspace} projects={projects}
          onClose={() => { setSearchMessages(false); search.current?.focus(); }}
          onSelect={hit => { setSearchMessages(false); setQuery(""); onSelectProject(hit.project_id, "chat", hit); onCloseMobile(); }}/>}
      </div>
      <div className="sidebar-scroll" onScroll={closeSessionMenu}>
        <div className="roster-group pm-roster">
          <button type="button" className="roster-item" aria-current={pmSelected ? "page" : undefined}
            title={pmCaption} onClick={() => go("chat")}>
            <BotAvatar roleId="pm" size={39} mood={pmMood}/>
            <span className="roster-item-body">
              <span className="roster-item-top">
                <span className="roster-name">PM 主助手</span>
                {pmMood !== "idle" ? <small data-tone={pmMood}>{pmLabel}</small> :
                  last && <time className="roster-time">{new Date(last.created_at).toLocaleTimeString("zh-CN", {hour:"2-digit",minute:"2-digit"})}</time>}
              </span>
              <span className="roster-preview">{pmCaption}</span>
            </span>
          </button>
          {primary && primary.project_id !== selectedProjectId && <button type="button" className="primary-link" onClick={() => {
            onSelectProject(primary.project_id, "chat"); onCloseMobile();
          }}>回到主会话<ChevronRight size={13}/></button>}
        </div>
        {config && workspaceNavigation && <WorkspaceList workspace={config.workspace} navigation={workspaceNavigation}
          needle={needle} activeCount={projects.filter(p => p.session_state === "active").length}/>}
        {planned.length > 0 && <RosterGroup {...common} kind="plan" roster={planned}/>}
        {assigned && <RosterGroup {...common} kind="team" roster={team}/>}
        {!assigned && !preview && detail?.mode !== "demo" &&
          <RosterGroup {...common} kind="available" roster={available} startOpen={!projects.length}/>}
        <SessionTree projects={projects} workspace={config?.workspace ?? ""} selectedId={selectedProjectId}
          selectedRecovery={awaitingQA ? "verification" : awaitingRedispatch ? "redispatch" : undefined}
          selectedHasPlan={detail ? detail.workflow.mode === "plan" && !!detail.workflow.plan && !detail.running : undefined}
          needle={needle} onSelect={onSelectProject} onNew={(path, demo) => { onOpenNewDialog(path, demo); onCloseMobile(); }}
          onChange={onSessionChange}/>
      </div>
      <div className="sidebar-footer">
        <button type="button" className="default-model" title={"新会话默认模型 · " + provider} onClick={() => onModels("")}>
          <SlidersHorizontal size={16}/><span><strong>新会话默认模型</strong><small>{provider}</small></span>
        </button>
        {onLogout && <button type="button" className="icon-btn" title="锁定退出" aria-label="锁定退出" onClick={onLogout}><LockKeyhole size={16}/></button>}
      </div>
    </div>
  </aside>;
}
