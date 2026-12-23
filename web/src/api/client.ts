import type {
  AuthStatusResponse,
  WorkspaceBrowseResponse,
  WorkspaceEntry,
  WorkspaceSession,
  ConfigResponse,
  ConcurrencyResponse,
  ConcurrencySettings,
  FeatureSettings,
  FeaturesResponse,
  HarnessesResponse,
  HarnessBackend,
  HarnessLogin,
  HistoryKind,
  HistoryPage,
  UpdateCustomAPIPayload,
  CreateProjectPayload,
  ConversationMessage,
  MemoryEdit,
  MemoryEntry,
  MemoryHeader,
  MemoryPage,
  MemorySession,
  MemoryView,
  ProjectDetailResponse,
  ProjectEvent,
  ProjectSummary,
  ProjectHarnessConfig,
  SessionAction,
  RoleManifest,
} from "../types/api";
import type { UsageGrouping, UsagePage } from "../types/usage";

export class ApiError extends Error {
  status: number;

  constructor(status: number, message: string) {
    super(message);
    this.name = "ApiError";
    this.status = status;
  }
}

async function requestJson<T>(url: string, init?: RequestInit, timeoutMs = init?.method ? 90_000 : 30_000): Promise<T> {
  const controller = new AbortController();
  const cancel = () => controller.abort();
  if (init?.signal?.aborted) cancel();
  else init?.signal?.addEventListener("abort", cancel, {once: true});
  const timer = globalThis.setTimeout(cancel, timeoutMs);
  try {
    return await fetchJson<T>(url, {...init, signal: controller.signal});
  } catch (error) {
    if (init?.signal?.aborted || error instanceof ApiError) throw error;
    const message = controller.signal.aborted ? "请求超时" : "连接中断或服务响应异常";
    throw new Error(init?.method ? message + "，请先刷新核对操作结果，避免重复提交" : message + "，请检查连接");
  } finally {
    globalThis.clearTimeout(timer);
    init?.signal?.removeEventListener("abort", cancel);
  }
}

async function fetchJson<T>(url: string, init: RequestInit): Promise<T> {
  const response = await fetch(url, {
    ...init,
    credentials: "same-origin",
    headers: {
      "Content-Type": "application/json",
      ...(init?.headers ?? {}),
    },
  });
  if (!response.ok) {
    if (response.status === 401 && url !== "/api/auth/login") {
      window.dispatchEvent(new Event("pm:unauthorized"));
    }
    let message = `请求失败 (${response.status})`;
    try {
      const data = (await response.json()) as { detail?: unknown };
      if (typeof data.detail === "string" && data.detail.trim()) {
        message = data.detail;
      } else if (response.status === 422 && Array.isArray(data.detail)) {
        // Pydantic errors may also include credentials, file bodies or an entire request in "input".
        const issue = data.detail[0];
        const path = Array.isArray(issue?.loc) ? issue.loc.filter((key: unknown) => key !== "body").join(".") : "";
        const reason = typeof issue?.msg === "string" ? issue.msg : "请检查输入内容";
        message = path ? `参数 ${path} 有误，${reason}` : reason;
      }
    } catch {
      // Fall back to HTTP status text when body is not JSON.
    }
    throw new ApiError(response.status, message);
  }
  if (response.status === 204) return undefined as T;
  return (await response.json()) as T;
}

export function getAuthStatus() {
  return requestJson<AuthStatusResponse>("/api/auth/status", { cache: "no-store" });
}

export function loginWithToken(token: string) {
  return requestJson<AuthStatusResponse>("/api/auth/login", {
    method: "POST", body: JSON.stringify({ token }),
  });
}

export function logoutSession() {
  return requestJson<AuthStatusResponse>("/api/auth/logout", { method: "POST" });
}

export function getHarnesses() {
  return requestJson<HarnessesResponse>("/api/harnesses", { cache: "no-store" });
}

export function getConcurrency(signal?: AbortSignal) {
  return requestJson<ConcurrencyResponse>("/api/concurrency", {cache: "no-store", signal});
}

export function saveConcurrency(settings: ConcurrencySettings) {
  return requestJson<ConcurrencyResponse>("/api/concurrency", {
    method: "PUT", body: JSON.stringify(settings),
  });
}

