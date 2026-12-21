import { useMemo, useState } from "react";
import { Network, SlidersHorizontal } from "lucide-react";
import type {
  ConfigResponse,
  HarnessesResponse,
  ProjectDetailResponse,
  ProjectSummary,
  SessionChange,
  RoleManifest,
} from "../types/api";
import { defaultHarness, engineLabel, formatTime, memberLabel, modelLabel, roleLabel } from "../utils/format";
import { currentOrders } from "../utils/progress";
import { readPreference, savePreference } from "../utils/preferences";
import { primarySession } from "../utils/primarySession";
import { SessionTree } from "./SessionTree";
import { BotAvatar, type BotMood } from "./BotAvatar";
import {
  ChevronDownIcon,
  PlusIcon,
  SearchIcon,
  ShieldIcon,
  SparkIcon,
  SpecIcon,
  SunMoonIcon,
  TasksIcon,
} from "./Icons";

export type ActiveView = "home" | "chat" | "board" | "tasks" | "spec" | "evidence";


interface SidebarProps {
  engines?: HarnessesResponse | null;
  onSettings: () => void;
  onModels: (role: string) => void;
  open: boolean;
  skin: "midnight" | "daylight";
  config: ConfigResponse | null;
  roles: RoleManifest[];
  projects: ProjectSummary[];
  selectedProjectId: string | null;
  detail: ProjectDetailResponse | null;
  activeView: ActiveView;
  activeBotId: string;
  onSelectProject: (projectId: string, view?: "chat" | "board") => void;
  onGoHome: () => void;
  onSelectBot: (instanceId: string) => void;
  onSelectView: (view: ActiveView) => void;
  onOpenNewDialog: (path?: string, demo?: boolean) => void;
  onSessionChange: SessionChange;
  onToggleSkin: () => void;
  onLogout?: () => void;
  onCloseMobile: () => void;
}

function moodForStatus(status: string, running = false): BotMood {
  if (running || status === "in_progress" || status === "planning" || status === "execution") {
    return "working";
  }
  if (status === "clarifying" || status === "waiting_user" || status === "waiting_approval" || status === "rework") {
    return "waiting";
  }
  if (status === "blocked" || status === "reconciling_operation") {
    return "alert";
  }
  return "idle";
}

function shortClock(iso: string): string {
  if (!iso) return "";
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return "";
  return date.toLocaleTimeString("zh-CN", {
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  });
}

