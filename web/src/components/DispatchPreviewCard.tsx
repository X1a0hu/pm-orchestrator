import type { DispatchPreview } from "../types/api";
import { describeRoute, memberLabel } from "../utils/format";
import { BotAvatar } from "./BotAvatar";

export function DispatchPreviewCard({preview}: {preview: DispatchPreview}) {
  const {proposal, routes} = preview;
  return <section className="dispatch-preview" aria-label="派工预览">
    <h3>派工预览</h3>
    <p>{proposal.summary}</p>
    {proposal.selected_members.map(member => {
      const route = routes.find(r => r.instance_id === member.instance_id);
      const description = route && describeRoute({...route.binding, source: route.source,
        requested_tier: member.routing_tier, routing_reason: member.routing_reason});
      const commands = member.allowed_commands ?? [];
      return <details key={member.instance_id}>
        <summary>
          <BotAvatar size={19} roleId={member.role_id} instanceId={member.instance_id} mood="idle" />
          <strong>{memberLabel(member.role_id, member.instance_id)}</strong>
          {description && <span>{description.model}</span>}
        </summary>
        <div className="dispatch-description">
          <p>{member.rationale}</p>
          {member.task_guidance && <p>{member.task_guidance}</p>}
          {description && <p>{description.suggestion}{description.reason && " · " + description.reason}</p>}
          <div>读取　{member.read_scope == null ? "项目允许的文件" : member.read_scope.join("、") || "无"}</div>
          <div>写入　{member.write_scope.join("、") || "无"}</div>
          <div>工具　{member.allowed_tools?.join("、") || "无"}</div>
          <div>命令　{commands.length ? "仅限隔离环境" : "无"}</div>
          {commands.map((command, i) => <code key={i}>{command}</code>)}
        </div>
      </details>;
    })}
    <details>
      <summary>验收项 · {proposal.acceptance_criteria.length}</summary>
      <ul>{proposal.acceptance_criteria.map(c => {
        const owner = proposal.selected_members.find(m => m.deliverable_owner_for.includes(c.id));
        return <li key={c.id}>{c.description}（{c.mandatory ? "必验" : "选验"}
          {owner && " · 交付 " + owner.instance_id} · 核验 {c.verifiable_by}）</li>;
      })}</ul>
    </details>
    {proposal.selected_members.some(m => m.role_id === "qa") && <p>复核前会核对实际作者，必要时改用已配置的独立模型或暂停。</p>}
  </section>;
}