export function getFeatures(signal?: AbortSignal) {
  return requestJson<FeaturesResponse>("/api/features", {cache: "no-store", signal});
}

export function saveFeatures(settings: FeatureSettings) {
  return requestJson<FeaturesResponse>("/api/features", {
    method: "PUT", body: JSON.stringify(settings),
  });
}

export interface ModelCatalog {
  models: string[];
  options?: Record<string, {efforts: import("../types/api").ReasoningEffort[]; fast: boolean | null}>;
  source?: "sub2api";
  stale?: boolean;
}

export function getModels(backend: HarnessBackend) {
  return requestJson<ModelCatalog>(`/api/harnesses/${backend}/models`, {cache: "no-store"});
}

export function saveModels(workspace: string, config: ProjectHarnessConfig | null, session?: ProjectSummary) {
  const url = session ? `/api/projects/${encodeURIComponent(session.project_id)}/harness` : "/api/harnesses/defaults";
  return requestJson(url, {
    method: "POST", body: JSON.stringify({workspace, config, created_at: session?.created_at}),
  });
}

export function harnessLogin(backend: HarnessBackend, action: "start" | "status" | "submit" | "cancel",
                             flow_id?: string, code?: string) {
  return requestJson<HarnessLogin>(`/api/harnesses/${backend}/login`, {
    method: "POST", body: JSON.stringify({ action, flow_id, code }),
    cache: "no-store", keepalive: action === "cancel",
  });
}

export function updateCustomAPI(payload: UpdateCustomAPIPayload) {
  return requestJson<HarnessesResponse>("/api/harnesses/custom-api", {
    method: "POST", body: JSON.stringify(payload),
  });
}

export async function getConfig(): Promise<ConfigResponse> {
  return requestJson<ConfigResponse>("/api/config");
}

export function browseWorkspaces(path?: string, signal?: AbortSignal) {
  const query = path === undefined ? "" : "?path=" + encodeURIComponent(path);
  return requestJson<WorkspaceBrowseResponse>("/api/workspaces/browse" + query, {cache: "no-store", signal});
}

export function listWorkspaces(options: {sessions?: boolean; workspace?: string; signal?: AbortSignal} = {}) {
  const query = new URLSearchParams();
  if (options.sessions) query.set("include_sessions", "true");
  if (options.workspace) query.set("workspace", options.workspace);
  return requestJson<{workspace: string; workspaces: WorkspaceEntry[]}>(
    "/api/workspaces" + (query.size ? "?" + query : ""), {signal: options.signal, cache: "no-store"});
}

export function switchWorkspace(workspace: string, createIfMissing = false, existingOnly = false) {
  return requestJson<ConfigResponse>("/api/workspace", {
    method: "POST",
    body: JSON.stringify({ workspace, create_if_missing: createIfMissing, ...(existingOnly && {existing_only: true}) }),
  });
}

export async function getRoles(workspace?: string, signal?: AbortSignal): Promise<RoleManifest[]> {
  const query = workspace ? "?workspace=" + encodeURIComponent(workspace) : "";
  const res = await requestJson<{ roles: RoleManifest[] }>("/api/roles" + query, { signal });
  return res.roles;
}

export async function listProjects(workspace?: string): Promise<ProjectSummary[]> {
  const query = new URLSearchParams({include_inactive: "true"});
  if (workspace) query.set("workspace", workspace);
  const res = await requestJson<{ projects: ProjectSummary[] }>("/api/projects?" + query);
  return res.projects;
}

interface MessageExcerpt { role: "pm" | "user"; text: string }
export interface MessageHit extends WorkspaceSession {
  seq: number;
  sent_at: string;
  role: "pm" | "user";
  before: string;
  match: string;
  after: string;
  previous?: MessageExcerpt;
  next?: MessageExcerpt;
}
export interface MessageSearchPage {
  workspace: string;
  hits: MessageHit[];
  next_before: number | null;
}

export async function searchMessages(workspace: string, query: string, before: number | undefined, signal: AbortSignal) {
  const page = await requestJson<MessageSearchPage>("/api/workspace/messages/search", {
    method: "POST", cache: "no-store", body: JSON.stringify({workspace, query, before}), signal,
  }, 15_000);
  if (page.workspace !== workspace) throw new Error("工作区已切换，请刷新页面。");
  return page;
}

