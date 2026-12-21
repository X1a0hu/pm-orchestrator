import type { ConfigResponse, ProjectSummary } from "../types/api";

export function canBePrimary(project: ProjectSummary) {
  return project.mode === "live" && project.session_state === "active" && !!project.created_at && !!project.workspace_path;
}

export function primarySession(projects: ProjectSummary[], startup?: ConfigResponse) {
  // Two parallel reads can straddle a workspace switch. Never guess from activity or titles.
  return projects.find(p => p.is_primary && canBePrimary(p) && (!startup || (
    p.project_id === startup.primary_project_id && (!startup.primary_created_at || p.created_at === startup.primary_created_at))));
}
