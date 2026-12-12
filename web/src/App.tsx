import { useCallback, useEffect, useRef, useState } from "react";
import {
  createProject,
  changeSession,
  getAuthStatus,
  loginWithToken,
  logoutSession,
  switchWorkspace,
  decideApproval,
  getConfig,
  getHarnesses,
  saveModels,
  updateCustomAPI,
  getProject,
  getRoles,
  listProjects,
  submitAnswer,
  sendDialog,
  submitIterate,
  subscribeProjectEvents,
} from "./api/client";
import { WorkspaceDialog } from "./components/WorkspaceDialog";
import { TokenGate } from "./components/TokenGate";
import { ChatStage } from "./components/ChatStage";
import { EvidenceView } from "./components/EvidenceView";
import { NewProjectDialog } from "./components/NewProjectDialog";
import { HarnessSettingsDialog } from "./components/HarnessSettingsDialog";
import { ModelDialog } from "./components/ModelPicker";
import { defaultHarness } from "./utils/format";
import { RightDrawer } from "./components/RightDrawer";
import { Sidebar, type ActiveView } from "./components/Sidebar";
import { SpecView } from "./components/SpecView";
import { WorkOrdersView } from "./components/WorkOrdersView";
import type {
  ConfigResponse,
  HarnessesResponse,
  AuthStatusResponse,
  CreateProjectPayload,
  ProjectDetailResponse,
  ProjectSummary,
  RoleManifest,
  SessionChange,
} from "./types/api";

function clearSessionUrlParams() {
  const url = new URL(window.location.href);
  let changed = false;
  for (const key of ["project", "view", "bot", "status"]) {
    if (url.searchParams.has(key)) {
      url.searchParams.delete(key);
      changed = true;
    }
  }
  if (changed) {
    const query = url.searchParams.toString();
    const next = query ? `${url.pathname}?${query}` : url.pathname;
    window.history.replaceState(null, "", next);
  }
}

async function initializeAuth() {
  const url = new URL(window.location.href);
  const token = url.searchParams.get("token");
  let error = "";
  if (token !== null) {
    url.searchParams.delete("token");
    window.history.replaceState(window.history.state, "", url);
    try {
      await loginWithToken(token);
    } catch (err) {
      error = err instanceof Error ? err.message : "登录失败";
    }
  }
  return { status: await getAuthStatus(), error };
}

export function App() {
  const [skin, setSkin] = useState<"midnight" | "daylight">(() => {
    const saved = window.localStorage.getItem("pm-orch-skin");
    return saved === "daylight" ? "daylight" : "midnight";
  });
  const [auth, setAuth] = useState<AuthStatusResponse | null>(null);
  const [error, setError] = useState("");
  const startup = useRef<ReturnType<typeof initializeAuth> | null>(null);
  const toggleSkin = () => setSkin(prev => prev === "midnight" ? "daylight" : "midnight");

  useEffect(() => {
    document.documentElement.setAttribute("data-skin", skin);
    window.localStorage.setItem("pm-orch-skin", skin);
  }, [skin]);

  useEffect(() => {
    let active = true;
    const lock = () => {
      setError("");
      setAuth({ auth_required: true, authenticated: false });
    };
    window.addEventListener("pm:unauthorized", lock);
    startup.current ??= initializeAuth();
    startup.current.then(({ status, error }) => {
      if (!active) return;
      setError(error);
      setAuth(status);
    }).catch(() => {
      if (active) setError("无法连接到工作台");
    });
    return () => {
      active = false;
      window.removeEventListener("pm:unauthorized", lock);
    };
  }, []);

  async function logout() {
    try {
      setAuth(await logoutSession());
      setError("");
    } catch {
      window.alert("退出失败，请检查网络后重试");
    }
  }

  if (!auth) return <main className="token-page">
    {error ? <button onClick={() => window.location.reload()}>{error}，点击重试</button> : "正在连接…"}
  </main>;
  if (!auth.authenticated) return <TokenGate initialError={error} onLogin={setAuth} onToggleSkin={toggleSkin} />;
  return <Dashboard skin={skin} onToggleSkin={toggleSkin} onLogout={auth.auth_required ? logout : undefined} />;
}

