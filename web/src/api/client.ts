import type {
  ConfigResponse,
  CreateProjectPayload,
  ProjectDetailResponse,
  ProjectEvent,
  ProjectSummary,
  RoleManifest,
} from "../types/api";

export class ApiError extends Error {
  status: number;

  constructor(status: number, message: string) {
    super(message);
    this.name = "ApiError";
    this.status = status;
  }
}

async function requestJson<T>(url: string, init?: RequestInit): Promise<T> {
  const response = await fetch(url, {
    ...init,
    headers: {
      "Content-Type": "application/json",
      ...(init?.headers ?? {}),
    },
  });
  if (!response.ok) {
    let message = `请求失败 (${response.status})`;
    try {
      const data = (await response.json()) as { detail?: unknown };
      if (typeof data.detail === "string" && data.detail.trim()) {
        message = data.detail;
      }
    } catch {
      // Fall back to HTTP status text when body is not JSON.
    }
    throw new ApiError(response.status, message);
  }
  return (await response.json()) as T;
}

export async function getConfig(): Promise<ConfigResponse> {
  return requestJson<ConfigResponse>("/api/config");
}

export async function getRoles(): Promise<RoleManifest[]> {
  const res = await requestJson<{ roles: RoleManifest[] }>("/api/roles");
  return res.roles;
}

export async function listProjects(): Promise<ProjectSummary[]> {
  const res = await requestJson<{ projects: ProjectSummary[] }>("/api/projects");
  return res.projects;
}

export async function createProject(
  payload: CreateProjectPayload
): Promise<ProjectDetailResponse> {
  return requestJson<ProjectDetailResponse>("/api/projects", {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export async function getProject(projectId: string): Promise<ProjectDetailResponse> {
  return requestJson<ProjectDetailResponse>(
    `/api/projects/${encodeURIComponent(projectId)}`
  );
}

export async function submitAnswer(
  projectId: string,
  answer: string,
  responder = "user"
): Promise<ProjectDetailResponse> {
  return requestJson<ProjectDetailResponse>(
    `/api/projects/${encodeURIComponent(projectId)}/answer`,
    {
      method: "POST",
      body: JSON.stringify({ answer, responder, sync: false }),
    }
  );
}

export async function decideApproval(
  projectId: string,
  approvalId: string,
  payload: { approved: boolean; approver: string; reason: string }
): Promise<ProjectDetailResponse> {
  return requestJson<ProjectDetailResponse>(
    `/api/projects/${encodeURIComponent(projectId)}/approvals/${encodeURIComponent(approvalId)}`,
    {
      method: "POST",
      body: JSON.stringify({ ...payload, sync: false }),
    }
  );
}

export async function submitIterate(
  projectId: string,
  feedback: string
): Promise<ProjectDetailResponse> {
  return requestJson<ProjectDetailResponse>(
    `/api/projects/${encodeURIComponent(projectId)}/iterate`,
    {
      method: "POST",
      body: JSON.stringify({ feedback, sync: false }),
    }
  );
}

export interface StreamHandlers {
  onEvent: (event: ProjectEvent) => void;
  onState: (state: {
    project_id: string;
    status: string;
    running: boolean;
    current_step: number;
  }) => void;
  onOpen?: () => void;
  onError?: () => void;
}

export function subscribeProjectEvents(
  projectId: string,
  afterSeq: number,
  handlers: StreamHandlers
): () => void {
  const url = `/api/projects/${encodeURIComponent(projectId)}/events/stream?after_seq=${afterSeq}`;
  const source = new EventSource(url);

  source.onopen = () => {
    handlers.onOpen?.();
  };

  source.addEventListener("project_event", (raw) => {
    try {
      const parsed = JSON.parse((raw as MessageEvent).data) as ProjectEvent;
      handlers.onEvent(parsed);
    } catch {
      // Ignore malformed chunk.
    }
  });

  source.addEventListener("project_state", (raw) => {
    try {
      const parsed = JSON.parse((raw as MessageEvent).data) as {
        project_id: string;
        status: string;
        running: boolean;
        current_step: number;
      };
      handlers.onState(parsed);
    } catch {
      // Ignore malformed chunk.
    }
  });

  source.onerror = () => {
    handlers.onError?.();
  };

  return () => {
    source.close();
  };
}
