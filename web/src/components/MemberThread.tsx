import { ChevronDown, Terminal } from "lucide-react";
import type { FeatureSettings, ProjectDetailResponse, ProjectEvent, RoleAssignment } from "../types/api";
import { memberLabel, shortHash } from "../utils/format";
import { ticketContext, ticketLabel } from "../utils/workOrders";
import { consultationText } from "../utils/collaboration";
import { DayStamp, MessageByline } from "./MessageTools";
import { AgentMessage } from "./AgentMessage";
import { BotAvatar } from "./BotAvatar";
import { FileList, TaskContent } from "./TaskContent";
import { TurnActivity } from "./ChatActivity";
import { advisorId } from "../utils/consultation";

// A role can advise and also work on the same project. Keep those transcripts
// separate even when the work order's instance ID is the same as the role ID.
export function inspectionOptions(detail: ProjectDetailResponse) {
  const options = new Map<string, {roleId: string; instanceId: string; advisor: boolean; fromBrief?: RoleAssignment}>();
  function addAdvisor(roleId: string) {
    if (roleId && roleId !== "pm") options.set(advisorId(roleId), {roleId, instanceId: roleId, advisor: true});
  }
  for (const role of detail.workflow.consultants ?? []) addAdvisor(role);
  for (const event of detail.events) {
    if (event.event_type === "conversation.consulting" && Array.isArray(event.payload.members)) {
      for (const m of event.payload.members) if (typeof m?.role_id === "string") addAdvisor(m.role_id);
    }
    if (event.event_type === "consult.started") addAdvisor(event.actor.replace(/^consult:/, ""));
  }
  for (const m of detail.brief?.selected_members ?? []) {
    options.set("member:" + m.instance_id, {roleId: m.role_id, instanceId: m.instance_id, advisor: false, fromBrief: m});
  }
  for (const o of detail.view.work_orders) {
    const id = "member:" + o.instance_id;
    if (!options.has(id)) options.set(id, {roleId: o.role_id, instanceId: o.instance_id, advisor: false});
  }
  return options;
}

function exchangesFor(events: ProjectEvent[], id: string, newestFirst: boolean) {
  const pairs: {event: ProjectEvent; text: string; speaker: string}[][] = [];
  let requested = false;
  for (const event of events) {
    if (event.event_type === "conversation.started") requested = false;
    if (event.event_type === "conversation.consulting") requested = event.payload.requested_by === "user";
    if (event.actor !== id && event.actor !== advisorId(id)) continue;
    const text = consultationText(event);
    if (!text) continue;
    const question = event.event_type === "consult.started";
    if (question || !pairs.length) pairs.push([]);
    pairs.at(-1)!.push({event, text, speaker: question ? requested ? "user" : "pm" : id});
  }
  return (newestFirst ? pairs.reverse() : pairs).flat();
}

