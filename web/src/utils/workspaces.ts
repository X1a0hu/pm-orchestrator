import { useEffect, useState } from "react";
import { listWorkspaces } from "../api/client";
import type { ProjectSummary, WorkspaceEntry, WorkspaceSession } from "../types/api";

export function useWorkspaces(active: string, {sessions = false, path, revision = 0, enabled = true}: {
  sessions?: boolean; path?: string; revision?: number; enabled?: boolean;
} = {}) {
  const [entries, setEntries] = useState<WorkspaceEntry[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  useEffect(() => {
    if (!enabled) return;
    const controller = new AbortController();
    const { signal } = controller;
    setLoading(true);
    setError("");
    listWorkspaces({sessions, workspace: path, signal}).then(result => {
      if (signal.aborted) return;
      if (result.workspace !== active) throw new Error("工作区已在别处切换，请刷新页面。");
      if (path && !result.workspaces.some(row => row.path === path && row.sessions)) {
        throw new Error("工作区已变化，请刷新列表。");
      }
      setEntries(result.workspaces);
    }).catch(err => {
      if (!signal.aborted) {
        setEntries([]);
        setError(err instanceof Error ? err.message : "工作区列表加载失败");
      }
    }).finally(() => { if (!signal.aborted) setLoading(false); });
    return () => controller.abort();
  }, [active, sessions, path, revision, enabled]);
  return {entries, loading, error, setError};
}

// A workspace switch may race a rename, archive or reuse of a project ID.
export function previewedSession(projects: ProjectSummary[], requested: WorkspaceSession) {
  return projects.find(p => p.session_state === "active" && p.project_id === requested.project_id &&
    !!requested.created_at && p.created_at === requested.created_at);
}
