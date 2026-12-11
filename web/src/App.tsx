import { useCallback, useEffect, useRef, useState } from "react";
import {
  createProject,
  decideApproval,
  getConfig,
  getProject,
  getRoles,
  listProjects,
  submitAnswer,
  submitIterate,
  subscribeProjectEvents,
} from "./api/client";
import { ChatStage } from "./components/ChatStage";
import { EvidenceView } from "./components/EvidenceView";
import { NewProjectDialog } from "./components/NewProjectDialog";
import { RightDrawer } from "./components/RightDrawer";
import { RolesView } from "./components/RolesView";
import { Sidebar, type ActiveView } from "./components/Sidebar";
import { SpecView } from "./components/SpecView";
import { WorkOrdersView } from "./components/WorkOrdersView";
import type {
  ConfigResponse,
  CreateProjectPayload,
  ProjectDetailResponse,
  ProjectSummary,
  RoleManifest,
} from "./types/api";

const VALID_VIEWS: readonly ActiveView[] = [
  "chat",
  "tasks",
  "spec",
  "evidence",
  "roles",
];

function readUrlState(): {
  projectId: string | null;
  view: ActiveView;
  botId: string;
  statusFilter: string;
} {
  const params = new URLSearchParams(window.location.search);
  const rawView = params.get("view") as ActiveView | null;
  return {
    projectId: params.get("project"),
    view: rawView && VALID_VIEWS.includes(rawView) ? rawView : "chat",
    botId: params.get("bot") || "pm",
    statusFilter: params.get("status") || "all",
  };
}

function writeUrlState(state: {
  projectId: string | null;
  view: ActiveView;
  botId: string;
  statusFilter: string;
}) {
  const params = new URLSearchParams();
  if (state.projectId) params.set("project", state.projectId);
  if (state.view !== "chat") params.set("view", state.view);
  if (state.botId !== "pm") params.set("bot", state.botId);
  if (state.statusFilter !== "all") params.set("status", state.statusFilter);
  const query = params.toString();
  const next = query ? `${window.location.pathname}?${query}` : window.location.pathname;
  window.history.replaceState(null, "", next);
}

