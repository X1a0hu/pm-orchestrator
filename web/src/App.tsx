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
import { ChatPanel } from "./components/ChatPanel";
import { EvidenceView } from "./components/EvidenceView";
import { NewProjectDialog } from "./components/NewProjectDialog";
import { PipelineBar } from "./components/PipelineBar";
import { RolesView } from "./components/RolesView";
import { SpecView } from "./components/SpecView";
import { TimelineView } from "./components/TimelineView";
import { TopBar } from "./components/TopBar";
import { WorkOrdersView } from "./components/WorkOrdersView";
import type {
  ConfigResponse,
  CreateProjectPayload,
  ProjectDetailResponse,
  ProjectSummary,
  RoleManifest,
} from "./types/api";

type TabId = "board" | "spec" | "evidence" | "timeline" | "roles";

const VALID_TABS: readonly TabId[] = [
  "board",
  "spec",
  "evidence",
  "timeline",
  "roles",
];

function readUrlState(): {
  projectId: string | null;
  tab: TabId;
  statusFilter: string;
} {
  const params = new URLSearchParams(window.location.search);
  const rawTab = params.get("tab") as TabId | null;
  return {
    projectId: params.get("project"),
    tab: rawTab && VALID_TABS.includes(rawTab) ? rawTab : "board",
    statusFilter: params.get("status") || "all",
  };
}

function writeUrlState(state: {
  projectId: string | null;
  tab: TabId;
  statusFilter: string;
}) {
  const params = new URLSearchParams();
  if (state.projectId) params.set("project", state.projectId);
  if (state.tab !== "board") params.set("tab", state.tab);
  if (state.statusFilter !== "all") params.set("status", state.statusFilter);
  const query = params.toString();
  const nextUrl = query ? `${window.location.pathname}?${query}` : window.location.pathname;
  window.history.replaceState(null, "", nextUrl);
}

