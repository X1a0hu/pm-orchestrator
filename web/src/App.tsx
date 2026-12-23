import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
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
  type MessageHit,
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
import { applySkin, readSkin, type Skin } from "./utils/skin";
import { primarySession } from "./utils/primarySession";
import { previewedSession } from "./utils/workspaces";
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
  WorkspaceSession,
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
  const [skin, setSkin] = useState(readSkin);
  const [auth, setAuth] = useState<AuthStatusResponse | null>(null);
  const [error, setError] = useState("");
  const startup = useRef<ReturnType<typeof initializeAuth> | null>(null);
  useLayoutEffect(() => applySkin(skin), [skin]);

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
  if (!auth.authenticated) return <TokenGate initialError={error} onLogin={setAuth} onSkinChange={setSkin} skin={skin} />;
  return <Dashboard skin={skin} onSkinChange={setSkin} onLogout={auth.auth_required ? logout : undefined} />;
}

function Dashboard({ skin, onSkinChange, onLogout }: {
  skin: Skin;
  onSkinChange: (skin: Skin) => void;
  onLogout?: () => void;
}) {
  const [config, setConfig] = useState<ConfigResponse | null>(null);
  const [roles, setRoles] = useState<RoleManifest[]>([]);
  const [projects, setProjects] = useState<ProjectSummary[]>([]);
  const primary = primarySession(projects);
  // Keep the first reply in intelligent mode while the sidebar catches up with creation.
  const [createdPrimaryId, setCreatedPrimaryId] = useState<string | null>(null);
  const [selectedProjectId, setSelectedProjectId] = useState<string | null>(null);
  const [searchHit, setSearchHit] = useState<MessageHit | null>(null);
  const [activeView, setActiveView] = useState<ActiveView>("chat");
  const [pmActionRequest, setPmActionRequest] = useState(0);
  const [evidenceTarget, setEvidenceTarget] = useState<{scope: string; id: string} | null>(null);
  const [activeBotId, setActiveBotId] = useState<string>("pm");
  const [detail, setDetail] = useState<ProjectDetailResponse | null>(null);
  const selectedCreatedAt = detail?.created_at || projects.find(p => p.project_id === selectedProjectId)?.created_at;

  const [drawerOpen, setDrawerOpen] = useState(false);
  const [inspectedMember, setInspectedMember] = useState("");
  const [mobileSidebarOpen, setMobileSidebarOpen] = useState(false);
  const [compact, setCompact] = useState(() => window.matchMedia("(max-width: 820px)").matches);
  const [overlay, setOverlay] = useState(() => window.matchMedia("(max-width: 1219px)").matches);
  useEffect(() => {
    const narrow = window.matchMedia("(max-width: 820px)");
    const floating = window.matchMedia("(max-width: 1219px)");
    const resize = () => {
      setCompact(narrow.matches);
      setOverlay(floating.matches);
      if (!narrow.matches) setMobileSidebarOpen(false);
      if (floating.matches) setDrawerOpen(false);
    };
    narrow.addEventListener("change", resize);
    floating.addEventListener("change", resize);
    return () => {
      narrow.removeEventListener("change", resize);
      floating.removeEventListener("change", resize);
    };
  }, []);
  const openSidebar = useCallback(() => {
    setDrawerOpen(false);
    setMobileSidebarOpen(window.matchMedia("(max-width: 820px)").matches);
  }, []);
  const [bootLoading, setBootLoading] = useState(true);
  const [errorMessage, setErrorMessage] = useState("");
  const [listError, setListError] = useState("");
  const [actionBusy, setActionBusy] = useState(false);
  const [streamConnected, setStreamConnected] = useState(false);
  const [newSession, setNewSession] = useState<{ path?: string; demo?: boolean } | null>(null);
  const [settingsOpen, setSettingsOpen] = useState<"engines" | "features" | null>(null);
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
  const [switching, setSwitching] = useState<string | null>(null);
  const [hasDraft, setHasDraft] = useState(false);
  const switchDisabled = actionBusy || bootLoading || switching !== null;
  const generation = useRef(0);
  const sync = useRef<ReturnType<typeof projectSync> | null>(null);
  const listVersion = useRef(0);
  const listWorkspace = useRef<string | undefined>(undefined);
  const reloadProjects = useMemo(() => coalesceReads(async () => {
    const version = listVersion.current;
    const list = await listProjects(listWorkspace.current);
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

  const backgroundWork = projects.some(p => p.running && p.project_id !== selectedProjectId);
  useEffect(() => {
    if (!config?.workspace || switchDisabled) return;
    // The selected conversation already has SSE. Reconcile other jobs only
    // while they are active, and catch up on work started in another tab.
    const refreshVisible = () => { if (!document.hidden) refreshList(); };
    const timer = backgroundWork ? window.setInterval(refreshVisible, 6000) : undefined;
    document.addEventListener("visibilitychange", refreshVisible);
    return () => {
      document.removeEventListener("visibilitychange", refreshVisible);
      window.clearInterval(timer);
    };
  }, [backgroundWork, config?.workspace, switchDisabled, refreshList]);

  const selectProject = useCallback((projectId: string | null, view: "chat" | "board" = "chat", hit?: MessageHit) => {
    setSearchHit(hit ?? null);
    if (projectId !== selectedProjectId) {
      // Ignore late responses from the previous session, including on return home.
      generation.current++;
      sync.current?.close();
      sync.current = null;
      setStreamConnected(false);
      setActionBusy(false);
      setDetail(null);
      setInspectedMember("");
      setSelectedProjectId(projectId);
      setErrorMessage("");
    }
    setActiveBotId("pm");
    setActiveView(view);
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

  const loadWorkspaceMeta = useCallback(async (openAssistant = false, expected?: string, requested?: WorkspaceSession) => {
    const version = generation.current;
    const [cfg, roleList, projectList] = await Promise.all([
      getConfig(),
      getRoles(),
      reloadProjects(),
    ]);
    if (version !== generation.current) return [];
    listWorkspace.current = cfg.workspace;
    setConfig(cfg);
    setRoles(roleList);
    if (expected && expected !== cfg.workspace) throw new Error("工作区已在别处切换，请刷新后重试。");
    if (requested) {
      // IDs are only unique inside one database. Never open a replacement
      // session, or silently substitute the primary, after a stale preview.
      const match = previewedSession(projectList, requested);
      if (!match) throw new Error("这段会话已变更，请从当前工作区重新选择。");
      setSelectedProjectId(match.project_id);
    } else if (openAssistant) {
      setSelectedProjectId(primarySession(projectList, cfg)?.project_id ?? null);
      setActiveView("chat");
      setActiveBotId("pm");
    }
    return projectList;
  }, [reloadProjects]);

  async function changeWorkspace(path: string, create: boolean, existing: boolean, session?: WorkspaceSession) {
    if (switchDisabled) return;
    if (hasDraft && !window.confirm("切换工作区会清空未发送的草稿和附件。继续切换吗？")) return;
    setSwitching(path);
    try {
      const cfg = await switchWorkspace(path, create, existing);
      setSwitchOpen(false);
      generation.current++;
      listVersion.current++;
      listWorkspace.current = cfg.workspace;
      selectProject(null);
      setConfig(cfg);
      setProjects([]);
      setCreatedPrimaryId(null);
      setRoles([]);
      setDrawerOpen(false);
      setBootLoading(true);
      setErrorMessage("");
      try {
        await loadWorkspaceMeta(true, cfg.workspace, session);
      } catch (err) {
        // The switch has already committed. Show reload errors in the new
        // workspace instead of suggesting that the user retry the switch.
        setErrorMessage(err instanceof Error ? err.message : "工作区已切换，会话列表加载失败。");
      } finally {
        setBootLoading(false);
      }
    } finally {
      setSwitching(null);
    }
  }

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
    !workOrdersEnabled && activeView === "tasks" ? "chat" : activeView;

  function openView(view: ActiveView, criterion?: string) {
    setEvidenceTarget(view === "evidence" && criterion ? {scope: evidenceScope, id: criterion} : null);
    if (!workOrdersEnabled && view === "tasks") {
      setActiveView("chat");
      return;
    }
    setActiveView(view);
  }

  function openPm() {
    setSearchHit(null);
    if (overlay) setDrawerOpen(false);
    setPmActionRequest(value => value + 1);
    setActiveBotId("pm");
    setActiveView("chat");
  }

  const sessionKey = JSON.stringify([config?.workspace, detail?.workspace_path, detail?.created_at, selectedProjectId]);
  const evidenceScope = JSON.stringify([sessionKey, detail?.view.current_spec_version]);
  const criterion = evidenceTarget?.scope === evidenceScope ? evidenceTarget.id : undefined;
  const waitingForProject = selectedProjectId !== null && !detail;
  const drawerFloating = overlay && drawerOpen && !!detail && resolvedView === "chat";
  const sidebarFloating = compact && mobileSidebarOpen;
  useEffect(() => {
    if (!sidebarFloating && !drawerFloating) return;
    const previous = document.activeElement;
    const panel = document.querySelector(sidebarFloating ? ".sidebar" : ".right-drawer");
    if (!panel?.contains(previous)) panel?.querySelector<HTMLElement>(sidebarFloating ? ".sidebar-dismiss" : ".icon-btn")?.focus();
    function dismiss(event: KeyboardEvent) {
      if (event.key !== "Escape" || event.defaultPrevented || document.querySelector("dialog[open]")) return;
      if (window.CSS?.supports("selector(:popover-open)") && document.querySelector(":popover-open")) return;
      if (event.target instanceof HTMLInputElement && event.target.type === "search" && event.target.value) return;
      if (sidebarFloating) setMobileSidebarOpen(false);
      else setDrawerOpen(false);
    }
    window.addEventListener("keydown", dismiss);
    return () => {
      window.removeEventListener("keydown", dismiss);
      if (document.querySelector("dialog[open]")) return;
      const opener = previous instanceof HTMLElement && previous !== document.body && previous.getClientRects().length ? previous
        : Array.from(document.querySelectorAll<HTMLElement>(sidebarFloating ? "main .mobile-menu-btn" : ".inspector-toggle"))
          .find(button => button.getClientRects().length);
      opener?.focus({preventScroll: true});
    };
  }, [sidebarFloating, drawerFloating]);

  return (
    <div className="workbench">
      {(sidebarFloating || drawerFloating) && <div aria-hidden="true" className="drawer-backdrop"
        onClick={() => sidebarFloating ? setMobileSidebarOpen(false) : setDrawerOpen(false)}/>}

      <Sidebar
        engines={engines}
        onSettings={() => setSettingsOpen("engines")}
        onModels={(role, session) => setModelTarget({role, projectId: session ? detail?.view.project_id : undefined})}
        key={config?.workspace}
        open={mobileSidebarOpen}
        inactive={drawerFloating || (compact && !mobileSidebarOpen)}
        onOpenMobile={openSidebar}
        skin={skin}
        config={config}
        workspaceNavigation={{disabled: switchDisabled, switching,
          open: (path, session) => changeWorkspace(path, false, true, session),
          browse: () => { setMobileSidebarOpen(false); setSwitchOpen(true); }}}
        roles={roles}
        projects={projects}
        selectedProjectId={selectedProjectId}
        detail={detail}
        activeView={resolvedView}
        activeBotId={activeBotId}
        onSelectProject={(id, view, hit) => selectProject(id, view ?? (resolvedView === "board" ? "board" : "chat"), hit)}
        onGoHome={() => selectProject(null)}
        onSelectBot={(id) => {
          setActiveBotId(id);
          setActiveView("chat");
        }}
        onSelectView={openView}
        onOpenNewDialog={(path, demo) => setNewSession({ path, demo })}
        onSessionChange={handleSessionChange}
        onSkinChange={onSkinChange}
        onLogout={onLogout}
        onCloseMobile={() => setMobileSidebarOpen(false)}
      />

      <main className="main-stage" inert={sidebarFloating || drawerFloating}>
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
        ) : config?.workspace_restore_failed ? (
          <div className="error-strip workspace-notice" role="status">
            <span>未能恢复上次的工作区，已打开启动目录。切回原工作区可查看历史会话。</span>
            <button type="button" className="btn" disabled={switchDisabled}
              onClick={() => setSwitchOpen(true)}>选择工作区</button>
          </div>
        ) : null}

        {bootLoading || waitingForProject ? (
          <div className="welcome-stage" role="status">
            {waitingForProject && <button type="button" className="btn mobile-menu-btn" onClick={openSidebar}>打开侧栏</button>}
            {!errorMessage && <div className="skeleton-stack">
              <span className="visually-hidden">{bootLoading ? "正在加载工作台" : "正在加载会话"}</span>
              <div className="skeleton-bar" style={{ width: "42%" }} />
              <div className="skeleton-bar" style={{ width: "78%" }} />
              <div className="skeleton-bar" style={{ width: "60%" }} />
            </div>}
          </div>
        ) : (
          <>
            {/* Keep the PM draft and attachments only for the lifetime of this session. */}
            <ChatStage
              roles={roles}
              pmActionRequest={pmActionRequest}
              searchHit={searchHit}
              onClearSearch={() => setSearchHit(null)}
              hidden={resolvedView !== "chat"}
              backgroundQueue={resolvedView === "board"}
              primaryId={createdPrimaryId ?? primary?.project_id}
              onOpenPrimary={() => selectProject(createdPrimaryId ?? primary?.project_id ?? null)}
              onOpenBoard={() => openView("board")}
              key={sessionKey}
              config={config}
              engines={engines}
              checkingEngines={!!config?.workspace && !engines && !probeError}
              detail={detail}
              activeBotId={activeBotId}
              drawerOpen={drawerOpen}
              streamConnected={streamConnected}
              busy={actionBusy || switching !== null}
              switchDisabled={switchDisabled}
              onSwitchWorkspace={() => setSwitchOpen(true)}
              onDraftChange={setHasDraft}
              onOpenSettings={role => setModelTarget({role, projectId: detail?.view.project_id})}
              onConfigureEngines={(page = "engines") => setSettingsOpen(page)}
              onOpenMobileSidebar={openSidebar}
              onToggleDrawer={() => setDrawerOpen((prev) => !prev)}
              onInspectMember={id => { setInspectedMember(id); setDrawerOpen(true); }}
              onOpenNewDialog={() => setNewSession({})}
              onRefresh={() => void refreshAll()}
              onEarlier={async () => { await sync.current?.loadEarlier("messages"); }}
              onSelectBot={(id) => setActiveBotId(id)}
              onQuickCreate={handleCreateProject}
              onDialog={action => updateProject(id => sendDialog(id, action, selectedCreatedAt), false)}
              onAnswer={answer => updateProject(id => submitAnswer(id, answer, "user", selectedCreatedAt))}
              onIterate={feedback => updateProject(id => submitIterate(id, feedback, selectedCreatedAt))}
              onDecideApproval={(approvalId, payload) => updateProject(id => decideApproval(id, approvalId, payload, selectedCreatedAt))}
            />
            {resolvedView === "board" && <CollaborationBoard
              onGrant={grantRework}
              features={config?.features}
              key={selectedProjectId ?? "empty"}
              detail={detail}
              projects={projects}
              connected={streamConnected}
              onSelect={id => selectProject(id, "board")}
              onMenu={openSidebar}
              onNew={() => setNewSession({})}
              onChat={() => setActiveView("chat")}
              onOrders={() => openView("tasks")}
              onApproval={openPm}
            />}
            {resolvedView === "tasks" && <WorkOrdersView
              onGrant={grantRework}
              onOpenPm={openPm}
              key={sessionKey}
              detail={detail}
              features={config?.features}
              onOpenMobileSidebar={openSidebar}
              onOpenNewDialog={() => setNewSession({})}
              onInspectBot={(id) => {
                setActiveBotId(id);
                setActiveView("chat");
                setDrawerOpen(!overlay);
              }}
            />}
            {resolvedView === "spec" && <SpecView
              key={sessionKey}
              detail={detail}
              features={config?.features}
              onOpenPm={openPm}
              onEvidence={id => openView("evidence", id)}
              onOpenMobileSidebar={openSidebar}
            />}
            {resolvedView === "evidence" && <EvidenceView
              key={JSON.stringify([evidenceScope, criterion])}
              initialCriterion={criterion}
              detail={detail}
              features={config?.features}
              onOpenPm={openPm}
              onOrders={workOrdersEnabled ? () => openView("tasks") : undefined}
              onOpenMobileSidebar={openSidebar}
            />}
          </>
        )}
      </main>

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
          inspectedMember={inspectedMember}
          onInspectMember={setInspectedMember}
          connected={streamConnected}
          onClose={() => setDrawerOpen(false)}
          onSelectBot={(id) => { setActiveBotId(id); if (overlay) setDrawerOpen(false); }}
        />
      ) : null}

      {switchOpen && config && <WorkspaceDialog
        workspace={config.workspace}
        allowReselect={config.workspace_restore_failed}
        onClose={() => setSwitchOpen(false)}
        onConfirm={changeWorkspace}
      />}
      <NewProjectDialog
        key={"new-project:" + config?.workspace}
        roles={roles}
        engines={engines}
        onSettings={() => setSettingsOpen("engines")}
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
        engines={engines} probing={probing} probeError={probeError} initialPage={settingsOpen}
        onRefresh={refreshEngines} onClose={() => setSettingsOpen(null)}
        onFeaturesChange={features => {
          setConfig(previous => previous && {...previous, features});
          void refreshAll();
        }}
        onSave={async payload => {
          const data = await updateCustomAPI(payload);
          setEngines(data);
          setConfig(await getConfig());
          setSettingsOpen(null);
        }}
      />}
    </div>
  );
}

export default App;
