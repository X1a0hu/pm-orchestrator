import { useMemo, useState } from "react";
import type {
  ConfigResponse,
  ProjectDetailResponse,
  ProjectSummary,
  RoleManifest,
} from "../types/api";
import { formatTime, statusLabel } from "../utils/format";
import { BotAvatar, type BotMood } from "./BotAvatar";
import {
  PluginsIcon,
  PlusIcon,
  SearchIcon,
  ShieldIcon,
  SpecIcon,
  SunMoonIcon,
  TasksIcon,
} from "./Icons";

export type ActiveView = "chat" | "tasks" | "spec" | "evidence" | "roles";

interface SidebarProps {
  open: boolean;
  skin: "midnight" | "daylight";
  config: ConfigResponse | null;
  roles: RoleManifest[];
  projects: ProjectSummary[];
  selectedProjectId: string | null;
  detail: ProjectDetailResponse | null;
  activeView: ActiveView;
  activeBotId: string;
  onSelectProject: (projectId: string) => void;
  onSelectBot: (instanceId: string) => void;
  onSelectView: (view: ActiveView) => void;
  onOpenNewDialog: () => void;
  onToggleSkin: () => void;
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
  onSelectBot,
  onSelectView,
  onOpenNewDialog,
  onToggleSkin,
  onCloseMobile,
}: SidebarProps) {
  const [query, setQuery] = useState("");
  const needle = query.trim().toLowerCase();

  const teamRoster = useMemo(() => {
    const ordersByInstance = new Map<string, string>();
    const orderStatusByInstance = new Map<string, string>();
    if (detail) {
      for (const order of detail.view.work_orders) {
        ordersByInstance.set(order.instance_id, order.goal);
        orderStatusByInstance.set(order.instance_id, order.status);
      }
      const members = detail.brief?.selected_members ?? [];
      const seen = new Set<string>();
      const rows: Array<{
        instanceId: string;
        roleId: string;
        label: string;
        preview: string;
        status: string;
      }> = [];

      for (const member of members) {
        seen.add(member.instance_id);
        const orderStatus = orderStatusByInstance.get(member.instance_id) ?? "pending";
        const deliverable = [...detail.deliverables]
          .reverse()
          .find((item) => item.instance_id === member.instance_id);
        const preview =
          deliverable?.changed_files[0]
            ? `${statusLabel(orderStatus)} · ${deliverable.changed_files[0]}`
            : deliverable?.summary ||
              `${statusLabel(orderStatus)} · ${member.rationale}`;
        rows.push({
          instanceId: member.instance_id,
          roleId: member.role_id,
          label: member.instance_id,
          preview,
          status: orderStatus,
        });
      }

      // Include dynamically added support orders (e.g., mid-run DevOps or Security review)
      for (const order of detail.view.work_orders) {
        if (seen.has(order.instance_id)) continue;
        seen.add(order.instance_id);
        rows.push({
          instanceId: order.instance_id,
          roleId: order.role_id,
          label: order.instance_id,
          preview: `${statusLabel(order.status)} · ${order.blocked_reason || order.goal}`,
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
        label: role.id,
        preview: role.name,
        status: "idle",
      }));
  }, [detail, roles]);

  const filteredRoster = useMemo(() => {
    if (!needle) return teamRoster;
    return teamRoster.filter(
      (item) =>
        item.label.toLowerCase().includes(needle) ||
        item.roleId.toLowerCase().includes(needle) ||
        item.preview.toLowerCase().includes(needle)
    );
  }, [teamRoster, needle]);

  const filteredProjects = useMemo(() => {
    if (!needle) return projects;
    return projects.filter(
      (item) =>
        item.project_id.toLowerCase().includes(needle) ||
        item.user_request.toLowerCase().includes(needle)
    );
  }, [projects, needle]);

  const pmNeedsAttention =
    detail &&
    (detail.view.status === "clarifying" ||
      detail.view.status === "waiting_user" ||
      detail.view.status === "waiting_approval");

  const providerCaption =
    config?.llm.provider_mode === "openai_official"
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
        <span className="sidebar-brand">
          <BotAvatar roleId="pm" size={22} />
          <span>PM Orchestrator</span>
        </span>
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
            <span>主协调频道</span>
            {detail ? (
              <span className="mono-xs">步骤 {detail.current_step}/5</span>
            ) : null}
          </div>
          <button
            type="button"
            className={
              activeView === "chat" && activeBotId === "pm"
                ? "roster-item is-active"
                : "roster-item"
            }
            onClick={() => {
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
                    ? detail.view.user_request
                    : "直接发需求，唤醒多角色研发团队"}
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
          <div className="roster-group-head">
            <span>{detail ? "本项目团队成员" : "内置角色花名册"}</span>
            <span className="mono-xs">{filteredRoster.length}</span>
          </div>
          {filteredRoster.map((member) => {
            const selected =
              activeView === "chat" && activeBotId === member.instanceId;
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
                  size={36}
                  mood={moodForStatus(member.status)}
                />
                <div className="roster-item-body">
                  <div className="roster-item-top">
                    <span className="roster-name">{member.label}</span>
                    <span className="roster-time">{member.roleId}</span>
                  </div>
                  <div className="roster-item-bottom">
                    <span className="roster-preview">{member.preview}</span>
                    {member.status === "blocked" ? (
                      <span className="unread-pill unread-pill--bad">!</span>
                    ) : member.status === "accepted" ? (
                      <span className="unread-pill unread-pill--ok">✓</span>
                    ) : null}
                  </div>
                </div>
              </button>
            );
          })}
        </div>

        {/* Workspace Projects Switcher */}
        {filteredProjects.length > 0 ? (
          <div className="roster-group">
            <div className="roster-group-head">
              <span>工作区项目会话</span>
              <span className="mono-xs">{filteredProjects.length}</span>
            </div>
            {filteredProjects.map((proj) => {
              const isCurrent = proj.project_id === selectedProjectId;
              return (
                <button
                  key={proj.project_id}
                  type="button"
                  className={isCurrent ? "roster-item is-active" : "roster-item"}
                  onClick={() => {
                    onSelectProject(proj.project_id);
                    onSelectBot("pm");
                    onSelectView("chat");
                    onCloseMobile();
                  }}
                >
                  <div className="roster-item-body">
                    <div className="roster-item-top">
                      <span className="roster-name">{proj.user_request}</span>
                      <span className="roster-time">
                        {shortClock(proj.updated_at)}
                      </span>
                    </div>
                    <div className="roster-item-bottom">
                      <span className="roster-preview">
                        {statusLabel(proj.status)} · v{proj.current_spec_version}
                      </span>
                      {proj.pending_approval_count > 0 ? (
                        <span className="unread-pill unread-pill--warn">
                          {proj.pending_approval_count}
                        </span>
                      ) : null}
                    </div>
                  </div>
                </button>
              );
            })}
          </div>
        ) : null}
      </div>

      {/* Bottom Utility Navigation (mirroring OpenMausBot's Tasks / Plugins / Account) */}
      <nav className="sidebar-nav" aria-label="视图切换">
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

        <button
          type="button"
          className={activeView === "roles" ? "nav-row is-active" : "nav-row"}
          onClick={() => {
            onSelectView("roles");
            onCloseMobile();
          }}
        >
          <PluginsIcon size={15} />
          <span>角色插件池</span>
          <span className="nav-row-badge">{roles.length}</span>
        </button>
      </nav>

      <div className="sidebar-footer" title={config?.workspace ?? ""}>
        <div className="user-pill">
          <span className="user-initial">PM</span>
          <span className="user-pill-label">{providerCaption}</span>
        </div>
        <span className="mono-xs">
          {detail ? formatTime(detail.events[detail.events.length - 1]?.created_at ?? "").slice(0, 5) : "v0.2"}
        </span>
      </div>
    </aside>
  );
}