export function App() {
  const initial = readUrlState();
  const [config, setConfig] = useState<ConfigResponse | null>(null);
  const [roles, setRoles] = useState<RoleManifest[]>([]);
  const [projects, setProjects] = useState<ProjectSummary[]>([]);
  const [selectedProjectId, setSelectedProjectId] = useState<string | null>(
    initial.projectId
  );
  const [tab, setTab] = useState<TabId>(initial.tab);
  const [statusFilter, setStatusFilter] = useState<string>(initial.statusFilter);
  const [detail, setDetail] = useState<ProjectDetailResponse | null>(null);

  const [bootLoading, setBootLoading] = useState(true);
  const [detailLoading, setDetailLoading] = useState(false);
  const [errorMessage, setErrorMessage] = useState("");
  const [actionBusy, setActionBusy] = useState(false);
  const [streamConnected, setStreamConnected] = useState(false);
  const [newDialogOpen, setNewDialogOpen] = useState(false);

  const lastSeqRef = useRef(0);
  const refreshTimerRef = useRef<number | null>(null);

  useEffect(() => {
    writeUrlState({ projectId: selectedProjectId, tab, statusFilter });
  }, [selectedProjectId, tab, statusFilter]);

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

  const loadProjectDetail = useCallback(
    async (projectId: string, silent = false) => {
      if (!silent) setDetailLoading(true);
      try {
        const res = await getProject(projectId);
        setDetail(res);
        const maxSeq = res.events.reduce(
          (acc, item) => (item.seq > acc ? item.seq : acc),
          0
        );
        lastSeqRef.current = maxSeq;
        setErrorMessage("");
      } catch (err) {
        setErrorMessage(
          err instanceof Error ? err.message : "加载项目详情失败"
        );
      } finally {
        if (!silent) setDetailLoading(false);
      }
    },
    []
  );

  const refreshAll = useCallback(async () => {
    try {
      const list = await loadWorkspaceMeta();
      setErrorMessage("");
      if (selectedProjectId && list.some((p) => p.project_id === selectedProjectId)) {
        await loadProjectDetail(selectedProjectId, true);
      } else if (list[0]) {
        setSelectedProjectId(list[0].project_id);
      } else {
        setDetail(null);
      }
    } catch (err) {
      setErrorMessage(
        err instanceof Error
          ? err.message
          : "无法连接到 PM Orchestrator 后端服务，请确认服务已启动。"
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
    loadProjectDetail(selectedProjectId, false);
  }, [selectedProjectId, loadProjectDetail]);

  useEffect(() => {
    if (!selectedProjectId) return;

    const scheduleSync = () => {
      if (refreshTimerRef.current !== null) return;
      refreshTimerRef.current = window.setTimeout(() => {
        refreshTimerRef.current = null;
        void loadProjectDetail(selectedProjectId, true);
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
        onState: () => {
          scheduleSync();
        },
        onError: () => {
          setStreamConnected(false);
        },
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
      void loadProjectDetail(selectedProjectId, true);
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
      setTab("board");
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

  const demoScenarios = config?.demo_scenarios ?? [];

  return (
    <div className="app-shell">
      <TopBar
        config={config}
        projects={projects}
        selectedProjectId={selectedProjectId}
        streamConnected={streamConnected}
        onSelectProject={(pid) => {
          setSelectedProjectId(pid);
          if (tab === "roles") setTab("board");
        }}
        onOpenNewDialog={() => setNewDialogOpen(true)}
        onRefresh={() => void refreshAll()}
        onOpenRoles={() => setTab("roles")}
      />

      <main className="workbench-main">
        {errorMessage ? (
          <div className="status-banner status-banner--error" role="alert">
            <span>{errorMessage}</span>
            <button
              type="button"
              className="btn"
              onClick={() => void refreshAll()}
            >
              重新连接
            </button>
          </div>
        ) : null}

        {bootLoading ? (
          <section className="surface skeleton-stack" aria-label="正在加载工作台">
            <div className="skeleton-line skeleton-line--short" />
            <div className="skeleton-line skeleton-line--med" />
            <div className="skeleton-line" />
            <div className="skeleton-line skeleton-line--med" />
          </section>
        ) : !detail && tab === "roles" ? (
          <section className="surface">
            <RolesView roles={roles} />
          </section>
        ) : !detail && !detailLoading ? (
          <section className="surface empty-state" aria-label="暂无协作项目">
            <h1 className="empty-title">多角色 AI 研发团队进度与交互工作台</h1>
            <p className="empty-desc">
              当前工作区还没有运行记录。你可以立即启动一条离线演示场景（无需 API Key）体验澄清问答、契约签核、多角色协同与高危审批门控，或直接对接 OpenAI 官方与第三方兼容接口发起真实需求。
            </p>
            <div className="approval-actions">
              <button
                type="button"
                className="btn btn--primary"
                onClick={() => setNewDialogOpen(true)}
              >
                新建项目
              </button>
              <button
                type="button"
                className="btn"
                onClick={() => setTab("roles")}
              >
                查看 {roles.length || 8} 个内置角色插件
              </button>
            </div>

            {demoScenarios.length > 0 ? (
              <div className="scenario-grid" aria-label="离线体验场景">
                {demoScenarios.map((item) => (
                  <article key={item.id} className="scenario-cell">
                    <div>
                      <h2 className="section-title">{item.title}</h2>
                      <p className="section-subtitle">{item.description}</p>
                    </div>
                    <button
                      type="button"
                      className="btn"
                      disabled={actionBusy}
                      onClick={() =>
                        void handleCreateProject({
                          mode: "demo",
                          demo_scenario: item.id,
                          user_request: item.request,
                          interactive: item.supports_interactive,
                          sync: false,
                        })
                      }
                    >
                      启动此场景
                    </button>
                  </article>
                ))}
              </div>
            ) : null}
          </section>
        ) : detailLoading && !detail ? (
          <section className="surface skeleton-stack" aria-label="正在加载项目详情">
            <div className="skeleton-line skeleton-line--med" />
            <div className="skeleton-line" />
            <div className="skeleton-line skeleton-line--short" />
          </section>
        ) : detail ? (
          <>
            <PipelineBar detail={detail} />

            <div
              className={
                tab === "roles"
                  ? "workbench-split workbench-split--single"
                  : "workbench-split"
              }
            >
              <section className="surface" aria-label="项目明细视图">
                <div className="tab-bar">
                  <div className="tab-list" role="tablist" aria-label="工作台页签">
                    <button
                      type="button"
                      role="tab"
                      className="tab-btn"
                      aria-selected={tab === "board"}
                      onClick={() => setTab("board")}
                    >
                      <span>工单看板</span>
                      <span className="tab-count">
                        {detail.view.work_orders.length}
                      </span>
                    </button>
                    <button
                      type="button"
                      role="tab"
                      className="tab-btn"
                      aria-selected={tab === "spec"}
                      onClick={() => setTab("spec")}
                    >
                      <span>方案与契约</span>
                      <span className="tab-count">{detail.specs.length}</span>
                    </button>
                    <button
                      type="button"
                      role="tab"
                      className="tab-btn"
                      aria-selected={tab === "evidence"}
                      onClick={() => setTab("evidence")}
                    >
                      <span>证据与审批</span>
                      <span className="tab-count">
                        {detail.evidence.length + detail.approval_requests.length}
                      </span>
                    </button>
                    <button
                      type="button"
                      role="tab"
                      className="tab-btn"
                      aria-selected={tab === "timeline"}
                      onClick={() => setTab("timeline")}
                    >
                      <span>事件流</span>
                      <span className="tab-count">{detail.events.length}</span>
                    </button>
                    <button
                      type="button"
                      role="tab"
                      className="tab-btn"
                      aria-selected={tab === "roles"}
                      onClick={() => setTab("roles")}
                    >
                      <span>角色插件池</span>
                      <span className="tab-count">{roles.length}</span>
                    </button>
                  </div>
                </div>

                {tab === "board" ? (
                  <WorkOrdersView
                    key={detail.view.project_id}
                    detail={detail}
                    statusFilter={statusFilter}
                    onStatusFilterChange={setStatusFilter}
                  />
                ) : tab === "spec" ? (
                  <SpecView key={detail.view.project_id} detail={detail} />
                ) : tab === "evidence" ? (
                  <EvidenceView key={detail.view.project_id} detail={detail} />
                ) : tab === "timeline" ? (
                  <TimelineView
                    key={detail.view.project_id}
                    events={detail.events}
                  />
                ) : (
                  <RolesView roles={roles} />
                )}
              </section>

              {tab !== "roles" ? (
                <ChatPanel
                  key={detail.view.project_id}
                  detail={detail}
                  busy={actionBusy}
                  onAnswer={handleAnswer}
                  onIterate={handleIterate}
                  onDecideApproval={handleDecideApproval}
                />
              ) : null}
            </div>
          </>
        ) : null}
      </main>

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