export function changeSession(workspace: string, project: ProjectSummary, action: SessionAction, title?: string) {
  if (action === "primary" || action === "unprimary") {
    return requestJson<{primary_project_id: string | null}>("/api/workspace/primary-session", {
      method: "PUT", body: JSON.stringify({workspace, project_id: project.project_id,
        created_at: project.created_at, primary: action === "primary"}),
    });
  }
  return requestJson<void>(`/api/projects/${encodeURIComponent(project.project_id)}/session`, {
    method: "POST",
    body: JSON.stringify({ workspace, created_at: project.created_at, action, title }),
  });
}

export function getProjectUsage({projectId, workspace, created_at}: MemorySession, group_by: UsageGrouping,
                                offset: number, limit: number, signal?: AbortSignal) {
  return requestJson<UsagePage>('/api/projects/' + encodeURIComponent(projectId) + '/usage', {
    method: "POST", signal, body: JSON.stringify({workspace, created_at, group_by, offset, limit}),
  });
}

export function searchMemory({projectId, ...session}: MemorySession, view: MemoryView,
                             filters: {query: string; source_id: string; offset: number}, signal?: AbortSignal) {
  return requestJson<MemoryPage>('/api/projects/' + encodeURIComponent(projectId) + '/memory/search', {
    method: "POST", signal, body: JSON.stringify({...session, view, ...filters}),
  });
}

export function updateMemory({projectId, ...session}: MemorySession, edit: MemoryEdit) {
  return requestJson<MemoryEntry>('/api/projects/' + encodeURIComponent(projectId) + '/memory', {
    method: "POST", body: JSON.stringify({...session, edit}),
  });
}

export function forgetMemory({projectId, ...session}: MemorySession, {actor, updated_at}: MemoryHeader) {
  return requestJson<void>('/api/projects/' + encodeURIComponent(projectId) + '/memory/forget', {
    method: "POST", body: JSON.stringify({...session, actor, updated_at}),
  });
}

function sessionHeaders(createdAt?: string): Record<string, string> {
  return createdAt ? {"X-PM-Session-Created-At": createdAt} : {};
}

function requestDetail(url: string, init: RequestInit, createdAt?: string) {
  return requestJson<ProjectDetailResponse>(url, {...init,
    headers: {...init.headers, ...sessionHeaders(createdAt), "X-PM-History-Limit": "80"}});
}

export function earlierHistory(projectId: string, detail: ProjectDetailResponse, kind: HistoryKind,
                               beforeSeq: number, signal: AbortSignal) {
  return requestJson<HistoryPage>(`/api/projects/${encodeURIComponent(projectId)}/history`, {
    method: "POST", signal, body: JSON.stringify({workspace: detail.workspace_path, created_at: detail.created_at,
      kind, before_seq: beforeSeq, limit: detail.history?.limit}),
  });
}