export function App() {
  const initial = readUrlState();
  const [skin, setSkin] = useState<"midnight" | "daylight">(() => {
    const saved = window.localStorage.getItem("pm-orch-skin");
    return saved === "daylight" ? "daylight" : "midnight";
  });
  const [config, setConfig] = useState<ConfigResponse | null>(null);
  const [roles, setRoles] = useState<RoleManifest[]>([]);
  const [projects, setProjects] = useState<ProjectSummary[]>([]);
  const [selectedProjectId, setSelectedProjectId] = useState<string | null>(
    initial.projectId
  );
  const [activeView, setActiveView] = useState<ActiveView>(initial.view);
  const [activeBotId, setActiveBotId] = useState<string>(initial.botId);
  const [statusFilter, setStatusFilter] = useState<string>(initial.statusFilter);
  const [detail, setDetail] = useState<ProjectDetailResponse | null>(null);

  const [drawerOpen, setDrawerOpen] = useState<boolean>(
    () => window.innerWidth >= 1220
  );
  const [mobileSidebarOpen, setMobileSidebarOpen] = useState(false);
  const [bootLoading, setBootLoading] = useState(true);
  const [errorMessage, setErrorMessage] = useState("");
  const [actionBusy, setActionBusy] = useState(false);
  const [streamConnected, setStreamConnected] = useState(false);
  const [newDialogOpen, setNewDialogOpen] = useState(false);

  const lastSeqRef = useRef(0);
  const refreshTimerRef = useRef<number | null>(null);

  useEffect(() => {
    document.documentElement.setAttribute("data-skin", skin);
    window.localStorage.setItem("pm-orch-skin", skin);
  }, [skin]);

  useEffect(() => {
    writeUrlState({
      projectId: selectedProjectId,
      view: activeView,
      botId: activeBotId,
      statusFilter,
    });
  }, [selectedProjectId, activeView, activeBotId, statusFilter]);

  const loadWorkspaceMeta = useCallback(async () => {
    const [cfg, roleList, projectList] = await Promise.all([
      getConfig(),
      getRoles(),
      listProjects(),
    ]);
    setConfig(cfg);
    setRoles(roleList);
    setProjects(projectList);
    return projectList;
  }, []);

  const loadProjectDetail = useCallback(async (projectId: string) => {
    try {
      const res = await getProject(projectId);
      setDetail(res);
      lastSeqRef.current = res.events.reduce(
        (acc, item) => (item.seq > acc ? item.seq : acc),
        0
      );
      setErrorMessage("");
    } catch (err) {
      setErrorMessage(
        err instanceof Error ? err.message : "加载项目详情失败"
      );
    }
  }, []);

  const refreshAll = useCallback(async () => {
    try {
      const list = await loadWorkspaceMeta();
      setErrorMessage("");
      if (selectedProjectId && list.some((p) => p.project_id === selectedProjectId)) {
        await loadProjectDetail(selectedProjectId);
      } else if (list[0]) {
        setSelectedProjectId(list[0].project_id);
      } else {
        setDetail(null);
      }
    } catch (err) {
      setErrorMessage(
        err instanceof Error
          ? err.message
          : "无法连接到 PM Orchestrator 后端服务，请确认已启动 pm-orchestrator serve。"
      );
    }
  }, [loadWorkspaceMeta, loadProjectDetail, selectedProjectId]);

  useEffect(() => {
    let active = true;
    setBootLoading(true);
    loadWorkspaceMeta()
      .then((list) => {
        if (!active) return;
        setErrorMessage("");
        setSelectedProjectId((current) => {
          if (current && list.some((item) => item.project_id === current)) {
            return current;
          }
          return list[0]?.project_id ?? null;
        });
      })
      .catch((err) => {
        if (!active) return;
        setErrorMessage(
          err instanceof Error
            ? err.message
            : "无法连接到 PM Orchestrator 后端服务，请先运行 pm-orchestrator serve。"
        );
      })
      .finally(() => {
        if (active) setBootLoading(false);
      });
    return () => {
      active = false;
    };
  }, [loadWorkspaceMeta]);

  useEffect(() => {
    if (!selectedProjectId) {
      setDetail(null);
      setStreamConnected(false);
      return;
    }
    void loadProjectDetail(selectedProjectId);
  }, [selectedProjectId, loadProjectDetail]);

  useEffect(() => {
    if (!selectedProjectId) return;

    const scheduleSync = () => {
      if (refreshTimerRef.current !== null) return;
      refreshTimerRef.current = window.setTimeout(() => {
        refreshTimerRef.current = null;
        void loadProjectDetail(selectedProjectId);
        void listProjects()
          .then(setProjects)
          .catch(() => undefined);
      }, 150);
    };

    const unsubscribe = subscribeProjectEvents(
      selectedProjectId,
      lastSeqRef.current,
      {
        onOpen: () => setStreamConnected(true),
        onEvent: (event) => {
          if (event.seq > lastSeqRef.current) {
            lastSeqRef.current = event.seq;
          }
          scheduleSync();
        },
        onState: () => scheduleSync(),
        onError: () => setStreamConnected(false),
      }
    );

    return () => {
      unsubscribe();
      setStreamConnected(false);
      if (refreshTimerRef.current !== null) {
        window.clearTimeout(refreshTimerRef.current);
        refreshTimerRef.current = null;
      }
    };
  }, [selectedProjectId, loadProjectDetail]);

  useEffect(() => {
    if (!selectedProjectId || !detail?.running || streamConnected) return;
    const timer = window.setInterval(() => {
      void loadProjectDetail(selectedProjectId);
    }, 1500);
    return () => window.clearInterval(timer);
  }, [selectedProjectId, detail?.running, streamConnected, loadProjectDetail]);

  async function handleCreateProject(payload: CreateProjectPayload) {
    setActionBusy(true);
    try {
      const created = await createProject(payload);
      setDetail(created);
      lastSeqRef.current = created.events.reduce(
        (acc, item) => (item.seq > acc ? item.seq : acc),
        0
      );
      setSelectedProjectId(created.view.project_id);
      setActiveBotId("pm");
      setActiveView("chat");
      setStatusFilter("all");
      const list = await listProjects();
      setProjects(list);
      setErrorMessage("");
    } finally {
      setActionBusy(false);
    }
  }

  async function handleAnswer(answer: string) {
    if (!selectedProjectId) return;
    setActionBusy(true);
    try {
      const next = await submitAnswer(selectedProjectId, answer);
      setDetail(next);
      const list = await listProjects();
      setProjects(list);
    } finally {
      setActionBusy(false);
    }
  }

  async function handleIterate(feedback: string) {
    if (!selectedProjectId) return;
    setActionBusy(true);
    try {
      const next = await submitIterate(selectedProjectId, feedback);
      setDetail(next);
      const list = await listProjects();
      setProjects(list);
    } finally {
      setActionBusy(false);
    }
  }

  async function handleDecideApproval(
    approvalId: string,
    payload: { approved: boolean; approver: string; reason: string }
  ) {
    if (!selectedProjectId) return;
    setActionBusy(true);
    try {
      const next = await decideApproval(selectedProjectId, approvalId, payload);
      setDetail(next);
      const list = await listProjects();
      setProjects(list);
    } finally {
      setActionBusy(false);
    }
  }

  return (
    <div className="grok-shell">
      {mobileSidebarOpen ? (
        <div
          className="drawer-backdrop"
          onClick={() => setMobileSidebarOpen(false)}
        />
      ) : null}

      <Sidebar
        open={mobileSidebarOpen}
        skin={skin}
        config={config}
        roles={roles}
        projects={projects}
        selectedProjectId={selectedProjectId}
        detail={detail}
        activeView={activeView}
        activeBotId={activeBotId}
        onSelectProject={(pid) => {
          setSelectedProjectId(pid);
          setActiveBotId("pm");
          setActiveView("chat");
        }}
        onSelectBot={(id) => {
          setActiveBotId(id);
          setActiveView("chat");
        }}
        onSelectView={setActiveView}
        onOpenNewDialog={() => setNewDialogOpen(true)}
        onToggleSkin={() =>
          setSkin((prev) => (prev === "midnight" ? "daylight" : "midnight"))
        }
        onCloseMobile={() => setMobileSidebarOpen(false)}
      />

      <div className="main-stage">
        {errorMessage ? (
          <div className="error-strip" role="alert">
            <span>{errorMessage}</span>
            <button
              type="button"
              className="btn"
              onClick={() => void refreshAll()}
            >
              重连
            </button>
          </div>
        ) : null}

        {bootLoading ? (
          <div className="welcome-stage" aria-label="正在加载工作台">
            <div className="skeleton-stack">
              <div className="skeleton-bar" style={{ width: "42%" }} />
              <div className="skeleton-bar" style={{ width: "78%" }} />
              <div className="skeleton-bar" style={{ width: "60%" }} />
            </div>
          </div>
        ) : activeView === "chat" ? (
          <ChatStage
            key={`${selectedProjectId ?? "empty"}:${activeBotId}`}
            config={config}
            detail={detail}
            roles={roles}
            activeBotId={activeBotId}
            drawerOpen={drawerOpen}
            streamConnected={streamConnected}
            busy={actionBusy}
            onOpenMobileSidebar={() => setMobileSidebarOpen(true)}
            onToggleDrawer={() => setDrawerOpen((prev) => !prev)}
            onOpenNewDialog={() => setNewDialogOpen(true)}
            onRefresh={() => void refreshAll()}
            onSelectBot={(id) => setActiveBotId(id)}
            onQuickCreate={handleCreateProject}
            onAnswer={handleAnswer}
            onIterate={handleIterate}
            onDecideApproval={handleDecideApproval}
          />
        ) : activeView === "tasks" ? (
          <WorkOrdersView
            key={selectedProjectId ?? "empty"}
            detail={detail}
            statusFilter={statusFilter}
            onStatusFilterChange={setStatusFilter}
            onOpenMobileSidebar={() => setMobileSidebarOpen(true)}
            onOpenNewDialog={() => setNewDialogOpen(true)}
            onInspectBot={(id) => {
              setActiveBotId(id);
              setActiveView("chat");
              setDrawerOpen(true);
            }}
          />
        ) : activeView === "spec" ? (
          <SpecView
            key={selectedProjectId ?? "empty"}
            detail={detail}
            onOpenMobileSidebar={() => setMobileSidebarOpen(true)}
          />
        ) : activeView === "evidence" ? (
          <EvidenceView
            detail={detail}
            onOpenMobileSidebar={() => setMobileSidebarOpen(true)}
          />
        ) : (
          <RolesView
            roles={roles}
            onOpenMobileSidebar={() => setMobileSidebarOpen(true)}
          />
        )}
      </div>

      {activeView === "chat" ? (
        <RightDrawer
          open={drawerOpen}
          detail={detail}
          roles={roles}
          activeBotId={activeBotId}
          onClose={() => setDrawerOpen(false)}
          onSelectBot={(id) => setActiveBotId(id)}
        />
      ) : null}

      <NewProjectDialog
        open={newDialogOpen}
        config={config}
        onClose={() => setNewDialogOpen(false)}
        onCreate={handleCreateProject}
      />
    </div>
  );
}

export default App;
