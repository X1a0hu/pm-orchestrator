import type { ConfigResponse, ProjectSummary } from "../types/api";
import { statusLabel } from "../utils/format";
import { PlusIcon, RefreshIcon, ShieldIcon } from "./Icons";

interface TopBarProps {
  config: ConfigResponse | null;
  projects: ProjectSummary[];
  selectedProjectId: string | null;
  streamConnected: boolean;
  onSelectProject: (projectId: string) => void;
  onOpenNewDialog: () => void;
  onRefresh: () => void;
  onOpenRoles: () => void;
}

export function TopBar({
  config,
  projects,
  selectedProjectId,
  streamConnected,
  onSelectProject,
  onOpenNewDialog,
  onRefresh,
  onOpenRoles,
}: TopBarProps) {
  const providerLabel =
    config?.llm.provider_mode === "openai_official"
      ? `OpenAI 官方 (${config.llm.model})`
      : config?.llm.provider_mode === "openai_compatible"
      ? `OpenAI 兼容 (${config.llm.model})`
      : "离线演示可用";

  return (
    <header className="topbar">
      <div className="topbar-inner">
        <div className="topbar-brand">
          <a
            href="?"
            className="wordmark"
            aria-label="PM Orchestrator 首页"
            onClick={(event) => {
              event.preventDefault();
              if (projects[0]) {
                onSelectProject(projects[0].project_id);
              }
            }}
          >
            <span className="wordmark-mark">
              <ShieldIcon />
            </span>
            <span>PM Orchestrator</span>
          </a>

          {projects.length > 0 ? (
            <div className="project-select-wrap">
              <label htmlFor="project-switcher" className="visually-hidden">
                切换项目
              </label>
              <select
                id="project-switcher"
                className="select"
                value={selectedProjectId ?? ""}
                onChange={(event) => onSelectProject(event.target.value)}
              >
                {projects.map((item) => (
                  <option key={item.project_id} value={item.project_id}>
                    {item.project_id} [{statusLabel(item.status)}]
                  </option>
                ))}
              </select>
            </div>
          ) : null}
        </div>

        <div className="topbar-controls">
          <span
            className={
              config?.llm.configured ? "chip chip--instrument" : "chip"
            }
            title={config?.llm.base_url ?? config?.workspace ?? ""}
          >
            {providerLabel}
          </span>

          {selectedProjectId ? (
            <span
              className={streamConnected ? "chip chip--ok" : "chip"}
              role="status"
            >
              {streamConnected ? "实时流已连接" : "轮询同步"}
            </span>
          ) : null}

          <button type="button" className="btn" onClick={onOpenRoles}>
            角色插件
          </button>

          <button
            type="button"
            className="btn btn--icon"
            aria-label="刷新当前状态"
            title="刷新当前状态"
            onClick={onRefresh}
          >
            <RefreshIcon />
          </button>

          <button
            type="button"
            className="btn btn--primary"
            onClick={onOpenNewDialog}
          >
            <PlusIcon />
            <span>新建项目</span>
          </button>
        </div>
      </div>
    </header>
  );
}