export async function createProject(
  payload: CreateProjectPayload
): Promise<ProjectDetailResponse> {
  return requestDetail("/api/projects", {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export async function getProject(projectId: string, signal?: AbortSignal, createdAt?: string): Promise<ProjectDetailResponse> {
  return requestDetail(
    `/api/projects/${encodeURIComponent(projectId)}`, { signal }, createdAt
  );
}

export function sendDialog(projectId: string, action: import("../types/api").DialogAction, createdAt?: string) {
  const route = "queue_action" in action ? "queue" : "deliver" in action ? "deliver" : "resume" in action ? "resume" : "plan" in action ? "execute" : "turn";
  const body = "deliver" in action ? {sync: false} :
    "resume" in action ? {sync: false, extra_rework: action.extra_rework, verification_key: action.verification_key} : action;
  return requestDetail(`/api/projects/${encodeURIComponent(projectId)}/${route}`,
    {method: "POST", body: JSON.stringify(body)}, createdAt);
}

export function checkEngine(backend: string, model: string) {
  return requestJson<{connected:boolean; read:boolean; write:boolean; command:boolean; sandbox:boolean|null; transport?:string}>(
    `/api/harnesses/${backend}/check?model=${encodeURIComponent(model)}`, {method:"POST"}, 30 * 60_000);
}

export function stopProject(projectId: string, lane: "discussion" | "execution", createdAt?: string) {
  return requestJson<{stopping: boolean}>(`/api/projects/${encodeURIComponent(projectId)}/stop?lane=${lane}`,
    {method: "POST", headers: sessionHeaders(createdAt)});
}

export async function submitAnswer(
  projectId: string,
  answer: string,
  responder = "user",
  createdAt?: string
): Promise<ProjectDetailResponse> {
  return requestDetail(
    `/api/projects/${encodeURIComponent(projectId)}/answer`,
    {
      method: "POST",
      body: JSON.stringify({ answer, responder, sync: false }),
    }, createdAt
  );
}

export async function decideApproval(
  projectId: string,
  approvalId: string,
  payload: { approved: boolean; approvalToken?: string; reason: string },
  createdAt?: string
): Promise<ProjectDetailResponse> {
  return requestDetail(
    `/api/projects/${encodeURIComponent(projectId)}/approvals/${encodeURIComponent(approvalId)}`,
    {
      method: "POST",
      headers: payload.approvalToken ? {"X-PM-Approval-Token": payload.approvalToken} : {},
      body: JSON.stringify({ approved: payload.approved, reason: payload.reason, sync: false }),
    }, createdAt
  );
}

export async function submitIterate(
  projectId: string,
  feedback: string,
  createdAt?: string
): Promise<ProjectDetailResponse> {
  return requestDetail(
    `/api/projects/${encodeURIComponent(projectId)}/iterate`,
    {
      method: "POST",
      body: JSON.stringify({ feedback, sync: false }),
    }, createdAt
  );
}

export interface StreamHandlers {
  onClosed: () => void;
  onEvent: (event: ProjectEvent) => void;
  onMessage: (seq: number, message: ConversationMessage) => void;
  onHeartbeat: () => void;
  onGap: () => void;
  onState: (state: {
    project_id: string;
    status: string;
    running: boolean;
    executing: boolean;
    discussing: boolean;
    current_step: number;
  }) => void;
  onOpen?: () => void;
  onError?: (closed: boolean) => void;
}

export function subscribeProjectEvents(
  projectId: string,
  afterSeq: number,
  afterMessageSeq: number,
  handlers: StreamHandlers,
  createdAt?: string,
): () => void {
  const url = `/api/projects/${encodeURIComponent(projectId)}/events/stream?after_seq=${afterSeq}&after_message_seq=${afterMessageSeq}`
    + (createdAt ? "&created_at=" + encodeURIComponent(createdAt) : "");
  const source = new EventSource(url);
  source.addEventListener("session_closed", () => {
    source.close();
    handlers.onClosed();
  });

  source.onopen = () => {
    handlers.onOpen?.();
  };

  source.addEventListener("project_heartbeat", handlers.onHeartbeat);
  source.addEventListener("project_message", (raw) => {
    try {
      const {seq, message} = JSON.parse((raw as MessageEvent).data);
      if (Number.isSafeInteger(seq) && seq > 0 && message?.project_id === projectId &&
          typeof message.message_id === "string" && typeof message.content === "string" &&
          typeof message.actor === "string" && typeof message.created_at === "string" &&
          message.metadata && typeof message.metadata === "object") {
        handlers.onMessage(seq, message);
        return;
      }
    } catch {
      // EventSource can advance its cursor even for a malformed frame.
    }
    handlers.onGap();
  });

  source.addEventListener("project_event", (raw) => {
    try {
      const parsed = JSON.parse((raw as MessageEvent).data) as ProjectEvent;
      handlers.onEvent(parsed);
    } catch {
      handlers.onGap();
    }
  });

  source.addEventListener("project_state", (raw) => {
    try {
      const parsed = JSON.parse((raw as MessageEvent).data) as Parameters<StreamHandlers["onState"]>[0];
      handlers.onState(parsed);
    } catch {
      handlers.onGap();
    }
  });

  source.onerror = () => {
    // EventSource does not expose the HTTP status of a rejected reconnect.
    void getAuthStatus().then(({ authenticated }) => {
      if (!authenticated) window.dispatchEvent(new Event("pm:unauthorized"));
    }).catch(() => {});
    handlers.onError?.(source.readyState === EventSource.CLOSED);
  };

  return () => {
    source.close();
  };
}