export function MemberThread({ detail, activeBotId, activeMember, connected, inspecting, features }: {
  detail: ProjectDetailResponse;
  features?: FeatureSettings;
  activeBotId: string;
  connected: boolean;
  inspecting?: boolean;
  activeMember: { roleId: string; fromBrief?: RoleAssignment; advisor?: boolean } | null;
}) {
  if (activeMember?.advisor) {
    const exchanges = exchangesFor(detail.events, activeBotId, !!inspecting);
    return <div className="chat-column member-thread" aria-label="咨询记录">
      <span className="consultation-heading">咨询记录 · 只读摘录</span>
      {exchanges.length === 0 && <p className="field-helper">{detail.discussing ? "正在等待成员回复…" : "当前记录中没有可显示的咨询摘录。"}</p>}
      {exchanges.map(({event, text, speaker}, index) => {
        return <article className="bubble-row bubble-row--bot" key={event.seq}>
          <DayStamp date={event.created_at} previous={exchanges[index - 1]?.event.created_at}/>
          <MessageByline actor={speaker} roleId={speaker} date={event.created_at} text={text}
            name={speaker === "pm" ? "PM 主助手" : speaker === "user" ? "我 · 点名" : memberLabel(speaker)}/>
          <p className={event.event_type === "consult.failed" ? "bubble bubble--error" : "bubble bubble--bot consult-text"}>{text}</p>
        </article>;
      })}
    </div>;
  }
  const orders = detail.view.work_orders.filter(o => o.instance_id === activeBotId).reverse();
  const tickets = ticketContext(detail, features);
  return (
    <div className="chat-column member-thread">
      <TurnActivity key={activeBotId} member={activeBotId} detail={detail} connected={connected}/>
      {orders.map((order) => {
        const status = tickets.status(order);
        const result = [...detail.deliverables].reverse().find(d => d.order_id === order.order_id);
        return <article key={order.order_id} className="member-task">
          <header>
            <h2>任务说明 <small>v{order.spec_version}</small></h2>
            <span className={status === "accepted" ? "chip chip--ok" :
              status === "blocked" ? "chip chip--bad" : "chip chip--accent"}>
              {order === tickets.setup?.qa ? tickets.setup.label : ticketLabel(status)}
            </span>
          </header>
          {order.blocked_reason && (status === "ready" || status === "redispatch" ?
            <details className="order-previous-error"><summary>查看上次受阻原因</summary>
              <AgentMessage text={order.blocked_reason}/></details> :
            <div className="task-warning"><strong>阻断原因</strong><AgentMessage text={order.blocked_reason}/></div>)}
          <TaskContent detail={detail} order={order}/>
          {result && <div className="task-result">
            <h3>交付结果</h3>
            <AgentMessage text={result.summary}/>
            {result.changed_files.length ? <FileList paths={result.changed_files}/> : <small>本次没有文件改动</small>}
            {result.self_check_commands.length > 0 && <details className="task-fold">
              <summary><Terminal size={16} aria-hidden/>自测记录 <span>{result.self_check_commands.length} 条</span><ChevronDown size={15}/></summary>
              {result.self_check_commands.map((cmd, i) => (
                <pre key={i} className="code-block">
                  {`$ ${cmd.command}\n[exit=${cmd.exit_code} env=${cmd.environment}] ${cmd.stdout_excerpt || cmd.stderr_excerpt}`}
                </pre>
              ))}
            </details>}
          </div>}
        </article>;
      })}

      {!orders.length && activeMember?.fromBrief ? (
        <div className="bubble-row bubble-row--bot">
          <div className="bubble-author-row">
            <BotAvatar
              roleId={activeMember.roleId}
              instanceId={activeBotId}
              size={16}
            />
            <span>分工职责</span>
          </div>
          <div className="bubble bubble--bot">
            <AgentMessage text={activeMember.fromBrief.rationale} />
            {activeMember.fromBrief.write_scope.length > 0 ? (
              <div className="mono-xs">
                写入范围：{activeMember.fromBrief.write_scope.join(", ")}
              </div>
            ) : (
              <div className="mono-xs">写入范围：严格只读</div>
            )}
          </div>
        </div>
      ) : null}

      {detail.proposals
        .filter((p) => p.instance_id === activeBotId)
        .map((proposal, idx) => (
          <div key={idx} className="bubble-row bubble-row--bot">
            <div className="bubble-author-row">
              <span>方案草案 · 第 {proposal.round_number} 轮</span>
            </div>
            <div className="bubble bubble--bot">
              <AgentMessage text={proposal.design_summary} />
            </div>
          </div>
        ))}

      {Object.entries(detail.spec_reviews).flatMap(([version, reviews]) =>
        reviews
          .filter((r) => r.reviewer_instance_id === activeBotId)
          .flatMap((r) =>
            r.clause_feedbacks.map((fb, idx) => (
              <div
                key={`${version}-${fb.clause_id}-${idx}`}
                className="bubble-row bubble-row--bot"
              >
                <div className="bubble-author-row">
                  <span>
                    规格 v{version} 签核 · 条款 {fb.clause_id}
                  </span>
                  <span
                    className={
                      fb.decision === "approve"
                        ? "chip chip--ok"
                        : "chip chip--bad"
                    }
                  >
                    {fb.decision === "approve" ? "同意签核" : "提出异议"}
                  </span>
                </div>
                <div className="bubble bubble--bot">
                  <AgentMessage text={fb.basis_or_conflict} />
                  {fb.resolution_condition ? (
                    <div className="ask-card-subtitle">
                      <AgentMessage text={"解除条件：" + fb.resolution_condition} />
                    </div>
                  ) : null}
                </div>
              </div>
            ))
          )
      )}

      {detail.evidence
        .filter((e) => e.produced_by === activeBotId)
        .map((ev) => (
          <div key={ev.evidence_id} className="ask-card">
            <div className="ask-card-kicker">
              <span className="mono-xs">
                验证证据 · {shortHash(ev.snapshot_hash)}
              </span>
              <span
                className={
                  ev.stale || detail.candidate_changed || ev.snapshot_hash !== detail.view.current_snapshot
                    ? "chip"
                    : ev.passed
                    ? "chip chip--ok"
                    : "chip chip--bad"
                }
              >
                {ev.stale || detail.candidate_changed || ev.snapshot_hash !== detail.view.current_snapshot ? "旧快照已失效" : ev.passed ? "验证通过" : "验证失败"}
              </span>
            </div>
            <AgentMessage text={ev.summary}/>
            {ev.expected_vs_actual ? (
              <div className="ask-card-subtitle"><AgentMessage text={ev.expected_vs_actual}/></div>
            ) : null}
          </div>
        ))}
    </div>
  );
}
