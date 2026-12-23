import type { ProjectDetailResponse, ProjectEvent, RoleManifest } from "../types/api";
import { consultationText } from "./collaboration";
import { describeRoute, roleLabel } from "./format";

export type Selection = string[] | undefined;
export const advisorId = (role: string) => "consult:" + role;

export function selectionLabel(selected: Selection) {
  if (!selected) return "PM 按需邀请";
  return selected.length ? selected.map(roleLabel).join("、") : "仅 PM 回答";
}

export function selectableRoles(roles: RoleManifest[]) {
  return roles.filter(r => r.id !== "pm" && !r.id.startsWith("consult:"));
}

export function advisorTargets(roles: RoleManifest[], targets: string[]) {
  // Keep saved overrides editable when a role is disabled or no longer installed.
  return new Set([...selectableRoles(roles).map(r => advisorId(r.id)),
    ...targets.filter(id => id.startsWith("consult:"))]);
}

export function toggleSelection(selected: Selection, id: string, limit: number): Selection {
  if (!selected?.includes(id)) return (selected?.length ?? 0) < limit ? [...(selected ?? []), id] : selected;
  return selected.length === 1 ? undefined : selected.filter(item => item !== id);
}

// Only completing a suggestion changes recipients. A pasted address or source
// snippet stays text, including its @ sign, until the user makes a selection.
export function mentionAt(text: string, caret: number) {
  const token = text.slice(0, caret).match(/(?:^|\s)([@＠]([\p{L}\p{N}_.-]{0,128}))$/u);
  if (!token || /[\p{L}\p{N}_.-]/u.test(text.charAt(caret))) return;
  return {start: caret - token[1].length, end: caret, query: token[2].toLowerCase()};
}

export function matchingAdvisors(roles: RoleManifest[], selected: Selection, query: string) {
  return roles.filter(role => !selected?.includes(role.id) &&
    [role.id, roleLabel(role.id), role.name].some(value => value?.toLowerCase().includes(query)));
}

export type Advisor = {
  role: string;
  model: string;
  state: "waiting" | "asking" | "replied" | "failed" | "interrupted";
  question?: string;
  answer?: string;
};
export type Round = {members: Advisor[]; requested: boolean};
export const advisorStatus = {waiting: "等待中", asking: "咨询中", replied: "已回复", failed: "未回复", interrupted: "已中断"};

// There is at most one active discussion per project. Its marker and public
// excerpts are durable milestones. Routine events between them may be paginated.
function readConsultations(events: ProjectEvent[], discussing: boolean) {
  const rounds = new Map<string, Round>();
  let current: Round | undefined;
  let active = false;
  for (const event of events) {
    const {event_type: type, payload} = event;
    if (type === "conversation.started") {
      current = undefined;
      active = true;
    } else if (type === "conversation.consulting") {
      current = undefined;
      if (typeof payload.message_id !== "string" || !payload.message_id || !Array.isArray(payload.members)) continue;
      const members: Advisor[] = [];
      for (const entry of payload.members) {
        if (!entry || typeof entry.role_id !== "string" || !entry.role_id || members.some(m => m.role === entry.role_id)) continue;
        members.push({role: entry.role_id, model: describeRoute(entry).model, state: "interrupted"});
      }
      if (!members.length) continue;
      current = {members, requested: payload.requested_by === "user"};
      rounds.set(payload.message_id, current);
    } else if (["conversation.completed", "conversation.error", "conversation.stopped"].includes(type)) {
      current = undefined;
      active = false;
    } else if (current && type.startsWith("consult.")) {
      const member = current.members.find(member => member.role === event.actor || advisorId(member.role) === event.actor);
      if (!member) continue;
      if (type === "consult.started") member.question = consultationText(event);
      if (type === "consult.completed" || type === "consult.failed") {
        member.state = type === "consult.completed" ? "replied" : "failed";
        member.answer = consultationText(event);
      }
    }
  }
  if (current && active && discussing) {
    for (const member of current.members) {
      if (member.state === "interrupted") member.state = member.question ? "asking" : "waiting";
    }
  }
  return {rounds, current: active && discussing ? current : undefined};
}

export function consultationRounds(events: ProjectEvent[], discussing: boolean) {
  return readConsultations(events, discussing).rounds;
}

export function activeAdvisors(detail: ProjectDetailResponse) {
  if (!detail.discussing && !(detail.executing && detail.workflow.mode === "plan" && detail.view.status === "plan")) return;
  // An assistant turn can leave the previous plan and its roster in place.
  // Only a marker in the active turn tells us who is actually being consulted.
  return readConsultations(detail.events, true).current?.members;
}
