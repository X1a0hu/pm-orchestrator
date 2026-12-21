import { useCallback, useEffect, useMemo, useRef, useState } from "react";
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
  getRoles,
  listProjects,
  submitAnswer,
  sendDialog,
  submitIterate,
} from "./api/client";
import { coalesceReads, projectSync } from "./api/projectSync";
import { WorkspaceDialog } from "./components/WorkspaceDialog";
import { TokenGate } from "./components/TokenGate";
import { ChatStage } from "./components/ChatStage";
import { CollaborationBoard } from "./components/CollaborationBoard";
import { EvidenceView } from "./components/EvidenceView";
import { NewProjectDialog } from "./components/NewProjectDialog";
import { HarnessSettingsDialog } from "./components/HarnessSettingsDialog";
import { ModelDialog } from "./components/ModelPicker";
import { defaultHarness } from "./utils/format";
import { readPreference, savePreference } from "./utils/preferences";
import { primarySession } from "./utils/primarySession";
import { currentOrders } from "./utils/progress";
import { RightDrawer } from "./components/RightDrawer";
import { Sidebar, type ActiveView } from "./components/Sidebar";
import { SpecView } from "./components/SpecView";
import { WorkOrdersView } from "./components/WorkOrdersView";
import type {
  ConfigResponse,
  HarnessesResponse,
  AuthStatusResponse,
  CreateProjectPayload,
  ExtraRework,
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
    const saved = readPreference("pm-orch-skin");
    return saved === "daylight" ? "daylight" : "midnight";
  });
  const [auth, setAuth] = useState<AuthStatusResponse | null>(null);
  const [error, setError] = useState("");
  const startup = useRef<ReturnType<typeof initializeAuth> | null>(null);
  const toggleSkin = () => setSkin(prev => prev === "midnight" ? "daylight" : "midnight");

  useEffect(() => {
    document.documentElement.setAttribute("data-skin", skin);
    savePreference("pm-orch-skin", skin);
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
  const primary = primarySession(projects);
  // Keep the first reply in intelligent mode while the sidebar catches up with creation.
  const [createdPrimaryId, setCreatedPrimaryId] = useState<string | null>(null);
  const [selectedProjectId, setSelectedProjectId] = useState<string | null>(null);
  const [activeView, setActiveView] = useState<ActiveView>("home");
  const [activeBotId, setActiveBotId] = useState<string>("pm");
  const [statusFilter, setStatusFilter] = useState<string>("all");
  const [detail, setDetail] = useState<ProjectDetailResponse | null>(null);
  const selectedCreatedAt = detail?.created_at || projects.find(p => p.project_id === selectedProjectId)?.created_at;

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
  const [listError, setListError] = useState("");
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
  const sync = useRef<ReturnType<typeof projectSync> | null>(null);
  const listVersion = useRef(0);
  const reloadProjects = useMemo(() => coalesceReads(async () => {
    const version = listVersion.current;
    const list = await listProjects();
    if (version === listVersion.current) {
      setProjects(list);
      setCreatedPrimaryId(null);
      setListError("");
    }
    return list;
  }), []);
  const refreshList = useCallback(() => {
    void reloadProjects().catch(() => setListError("会话列表同步失败，请刷新列表"));
  }, [reloadProjects]);

  const selectProject = useCallback((projectId: string | null, view: "chat" | "board" = "chat") => {
    if (projectId !== selectedProjectId) {
      // Ignore late responses from the previous session, including on return home.
      generation.current++;
      sync.current?.close();
      sync.current = null;
      setStreamConnected(false);
      setActionBusy(false);
      setDetail(null);
      setSelectedProjectId(projectId);
      setStatusFilter("all");
      setErrorMessage("");
    }
    setActiveBotId("pm");
    setActiveView(projectId === null ? "home" : view);
    setMobileSidebarOpen(false);
  }, [selectedProjectId]);

  const handleSessionChange: SessionChange = async (project, action, title) => {
    if (!config) return;
    const version = generation.current;
    await changeSession(config.workspace, project, action, title);
    if (action === "primary" || action === "unprimary") {
      refreshList();
      return;
    }
    if (version === generation.current && selectedProjectId === project.project_id) {
      if (action === "rename") {
        void sync.current?.refresh();
      } else {
        selectProject(null);
      }
    }
    refreshList();
  };

  useEffect(() => {
    clearSessionUrlParams();
  }, []);

  const loadWorkspaceMeta = useCallback(async (openAssistant = false) => {
    const version = generation.current;
    const [cfg, roleList, projectList] = await Promise.all([
      getConfig(),
      getRoles(),
      reloadProjects(),
    ]);
    if (version !== generation.current) return [];
    setConfig(cfg);
    setRoles(roleList);
    if (openAssistant) {
      setSelectedProjectId(primarySession(projectList, cfg)?.project_id ?? null);
      setActiveView("chat");
      setActiveBotId("pm");
    }
    return projectList;
  }, [reloadProjects]);

  const refreshAll = useCallback(async () => {
    const version = generation.current;
    try {
      const list = await loadWorkspaceMeta();
      if (version !== generation.current) return;
      setErrorMessage("");
      if (!selectedProjectId) return;
      if (list.some((p) => p.project_id === selectedProjectId && p.session_state === "active" &&
        (!selectedCreatedAt || p.created_at === selectedCreatedAt))) {
        await sync.current?.refresh();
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
  }, [loadWorkspaceMeta, selectedProjectId, selectedCreatedAt, selectProject]);

  useEffect(() => {
    let active = true;
    setBootLoading(true);
    loadWorkspaceMeta(true)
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
    if (!selectedProjectId) return;
    const session = projectSync(selectedProjectId, {
      onDetail: setDetail,
      onConnected: setStreamConnected,
      onError: setErrorMessage,
      onListChange: refreshList,
      onClosed: () => {
        selectProject(null);
        refreshList();
      },
    }, selectedCreatedAt);
    sync.current = session;
    void session.refresh();
    return () => {
      sync.current = null;
      session.close();
    };
  }, [selectedProjectId, selectedCreatedAt, config?.workspace, selectProject, refreshList]);

  async function handleCreateProject(payload: CreateProjectPayload) {
    const version = generation.current;
    setActionBusy(true);
    try {
      const created = await createProject(payload);
      if (version === generation.current) {
        if (payload.primary_workspace) {
          listVersion.current++;
          setCreatedPrimaryId(created.view.project_id);
        }
        selectProject(created.view.project_id);
        setDetail(created);
      }
    } finally {
      // The server may have accepted the request even when the reply was lost.
      // A failed list refresh must never turn a successful creation into a retry.
      refreshList();
      if (version === generation.current) setActionBusy(false);
    }
  }

  async function updateProject(action: (id: string) => Promise<ProjectDetailResponse>, busy = true) {
    const session = sync.current;
    if (!session) return;
    if (busy) setActionBusy(true);
    try {
      await session.update(action);
    } finally {
      if (busy && session === sync.current) setActionBusy(false);
    }
  }

  function grantRework(extra_rework: ExtraRework) {
    return updateProject(id => sendDialog(id, {resume: true, extra_rework}, selectedCreatedAt));
  }

  const workOrdersEnabled = config?.features?.work_orders_enabled ?? true;
  const resolvedView: ActiveView =
    !workOrdersEnabled && activeView === "tasks" ? (selectedProjectId ? "chat" : "home") : activeView;

  function openView(view: ActiveView) {
    if (!workOrdersEnabled && view === "tasks") {
      setActiveView(selectedProjectId ? "chat" : "home");
      return;
    }
    if (view === "board" && !selectedProjectId) {
      const first = projects.find(p => p.session_state === "active");
      if (first) return selectProject(first.project_id, "board");
    }
    setActiveView(view);
  }

  const waitingForProject = selectedProjectId !== null && !detail;
  const showList = resolvedView === "home" || (resolvedView === "chat" && waitingForProject);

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
        activeView={resolvedView}
        activeBotId={activeBotId}
        onSelectProject={(id, view) => selectProject(id, view ?? (resolvedView === "board" ? "board" : "chat"))}
        onGoHome={() => selectProject(null)}
        onSelectBot={(id) => {
          setActiveBotId(id);
          setActiveView("chat");
        }}
        onSelectView={openView}
        onOpenNewDialog={(path, demo) => setNewSession({ path, demo })}
        onSessionChange={handleSessionChange}
        onToggleSkin={onToggleSkin}
        onLogout={onLogout}
        onCloseMobile={() => setMobileSidebarOpen(false)}
      />

      <div className="main-stage">
        {errorMessage || listError ? (
          <div className="error-strip" role="alert">
            <span>{errorMessage || listError}</span>
            <button
              type="button"
              className="btn"
              onClick={() => errorMessage ? void refreshAll() : refreshList()}
            >
              {errorMessage ? "重连" : "刷新列表"}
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
            {!errorMessage && <>
              <span className="welcome-desc">{primary ? primary.title || primary.user_request : "选择已有会话，或向 PM 描述新需求"}</span>
              <button type="button" className="btn btn--primary" onClick={() => primary ? selectProject(primary.project_id) : openView("chat")}>
                {primary ? "继续主会话" : "打开 PM 主控室"}
              </button>
            </>}
          </div>
        ) : resolvedView === "chat" || resolvedView === "board" ? (
          <>
            {(detail || resolvedView === "chat") && <ChatStage
              hidden={resolvedView === "board"}
              primaryId={createdPrimaryId ?? primary?.project_id}
              onOpenPrimary={() => selectProject(createdPrimaryId ?? primary?.project_id ?? null)}
              onOpenBoard={() => openView("board")}
              key={JSON.stringify([config?.workspace, detail?.workspace_path, detail?.created_at, selectedProjectId, activeBotId])}
              config={config}
              engines={engines}
              detail={detail}
              activeBotId={activeBotId}
              drawerOpen={drawerOpen}
              streamConnected={streamConnected}
              busy={actionBusy}
              switchDisabled={actionBusy || bootLoading}
              onSwitchWorkspace={() => setSwitchOpen(true)}
              onOpenSettings={role => setModelTarget({role, projectId: detail?.view.project_id})}
              onConfigureEngines={() => setSettingsOpen(true)}
              onOpenMobileSidebar={() => setMobileSidebarOpen(true)}
              onToggleDrawer={() => setDrawerOpen((prev) => !prev)}
              onOpenNewDialog={() => setNewSession({})}
              onRefresh={() => void refreshAll()}
              onEarlier={async () => { await sync.current?.loadEarlier("messages"); }}
              onSelectBot={(id) => setActiveBotId(id)}
              onQuickCreate={handleCreateProject}
              onDialog={action => updateProject(id => sendDialog(id, action, selectedCreatedAt), false)}
              onAnswer={answer => updateProject(id => submitAnswer(id, answer, "user", selectedCreatedAt))}
              onIterate={feedback => updateProject(id => submitIterate(id, feedback, selectedCreatedAt))}
              onDecideApproval={(approvalId, payload) => updateProject(id => decideApproval(id, approvalId, payload, selectedCreatedAt))}
            />}
            {resolvedView === "board" && <CollaborationBoard
              onGrant={grantRework}
              features={config?.features}
              key={selectedProjectId ?? "empty"}
              detail={detail}
              projects={projects}
              connected={streamConnected}
              onSelect={id => selectProject(id, "board")}
              onMenu={() => setMobileSidebarOpen(true)}
              onNew={() => setNewSession({})}
              onChat={() => setActiveView("chat")}
              onOrders={() => { setStatusFilter("all"); openView("tasks"); }}
              onApproval={() => { setActiveBotId("pm"); setActiveView("chat"); }}
            />}
          </>
        ) : resolvedView === "tasks" ? (
          <WorkOrdersView
            onGrant={grantRework}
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
        ) : resolvedView === "spec" ? (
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

      {resolvedView === "chat" && detail ? (
        <RightDrawer
          key={JSON.stringify([config?.workspace, detail.created_at, selectedProjectId])}
          workspace={config?.workspace}
          createdAt={detail.created_at}
          onMemoryChange={() => { void sync.current?.refresh(); refreshList(); }}
          onEarlier={async () => { await sync.current?.loadEarlier("events"); }}
          open={drawerOpen}
          detail={detail}
          features={config?.features}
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
          setConfig(cfg);
          setProjects([]);
          setCreatedPrimaryId(null);
          setRoles([]);
          selectProject(null);
          await loadWorkspaceMeta(true);
          setErrorMessage("");
        }}
      />}
      <NewProjectDialog
        roles={roles}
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
          members={modelTarget.projectId && detail ? [
            ...(detail.brief?.selected_members ?? []), ...currentOrders(detail),
            ...(detail.workflow.mode === "plan" ? detail.workflow.plan?.dispatch_preview?.proposal.selected_members ?? [] : []),
          ] : []}
          workspace={modelTarget.projectId && detail?.workspace_path !== config.workspace ? detail?.workspace_path : undefined}
          initialRole={modelTarget.role}
          session={!!modelTarget.projectId}
          running={!!modelTarget.projectId && (!!detail?.running || actionBusy)}
          onClose={() => setModelTarget(null)}
          onSave={async next => {
            if (modelTarget.projectId) {
              const project = projects.find(p => p.project_id === modelTarget.projectId);
              if (!project || project.created_at !== selectedCreatedAt || !next) throw new Error("请刷新会话后重试");
              const session = sync.current;
              await saveModels(config.workspace, next, project);
              void session?.refresh();
              refreshList();
            } else {
              await saveModels(config.workspace, next);
              setEngines(prev => prev && {...prev, defaults: next});
            }
          }}
        />}
      {settingsOpen && <HarnessSettingsDialog
        engines={engines} probing={probing} probeError={probeError}
        onRefresh={refreshEngines} onClose={() => setSettingsOpen(false)}
        onFeaturesChange={features => {
          setConfig(previous => previous && {...previous, features});
          void refreshAll();
        }}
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
