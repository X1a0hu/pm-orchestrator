import { Check, ChevronDown, FileCode2, ListChecks, Route } from "lucide-react";
import type { ProjectDetailResponse, WorkOrder } from "../types/api";
import { routedEvent, routingSummary, routingTierLabels } from "../utils/format";
import { criterionLabel, staleReview } from "../utils/verification";
import { AgentMessage } from "./AgentMessage";
import { RoutingFacts } from "./RoutingFacts";

// Match the dispatcher's assignment block, leaving any revision request and
// the original Markdown (including references inside code blocks) intact.
export function taskText(detail: ProjectDetailResponse, order: WorkOrder, historical = false) {
  const member = historical ? undefined : detail.brief?.selected_members.find(m => m.instance_id === order.instance_id);
  const spec = detail.specs.find(s => s.version === order.spec_version);
  const source = order.goal.trim();
  const body = spec?.clauses.filter(c => c.owner_instance_id === order.instance_id).map(c => c.details).join("\n").trim();
  const prefix = [member?.rationale, ...(member?.deliverable_owner_for ?? [])].filter(Boolean).join("\n").trim();
  const block = [prefix, body].filter(Boolean).join("\n");
  if (prefix && (source === block || source.endsWith("\n" + block))) {
    const feedback = source.slice(0, -block.length).trim();
    return [feedback, body || member?.rationale].filter(Boolean).join("\n\n");
  }
  // A historical assignment may no longer be in the current brief.
  if (body && source.endsWith("\n" + body)) {
    const lines = source.slice(0, -body.length).trimEnd().split("\n");
    const ids = new Set(order.criteria_ids);
    while (lines.length && ids.has(lines.at(-1)!.trim())) lines.pop();
    return [...lines, "", body].join("\n").trim();
  }
  let text = source;
  const rationale = member?.rationale.trim();
  if (rationale && text.startsWith(rationale + "\n")) text = text.slice(rationale.length).trimStart();
  const lines = text.split("\n");
  const ids = new Set(order.criteria_ids);
  let start = 0;
  while (start < lines.length && ids.has(lines[start].trim())) start++;
  return lines.slice(start).join("\n").trim() || (rationale && source.startsWith(rationale) ? rationale : source);
}

export function taskPreview(detail: ProjectDetailResponse, order: WorkOrder, historical = false) {
  const lines = taskText(detail, order, historical).split("\n");
  const line = lines.find(s => s.trim() && !/^#{1,6}\s/.test(s)) ?? lines[0];
  return line.replace(/^#{1,6}\s+/, "").replace(/\*\*|`/g, "").trim();
}

export function FileList({paths}: {paths: string[]}) {
  return <div className="task-files">{paths.map((path, i) =>
    <div key={i}><FileCode2 size={14} aria-hidden/><code dir="auto">{path}</code></div>)}</div>;
}

export function TaskContent({detail, order, orderView}: {
  detail: ProjectDetailResponse; order: WorkOrder; orderView?: "current" | "history";
}) {
  const historical = orderView === "history";
  const member = historical ? undefined : detail.brief?.selected_members.find(m => m.instance_id === order.instance_id);
  const content = taskText(detail, order, historical);
  const spec = detail.specs.find(s => s.version === order.spec_version);
  const criteria = new Map(spec?.acceptance_criteria.map(c => [c.id, c.description]));
  const report = detail.view.latest_review;
  const event = routedEvent(detail.events, order);
  const route = event ? routingSummary(event) : null;
  const tier = order.routing_tier && routingTierLabels[order.routing_tier];
  const checks = new Map(!historical && report?.spec_version === order.spec_version && !staleReview(detail) &&
    (!report.reviewed_attempts || report.reviewed_attempts[order.order_id] === order.attempt_id)
    ? report.criteria_statuses.map(c => [c.criterion_id, c]) : []);
  return <div className="task-content">
    {orderView && (content.length > 165 || content.split("\n").length > 4) ? <details className="order-goal">
      <summary><span>{taskPreview(detail, order, historical)}</span><b>展开全文</b><b>收起全文</b><ChevronDown size={14} aria-hidden/></summary>
      <AgentMessage text={content}/>
    </details> : <AgentMessage text={content}/>}
    {(route || tier || order.routing_reason || order.task_guidance) && <details className="task-fold">
      <summary><Route size={16} aria-hidden/>派工与模型 <span>{route?.label || (tier ? "建议" + tier + "档" : "任务提示")}</span><ChevronDown size={15} aria-hidden/></summary>
      <dl className="approval-detail-box">
        {!route && tier && <div className="approval-kv"><dt>派工选择</dt><dd>暂无本次派工记录</dd></div>}
        <RoutingFacts event={event} reason={order.routing_reason}/>
        {order.task_guidance && <div className="approval-kv"><dt>任务提示</dt><dd>{order.task_guidance}</dd></div>}
      </dl>
    </details>}
    {order.criteria_ids.length > 0 && <details className="task-fold">
      <summary><ListChecks size={16} aria-hidden/>验收明细 <span>{order.criteria_ids.length} 项</span><ChevronDown size={15} aria-hidden/></summary>
      <div className="task-criteria">
        {order.criteria_ids.map(id => <div key={id}>
          <div><code>{id}</code>
            {checks.get(id)?.status === "verified" && <span className="task-pass"><Check size={13}/>{criterionLabel(checks.get(id)!)}</span>}
            {checks.get(id)?.status === "failed" && <span className="execution-blocked">未通过</span>}
            {checks.get(id)?.status === "unverified" && <span>待验证</span>}
          </div>
          {criteria.has(id) && <AgentMessage text={criteria.get(id)!}/>}
        </div>)}
      </div>
    </details>}
    <details className="task-fold">
      <summary><FileCode2 size={16} aria-hidden/>分工与文件范围 <span>{order.write_scope.length ? order.write_scope.length + " 个路径" : "只读"}</span><ChevronDown size={15} aria-hidden/></summary>
      {member?.rationale && content !== member.rationale.trim() && <AgentMessage text={member.rationale}/>}
      {orderView && !order.write_scope.length && <p className="order-read-only">此工单没有可写入的文件路径。</p>}
      <FileList paths={order.write_scope}/>
      {!orderView && <code className="task-reference">{order.order_id}</code>}
    </details>
  </div>;
}