function Dashboard({ skin, onToggleSkin, onLogout }: {
  skin: "midnight" | "daylight";
  onToggleSkin: () => void;
  onLogout?: () => void;
}) {
  const [config, setConfig] = useState<ConfigResponse | null>(null);
  const [roles, setRoles] = useState<RoleManifest[]>([]);
  const [projects, setProjects] = useState<ProjectSummary[]>([]);
  const [selectedProjectId, setSelectedProjectId] = useState<string | null>(null);
  const [activeView, setActiveView] = useState<ActiveView>("home");
  const [activeBotId, setActiveBotId] = useState<string>("pm");
  const [statusFilter, setStatusFilter] = useState<string>("all");
  const [detail, setDetail] = useState<ProjectDetailResponse | null>(null);

  const [drawerOpen, setDrawerOpen] = useState(false);
  useEffect(() => {
    const narrow = window.matchMedia("(max-width: 1219px)");
    const close = () => { if (narrow.matches) setDrawerOpen(false); };
    narrow.addEventListener("change", close);
    return () => narrow.removeEventListener("change", close);
  }, []);
  const [mobileSidebarOpen, setMobileSidebarOpen] = useState(false);
  const [bootLoading, setBootLoading] = useState(true);
  const [errorMessage, setErrorMessage] = useState("");
  const [actionBusy, setActionBusy] = useState(false);
  const [streamConnected, setStreamConnected] = useState(false);
  const [newSession, setNewSession] = useState<{ path?: string; demo?: boolean } | null>(null);
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [modelTarget, setModelTarget] = useState<{role: string; projectId?: string} | null>(null);
  const [engines, setEngines] = useState<HarnessesResponse | null>(null);
  const [probeError, setProbeError] = useState("");
  const [probing, setProbing] = useState(false);
  const probeId = useRef(0);
  const refreshEngines = useCallback(async () => {
    const id = ++probeId.current;
    setProbing(true);
    setProbeError("");
    try {
      const data = await getHarnesses();
      if (id === probeId.current) setEngines(data);
    } catch (error) {
      if (id === probeId.current) setProbeError(error instanceof Error ? error.message : "检测失败");
    } finally {
      if (id === probeId.current) setProbing(false);
    }
  }, []);
  useEffect(() => {
    setEngines(null);
    if (config?.workspace) void refreshEngines();
    return () => { probeId.current++; };
  }, [config?.workspace, refreshEngines]);

  const [switchOpen, setSwitchOpen] = useState(false);
  const generation = useRef(0);
  const lastSeqRef = useRef(0);
  const refreshTimerRef = useRef<number | null>(null);
  const listVersion = useRef(0);

  const reloadProjects = useCallback(async () => {
    const version = ++listVersion.current;
    const list = await listProjects();
    if (version === listVersion.current) setProjects(list);
    return list;
  }, []);

  const selectProject = useCallback((projectId: string | null) => {
    if (projectId !== selectedProjectId) {
      // Ignore late responses from the previous session, including on return home.
      generation.current++;
      lastSeqRef.current = 0;
      setDetail(null);
      setSelectedProjectId(projectId);
      setStatusFilter("all");
      setErrorMessage("");
    }
    setActiveBotId("pm");
    setActiveView(projectId === null ? "home" : "chat");
    setMobileSidebarOpen(false);
  }, [selectedProjectId]);

  const handleSessionChange: SessionChange = async (project, action, title) => {
    if (!config) return;
    const version = generation.current;
    await changeSession(config.workspace, project, action, title);
    if (version === generation.current && selectedProjectId === project.project_id) {
      if (action === "rename") {
        setDetail(prev => prev && { ...prev, title: title ?? "" });
      } else {
        selectProject(null);
      }
    }
    await reloadProjects();
  };

  useEffect(() => {
    clearSessionUrlParams();
  }, []);

  const loadWorkspaceMeta = useCallback(async () => {
    const version = generation.current;
    const [cfg, roleList, projectList] = await Promise.all([
      getConfig(),
      getRoles(),
      listProjects(),
    ]);
    if (version !== generation.current) return [];
    setConfig(cfg);
    setRoles(roleList);
    setProjects(projectList);
    return projectList;
  }, []);

  const loadProjectDetail = useCallback(async (projectId: string) => {
    const version = generation.current;
    try {
      const res = await getProject(projectId);
      if (version !== generation.current) return;
      setDetail(res);
      lastSeqRef.current = res.events.reduce(
        (acc, item) => (item.seq > acc ? item.seq : acc),
        0
      );
      setErrorMessage("");
    } catch (err) {
      if (version !== generation.current) return;
      setErrorMessage(
        err instanceof Error ? err.message : "加载项目详情失败"
      );
    }
  }, []);

  const refreshAll = useCallback(async () => {
    const version = generation.current;
    try {
      const list = await loadWorkspaceMeta();
      if (version !== generation.current) return;
      setErrorMessage("");
      if (!selectedProjectId) return;
      if (list.some((p) => p.project_id === selectedProjectId && p.session_state === "active")) {
        await loadProjectDetail(selectedProjectId);
      } else {
        selectProject(null);
      }
    } catch (err) {
      if (version !== generation.current) return;
      setErrorMessage(
        err instanceof Error
          ? err.message
          : "无法连接到 PM Orchestrator 后端服务，请确认已启动 pm-orchestrator serve。"
      );
    }
  }, [loadWorkspaceMeta, loadProjectDetail, selectedProjectId, selectProject]);

  useEffect(() => {
    let active = true;
    setBootLoading(true);
    loadWorkspaceMeta()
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
  }, [selectedProjectId, loadProjectDetail, config?.workspace]);

  useEffect(() => {
    if (!selectedProjectId) return;

    const version = generation.current;
    const scheduleSync = () => {
      if (refreshTimerRef.current !== null) return;
      refreshTimerRef.current = window.setTimeout(() => {
        refreshTimerRef.current = null;
        void loadProjectDetail(selectedProjectId);
        void reloadProjects().catch(() => undefined);
      }, 150);
    };

    const unsubscribe = subscribeProjectEvents(
      selectedProjectId,
      lastSeqRef.current,
      {
        onOpen: () => setStreamConnected(true),
        onClosed: () => {
          if (generation.current !== version) return;
          selectProject(null);
          void reloadProjects().catch(() => setErrorMessage("刷新会话列表失败"));
        },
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
  }, [selectedProjectId, loadProjectDetail, config?.workspace, selectProject, reloadProjects]);

  useEffect(() => {
    if (!selectedProjectId || !detail?.running || streamConnected) return;
    const timer = window.setInterval(() => {
      void loadProjectDetail(selectedProjectId);
    }, 1500);
    return () => window.clearInterval(timer);
  }, [selectedProjectId, detail?.running, streamConnected, loadProjectDetail]);

  async function handleCreateProject(payload: CreateProjectPayload) {
    const version = generation.current;
    setActionBusy(true);
    try {
      const created = await createProject(payload);
      if (version === generation.current) {
        selectProject(created.view.project_id);
        setDetail(created);
        lastSeqRef.current = created.events.reduce(
          (acc, item) => (item.seq > acc ? item.seq : acc),
          0
        );
      }
      await reloadProjects();
    } finally {
      setActionBusy(false);
    }
  }

  async function handleAnswer(answer: string) {
    if (!selectedProjectId) return;
    const version = generation.current;
    setActionBusy(true);
    try {
      const next = await submitAnswer(selectedProjectId, answer);
      if (version === generation.current) setDetail(next);
      await reloadProjects();
    } finally {
      setActionBusy(false);
    }
  }

  async function handleIterate(feedback: string) {
    if (!selectedProjectId) return;
    const version = generation.current;
    setActionBusy(true);
    try {
      const next = await submitIterate(selectedProjectId, feedback);
      if (version === generation.current) setDetail(next);
      await reloadProjects();
    } finally {
      setActionBusy(false);
    }
  }

  async function handleDecideApproval(
    approvalId: string,
    payload: { approved: boolean; approver: string; reason: string }
  ) {
    if (!selectedProjectId) return;
    const version = generation.current;
    setActionBusy(true);
    try {
      const next = await decideApproval(selectedProjectId, approvalId, payload);
      if (version === generation.current) setDetail(next);
      await reloadProjects();
    } finally {
      setActionBusy(false);
    }
  }

  const waitingForProject = activeView === "chat" && selectedProjectId !== null && !detail;
  const showList = activeView === "home" || waitingForProject;

  return (
    <div className={showList ? "grok-shell is-home" : "grok-shell"}>
      {mobileSidebarOpen ? (
        <div
          className="drawer-backdrop"
          onClick={() => setMobileSidebarOpen(false)}
        />
      ) : null}

      <Sidebar
        engines={engines}
        onSettings={() => setSettingsOpen(true)}
        onModels={role => setModelTarget({role})}
        key={config?.workspace}
        open={mobileSidebarOpen}
        skin={skin}
        config={config}
        roles={roles}
        projects={projects}
        selectedProjectId={selectedProjectId}
        detail={detail}
        activeView={activeView}
        activeBotId={activeBotId}
        onSelectProject={selectProject}
        onGoHome={() => selectProject(null)}
        onSelectBot={(id) => {
          setActiveBotId(id);
          setActiveView("chat");
        }}
        onSelectView={setActiveView}
        onOpenNewDialog={(path, demo) => setNewSession({ path, demo })}
        onSessionChange={handleSessionChange}
        onToggleSkin={onToggleSkin}
        onLogout={onLogout}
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

        {bootLoading || (waitingForProject && !errorMessage) ? (
          <div className="welcome-stage" aria-label={bootLoading ? "正在加载工作台" : "正在加载会话"}>
            <div className="skeleton-stack">
              <div className="skeleton-bar" style={{ width: "42%" }} />
              <div className="skeleton-bar" style={{ width: "78%" }} />
              <div className="skeleton-bar" style={{ width: "60%" }} />
            </div>
          </div>
        ) : showList ? (
          <div className="welcome-stage">
            {!errorMessage && <span className="welcome-desc">未选择会话</span>}
          </div>
        ) : activeView === "chat" ? (
          <ChatStage
            key={`${selectedProjectId ?? "empty"}:${activeBotId}`}
            config={config}
            engines={engines}
            detail={detail}
            roles={roles}
            activeBotId={activeBotId}
            drawerOpen={drawerOpen}
            streamConnected={streamConnected}
            busy={actionBusy}
            switchDisabled={actionBusy || bootLoading}
            onSwitchWorkspace={() => setSwitchOpen(true)}
            onOpenSettings={role => setModelTarget({role, projectId: detail?.view.project_id})}
            onOpenMobileSidebar={() => setMobileSidebarOpen(true)}
            onToggleDrawer={() => setDrawerOpen((prev) => !prev)}
            onOpenNewDialog={() => setNewSession({})}
            onRefresh={() => void refreshAll()}
            onSelectBot={(id) => setActiveBotId(id)}
            onQuickCreate={handleCreateProject}
            onDialog={async action => {
              if (!selectedProjectId) return;
              const version = generation.current;
              const next = await sendDialog(selectedProjectId, action);
              if (version === generation.current) setDetail(next);
              void reloadProjects();
            }}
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
            onOpenNewDialog={() => setNewSession({})}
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
        ) : (
          <EvidenceView
            detail={detail}
            onOpenMobileSidebar={() => setMobileSidebarOpen(true)}
          />
        )}
      </div>

      {activeView === "chat" && detail ? (
        <RightDrawer
          open={drawerOpen}
          detail={detail}
          activeBotId={activeBotId}
          onClose={() => setDrawerOpen(false)}
          onSelectBot={(id) => setActiveBotId(id)}
        />
      ) : null}

      {switchOpen && config && <WorkspaceDialog
        workspace={config.workspace}
        onClose={() => setSwitchOpen(false)}
        onSwitch={async (path, create) => {
          const cfg = await switchWorkspace(path, create);
          generation.current++;
          listVersion.current++;
          lastSeqRef.current = 0;
          setConfig(cfg);
          setProjects([]);
          setRoles([]);
          selectProject(null);
          await loadWorkspaceMeta();
          setErrorMessage("");
        }}
      />}
      <NewProjectDialog
        engines={engines}
        onSettings={() => setSettingsOpen(true)}
        open={newSession !== null}
        initialPath={newSession?.path}
        initialDemo={newSession?.demo}
        config={config}
        onClose={() => setNewSession(null)}
        onCreate={handleCreateProject}
      />
      {modelTarget && config && (!modelTarget.projectId || detail?.view.project_id === modelTarget.projectId) &&
        <ModelDialog
          engines={engines}
          config={modelTarget.projectId && detail ? detail.harness_config : defaultHarness(engines)}
          roles={roles}
          initialRole={modelTarget.role}
          session={!!modelTarget.projectId}
          running={!!modelTarget.projectId && (!!detail?.running || actionBusy)}
          onClose={() => setModelTarget(null)}
          onSave={async next => {
            if (modelTarget.projectId) {
              const project = projects.find(p => p.project_id === modelTarget.projectId);
              if (!project || !next) throw new Error("请刷新会话后重试");
              await saveModels(config.workspace, next, project);
              setDetail(prev => prev?.view.project_id === project.project_id ? {...prev, harness_config: next} : prev);
              setProjects(prev => prev.map(p => p.project_id === project.project_id ? {...p, harness_config: next} : p));
            } else {
              await saveModels(config.workspace, next);
              setEngines(prev => prev && {...prev, defaults: next});
            }
          }}
        />}
      {settingsOpen && <HarnessSettingsDialog
        engines={engines} probing={probing} probeError={probeError}
        onRefresh={refreshEngines} onClose={() => setSettingsOpen(false)}
        onSave={async payload => {
          const data = await updateCustomAPI(payload);
          setEngines(data);
          setConfig(await getConfig());
          setSettingsOpen(false);
        }}
      />}
    </div>
  );
}

export default App;