export function Sidebar({
  engines,
  onSettings,
  onModels,
  open,
  skin,
  config,
  roles,
  projects,
  selectedProjectId,
  detail,
  activeView,
  activeBotId,
  onSelectProject,
  onGoHome,
  onSelectBot,
  onSelectView,
  onOpenNewDialog,
  onSessionChange,
  onToggleSkin,
  onLogout,
  onCloseMobile,
}: SidebarProps) {
  const [query, setQuery] = useState("");
  const [rosterCollapsed, setRosterCollapsed] = useState<boolean>(
    () => readPreference("pm-orch-collapse-roster") === "1"
  );

  function toggleRoster() {
    setRosterCollapsed(!rosterCollapsed);
    savePreference("pm-orch-collapse-roster", rosterCollapsed ? "0" : "1");
  }

  const needle = query.trim().toLowerCase();
  const primary = primarySession(projects);

  const teamRoster = useMemo(() => {
    const orderStatusByInstance = new Map<string, string>();
    if (detail) {
      if (detail.workflow.mode !== "execute") {
        return detail.workflow.consultants.map(roleId => ({
          instanceId: roleId, roleId, label: roleLabel(roleId), status: detail.running ? "in_progress" : "idle"
        }));
      }
      const orders = currentOrders(detail);
      for (const order of orders) {
        orderStatusByInstance.set(order.instance_id, order.status);
      }
      const members = detail.brief?.selected_members ?? [];
      const seen = new Set<string>();
      const rows: Array<{
        instanceId: string;
        roleId: string;
        label: string;
        status: string;
      }> = [];

      for (const member of members) {
        seen.add(member.instance_id);
        const orderStatus = orderStatusByInstance.get(member.instance_id) ?? "pending";
        rows.push({
          instanceId: member.instance_id,
          roleId: member.role_id,
          label: memberLabel(member.role_id, member.instance_id),
          status: orderStatus,
        });
      }

      // Include dynamically added support orders (e.g., mid-run DevOps or Security review)
      for (const order of orders) {
        if (seen.has(order.instance_id)) continue;
        seen.add(order.instance_id);
        rows.push({
          instanceId: order.instance_id,
          roleId: order.role_id,
          label: memberLabel(order.role_id, order.instance_id),
          status: order.status,
        });
      }
      return rows;
    }

    return roles
      .filter((r) => r.id !== "pm")
      .map((role) => ({
        instanceId: role.id,
        roleId: role.id,
        label: roleLabel(role.id),
        status: "idle",
      }));
  }, [detail, roles]);

  const filteredRoster = useMemo(() => {
    if (!needle) return teamRoster;
    return teamRoster.filter(
      (item) =>
        item.label.toLowerCase().includes(needle) ||
        item.instanceId.toLowerCase().includes(needle) ||
        item.roleId.toLowerCase().includes(needle)
    );
  }, [teamRoster, needle]);


  const workOrdersEnabled = config?.features?.work_orders_enabled ?? true;
  const pmNeedsAttention =
    detail?.workflow.mode === "execute" &&
    (detail.view.status === "clarifying" ||
      detail.view.status === "waiting_user" ||
      detail.view.status === "waiting_approval");

  const readyLocal = engines?.harnesses.find(
    (h) => h.backend !== "custom_api" && h.authenticated
  );
  const providerCaption = engines?.defaults ? modelLabel(engines, engines.defaults) : readyLocal
    ? `${readyLocal.display_name}${readyLocal.default_model ? ` · ${readyLocal.default_model}` : ""}`
    : config?.llm.provider_mode === "openai_official"
    ? `OpenAI · ${config.llm.model}`
    : config?.llm.provider_mode === "openai_compatible"
    ? `兼容 API · ${config.llm.model}`
    : "离线演示模式";

  return (
    <aside
      className={open ? "sidebar is-open" : "sidebar"}
      aria-label="团队联系人与项目侧边栏"
    >
      <div className="sidebar-top">
        <button
          type="button"
          className="sidebar-brand"
          title="返回首页"
          onClick={() => {
            onGoHome();
            onCloseMobile();
          }}
        >
          <img src="/icon.svg?v=306ff00b7d" width="24" height="24" alt="" />
          <span>PM Orchestrator</span>
        </button>
        <div className="sidebar-top-actions">
          <button
            type="button"
            className="icon-btn"
            aria-label={skin === "midnight" ? "切换浅色皮肤" : "切换暗黑皮肤"}
            title={skin === "midnight" ? "切换 Daylight 浅色" : "切换 Midnight 暗黑"}
            onClick={onToggleSkin}
          >
            <SunMoonIcon size={15} />
          </button>
          <button
            type="button"
            className="icon-btn"
            aria-label="新建协作项目"
            title="新建协作项目"
            onClick={() => {
              onOpenNewDialog();
              onCloseMobile();
            }}
          >
            <PlusIcon size={16} />
          </button>
        </div>
      </div>

      <div className="sidebar-search-wrap">
        <div className="search-box">
          <SearchIcon size={14} />
          <label htmlFor="roster-search" className="visually-hidden">
            搜索项目或团队成员
          </label>
          <input
            id="roster-search"
            type="search"
            className="search-input"
            placeholder="搜索项目或成员…"
            value={query}
            onChange={(event) => setQuery(event.target.value)}
          />
        </div>
      </div>

      <div className="sidebar-scroll">
        {/* Pinned PM Channel */}
        <div className="roster-group">
          <div className="roster-group-head">
            {primary && primary.project_id !== selectedProjectId ? (
              <button type="button" className="primary-link" onClick={() => {
                onSelectProject(primary.project_id, "chat");
                onCloseMobile();
              }}>回到主会话</button>
            ) : <span>{primary ? "工作区主会话" : "主协调频道"}</span>}
            {detail?.workflow.mode === "execute" && (
              <span className="mono-xs">
                {workOrdersEnabled || detail.mode === "demo" ? `步骤 ${detail.current_step}/5` : "轻量执行"}
              </span>
            )}
          </div>
          <button
            type="button"
            className={
              activeView === "chat" && activeBotId === "pm"
                ? "roster-item is-active"
                : "roster-item"
            }
            onClick={() => {
              if (primary && !selectedProjectId) {
                onSelectProject(primary.project_id, "chat");
                onCloseMobile();
                return;
              }
              onSelectBot("pm");
              onSelectView("chat");
              onCloseMobile();
            }}
          >
            <BotAvatar
              roleId="pm"
              size={38}
              mood={
                detail
                  ? moodForStatus(detail.view.status, detail.running)
                  : "idle"
              }
            />
            <div className="roster-item-body">
              <div className="roster-item-top">
                <span className="roster-name">PM 主控室</span>
                <span className="roster-time">
                  {detail?.messages[detail.messages.length - 1]
                    ? shortClock(
                        detail.messages[detail.messages.length - 1].created_at
                      )
                    : ""}
                </span>
              </div>
              <div className="roster-item-bottom">
                <span className="roster-preview">
                  {detail
                    ? detail.title || detail.view.user_request
                    : primary?.title || primary?.user_request || "直接发需求，按需安排成员"}
                </span>
                {pmNeedsAttention ? (
                  <span className="unread-pill unread-pill--warn">待办</span>
                ) : detail?.running ? (
                  <span className="unread-pill">运行</span>
                ) : null}
              </div>
            </div>
          </button>
        </div>

        {/* Team Member Bots Roster */}
        <div className="roster-group">
          <button
            type="button"
            className="roster-group-head roster-group-toggle"
            aria-expanded={!rosterCollapsed}
            onClick={toggleRoster}
          >
            <span className="roster-group-title">
              <ChevronDownIcon
                size={12}
                className={
                  rosterCollapsed ? "group-chevron is-collapsed" : "group-chevron"
                }
              />
              <span>{detail ? "本项目团队成员" : "内置角色花名册"}</span>
            </span>
            <span className="mono-xs">{filteredRoster.length}</span>
          </button>
          {!rosterCollapsed &&
            filteredRoster.map((member) => {
              const selected =
                Boolean(detail) &&
                activeView === "chat" &&
                activeBotId === member.instanceId;
              const badge =
                member.status === "blocked" ? (
                  <span className="unread-pill unread-pill--bad">!</span>
                ) : member.status === "accepted" ? (
                  <span className="unread-pill unread-pill--ok">✓</span>
                ) : null;

              if (!detail) {
                return (
                  <button key={member.instanceId} className="roster-item role-model-btn" type="button"
                    title={`选择模型 · ${modelLabel(engines ?? null, defaultHarness(engines ?? null), member.roleId)}`}
                    onClick={() => onModels(member.roleId)}>
                    <BotAvatar
                      roleId={member.roleId}
                      instanceId={member.instanceId}
                      size={28}
                      mood="idle"
                    />
                    <div className="roster-item-body">
                      <div className="roster-item-top">
                        <span className="roster-name">{member.label}</span>
                      </div>
                    </div>
                    <ChevronDownIcon size={13} />
                  </button>
                );
              }

              return (
                <button
                  key={member.instanceId}
                  type="button"
                  className={selected ? "roster-item is-active" : "roster-item"}
                  onClick={() => {
                    onSelectBot(member.instanceId);
                    onSelectView("chat");
                    onCloseMobile();
                  }}
                >
                  <BotAvatar
                    roleId={member.roleId}
                    instanceId={member.instanceId}
                    size={28}
                    mood={moodForStatus(member.status)}
                  />
                  <div className="roster-item-body">
                    <div className="roster-item-top">
                      <span className="roster-name">{member.label}</span>
                      {badge}
                    </div>
                  </div>
                </button>
              );
            })}
        </div>

        <SessionTree
          projects={projects}
          workspace={config?.workspace ?? ""}
          selectedId={selectedProjectId}
          needle={needle}
          onSelect={onSelectProject}
          onNew={(path, demo) => {
            onOpenNewDialog(path, demo);
            onCloseMobile();
          }}
          onChange={onSessionChange}
        />
      </div>

      <nav className="sidebar-nav" aria-label="视图切换">
        <button type="button" className="nav-row" onClick={() => onModels("")}>
          <SlidersHorizontal size={15} /><span>模型选择</span>
        </button>
        <button type="button" className="nav-row" onClick={onSettings}>
          <SparkIcon size={15} /><span>引擎与 API</span>
        </button>
        <button type="button" className={activeView === "board" ? "nav-row is-active" : "nav-row"}
          aria-current={activeView === "board" ? "page" : undefined}
          onClick={() => { onSelectView("board"); onCloseMobile(); }}>
          <Network size={15} /><span>智能看板</span>
        </button>
        {workOrdersEnabled && (
          <button
            type="button"
            className={activeView === "tasks" ? "nav-row is-active" : "nav-row"}
            onClick={() => {
              onSelectView("tasks");
              onCloseMobile();
            }}
          >
            <TasksIcon size={15} />
            <span>工单与进度</span>
            <span className="nav-row-badge">
              {detail?.view.work_orders.length ?? 0}
            </span>
          </button>
        )}

        <button
          type="button"
          className={activeView === "spec" ? "nav-row is-active" : "nav-row"}
          onClick={() => {
            onSelectView("spec");
            onCloseMobile();
          }}
        >
          <SpecIcon size={15} />
          <span>方案与契约</span>
          <span className="nav-row-badge">
            {detail?.specs.length ? `v${detail.view.current_spec_version}` : "0"}
          </span>
        </button>

        <button
          type="button"
          className={activeView === "evidence" ? "nav-row is-active" : "nav-row"}
          onClick={() => {
            onSelectView("evidence");
            onCloseMobile();
          }}
        >
          <ShieldIcon size={15} />
          <span>证据与审批</span>
          <span className="nav-row-badge">
            {(detail?.evidence.length ?? 0) +
              (detail?.approval_requests.length ?? 0)}
          </span>
        </button>
      </nav>

      <div className="sidebar-footer" title={config?.workspace ?? ""}>
        <div className="user-pill">
          <span className="user-initial">PM</span>
          <span className="user-pill-label">{detail?.mode === "live" ? engineLabel(detail.harness_config) : providerCaption}</span>
        </div>
        {onLogout ? <button className="token-lock" onClick={onLogout}>锁定退出</button> : <span className="mono-xs">
          {detail ? formatTime(detail.events[detail.events.length - 1]?.created_at ?? "").slice(0, 5) : "v0.3"}
        </span>}
      </div>
    </aside>
  );
}
