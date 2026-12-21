import { useEffect, useState } from "react";
import { getRoles } from "../api/client";
import type { HarnessBackend, ProjectHarnessConfig, RoleHarnessBinding, RoleManifest, RoutingTier } from "../types/api";

export type ModelTuning = Pick<RoleHarnessBinding, "effort" | "service_tier">;

export const routingTiers = ["fast", "balanced", "deep"] as const;

export function updateTier(config: ProjectHarnessConfig, tier: RoutingTier, backend: HarnessBackend | "",
                           model = "", options: ModelTuning = {}): ProjectHarnessConfig {
  const bindings = {...config.tier_bindings};
  if (backend) bindings[tier] = {backend, model: model || null, ...options};
  else delete bindings[tier];
  const updated: ProjectHarnessConfig = {...config, tier_bindings: bindings};
  if (!Object.keys(bindings).length) delete updated.tier_bindings;
  return updated;
}

export function updateModel(config: ProjectHarnessConfig, role: string, backend: HarnessBackend | "",
                            model = "", options: ModelTuning = {}): ProjectHarnessConfig {
  if (!role && backend) {
    return {...config, default_backend: backend, default_model: model || null,
      default_effort: options.effort, default_service_tier: options.service_tier};
  }
  const bindings = {...config.role_bindings};
  if (backend) bindings[role] = {backend, model: model || null, ...options};
  else delete bindings[role];
  return {...config, role_bindings: bindings};
}

// Keep existing overrides editable even when a plugin has been removed.
export function roleTargets(roles: RoleManifest[], config: ProjectHarnessConfig, initial = "") {
  const ids = new Set([...roles.map(role => role.id), "pm", "review", ...Object.keys(config.role_bindings)]);
  if (initial) ids.add(initial);
  return [...ids];
}

export function useWorkspaceRoles(roles: RoleManifest[], workspace?: string) {
  const [result, setResult] = useState<{path: string; roles: RoleManifest[]; error?: string}>();
  useEffect(() => {
    if (!workspace) return;
    const controller = new AbortController();
    const {signal} = controller;
    const timer = window.setTimeout(() => {
      void getRoles(workspace, signal).then(
        roles => { if (!signal.aborted) setResult({path: workspace, roles}); },
        () => { if (!signal.aborted) setResult({path: workspace, roles: [], error: "无法加载目标目录的角色"}); }
      );
    }, 180);
    return () => {
      controller.abort();
      window.clearTimeout(timer);
    };
  }, [workspace]);
  if (!workspace) return {roles, error: ""};
  return result?.path === workspace ? result : {roles: [], error: ""};
}
