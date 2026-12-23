import type { ProjectDetailResponse, ProjectEvent } from "../types/api";
import { memberLabel, roleLabel, statusLabel } from "./format";
import { ticketContext, ticketLabel } from "./workOrders";

export const groups = ["咨询", "方案", "评审", "派工", "求助", "交付", "返工", "审批", "决策"] as const;
type Group = (typeof groups)[number];

export interface Exchange {
  key: string;
  time?: string;
  from: string;
  to?: string;
  group: Group;
  action: string;
  body: string;
  reference: string;
  issue: boolean;
}

const text = (value: unknown) => typeof value === "string" ? value : "";
const list = (value: unknown) => Array.isArray(value) ? value.map(text).filter(Boolean) : [];
const lines = (...parts: (string | undefined)[]) => parts.filter(Boolean).join("\n");
const consultant = (id: string) => id.startsWith("consult:") ? id : "consult:" + id;

// The board and the member view expose the same public excerpts. Raw failures and
// model activity can contain private context and are never a fallback for a reply.
export function consultationText(event: ProjectEvent) {
  if (event.event_type === "consult.failed") {
    if (event.payload.reason === "rate_limit") return "服务商限流，请稍后再试。";
    if (event.payload.reason === "timeout") return "等待回复超时。";
    return "未收到有效建议。";
  }
  if (event.event_type !== "consult.started" && event.event_type !== "consult.completed") return "";
  if (event.payload.excerpt_omitted === "attachments") return "本轮含附件，未保存咨询摘录。";
  return text(event.payload.excerpt) || "这条记录没有保存正文。";
}

const proposalKey = (id: string, iteration: unknown, round: unknown) => JSON.stringify([id, iteration ?? 1, round ?? 1]);
const deliveryKey = (id: string, snapshot: unknown, attempt: unknown) => JSON.stringify([id, snapshot, text(attempt)]);
const questionKey = (id: string, request: unknown) => JSON.stringify([id, text(request)]);

// Actor is the subject of the event. For a dispatch or review request it is the recipient.
export function collaboration(detail: ProjectDetailResponse, tickets = ticketContext(detail)) {
  const roles = new Map([["pm", "pm"]]);
  for (const member of detail.brief?.selected_members ?? []) roles.set(member.instance_id, member.role_id);
  for (const order of detail.view.work_orders) roles.set(order.instance_id, order.role_id);
  for (const proposal of detail.proposals) roles.set(proposal.instance_id, proposal.role_id);
  const orders = new Map([...detail.view.work_orders, ...(detail.answer_orders ?? [])].map(order => [order.order_id, order]));
  const proposals = new Map(detail.proposals.map(p => [proposalKey(p.instance_id, p.iteration, p.round_number), p]));
  const deliveries = new Map(detail.deliverables.map(d => [deliveryKey(d.order_id, d.result_snapshot, d.attempt_id), d]));
  // Legacy sessions retained only the last submission on each snapshot.
  const lastFinish = new Map<string, number>();
  let lastReview = -1;
  for (const e of detail.events) {
    if (e.event_type === "work.finished") {
      lastFinish.set(deliveryKey(text(e.payload.order_id), e.payload.snapshot, e.payload.attempt_id), e.seq);
    }
    if (e.event_type === "project.reviewed") lastReview = e.seq;
  }
  const requests = new Map<string, string>();
  const lastRequest = new Map<string, string>();
  const approvals = new Map(detail.approval_requests.map(a => [a.approval_id, a.requested_by]));
  const reviewing = new Map<string, string[]>();
  const busy = new Map<string, string>();
  const records: Exchange[] = [];
  let userRequested = false;

  function add(event: ProjectEvent, from: string, to: string | undefined, group: Group,
    action: string, body: string, issue = false) {
    const p = event.payload;
    const reference = [text(p.order_id), text(p.target_order_id), text(p.answer_order_id), text(p.request_id),
      text(p.attempt_id), text(p.source_attempt_id), text(p.approval_id),
      p.version ? `规格 v${p.version}` : "", p.iteration ? `第 ${p.iteration} 次迭代` : ""].filter(Boolean).join(" · ");
    records.push({key: String(event.seq), time: event.created_at, from, to, group, action, body, issue, reference});
  }

  for (const e of detail.events) {
    if (e.event_type === "harness.activity") continue;
    const {actor, payload: p} = e;
    const orderId = text(p.order_id);
    const goal = orders.get(orderId)?.goal ?? "";
    switch (e.event_type) {
      case "conversation.started":
        userRequested = false;
        break;
      case "conversation.consulting":
        userRequested = p.requested_by === "user";
        break;
      case "consult.started":
      case "consult.completed":
      case "consult.failed": {
        const id = consultant(actor);
        roles.set(id, id.slice("consult:".length));
        const start = e.event_type === "consult.started";
        const failed = e.event_type === "consult.failed";
        if (start) busy.set(id, "咨询中");
        else busy.delete(id);
        const action = start ? (userRequested ? "转交点名问题" : "发起咨询") : failed ? "咨询失败" : "回复建议";
        add(e, start ? "pm" : id, start ? id : "pm", "咨询", action, consultationText(e), failed);
        break;
      }
      case "proposal.requested":
        busy.set(actor, "拟案中");
        add(e, "pm", actor, "方案", "征集方案", "请成员提交职责范围内的设计方案。");
        break;
      case "proposal.submitted": {
        busy.delete(actor);
        const key = proposalKey(actor, p.iteration, p.round);
        add(e, actor, "pm", "方案", "提交方案", proposals.get(key)?.design_summary ?? "已提交设计方案。");
        proposals.delete(key);
        break;
      }
      case "spec.review_started":
        busy.set(actor, "评审中");
        reviewing.set(actor, list(p.clauses));
        add(e, "pm", actor, "评审", "邀请评审", lines(`规格 v${p.version} · 第 ${p.round} 轮`, list(p.clauses).join("、")));
        break;
      case "spec.feedback": {
        busy.delete(actor);
        const asked = reviewing.get(actor);
        const review = detail.spec_reviews[String(p.version)]?.find(r => r.reviewer_instance_id === actor);
        const feedback = review?.clause_feedbacks.filter(f => !asked?.length || asked.includes(f.clause_id));
        const objections = Array.isArray(p.objections) ? p.objections : [];
        const issue = !!objections.length || !!feedback?.some(f => f.decision === "object");
        const body = feedback?.map(f => lines(`${f.clause_id} · ${f.decision === "approve" ? "同意" : "异议"}`,
          f.basis_or_conflict, f.resolution_condition)).join("\n\n") ||
          objections.map(f => lines(text(f?.basis_or_conflict), text(f?.resolution_condition))).join("\n");
        add(e, actor, "pm", "评审", issue ? "提出异议" : "评审反馈", body || `已反馈规格 v${p.version}。`, issue);
        reviewing.delete(actor);
        break;
      }
      case "spec.review_failed":
        busy.delete(actor);
        add(e, actor, "pm", "评审", "签核失败", "未收到有效签核。", true);
        break;
      case "spec.signature_reused":
        add(e, actor, undefined, "决策", "沿用签核", `沿用 v${p.from_version} 的签核 · ${list(p.clauses).join("、")}`);
        break;
      case "work.created":
        add(e, "pm", actor, "派工", orders.get(orderId)?.answer_for ? "只读答疑" : "派发工单", text(p.goal) || goal);
        break;
      case "work.finished": {
        lastRequest.delete(orderId);
        const key = deliveryKey(orderId, p.snapshot, p.attempt_id);
        const delivery = lastFinish.get(key) === e.seq ? deliveries.get(key) : undefined;
        add(e, actor, "pm", "交付", "提交结果", lines(delivery?.summary || statusLabel(text(p.status)),
          delivery?.unresolved_issues.join("\n")), p.status === "blocked");
        if (delivery) deliveries.delete(key);
        break;
      }
      case "work.blocked":
        add(e, actor, "pm", "交付", "报告阻塞", text(p.reason), true);
        break;
      case "work.rework":
      case "work.rework_limit":
        add(e, "pm", actor, "返工", e.event_type === "work.rework" ? "要求返工" : p.stalled ? "无进展暂停" : "返工达上限",
          list(p.changes).join("\n") || goal, true);
        break;
      case "work.reverify":
      case "work.recheck":
        add(e, "pm", actor, "返工", e.event_type === "work.reverify" ? "重新验证" : "补充核查", goal);
        break;
      case "project.resumed":
        if (p.phase === "verification") {
          for (const id of list(p.order_ids)) {
            const order = orders.get(id);
            if (order?.role_id === "qa") add(e, "pm", order.instance_id, "决策", "继续验收", "开发改动已保留，继续独立验收。");
          }
        }
        if (p.phase === "rework" && list(p.extra_rework_ids).length) {
          const members = list(p.extra_rework_ids).map(id => orders.get(id)?.instance_id ?? id);
          add(e, "pm", undefined, "决策", "追加返工", members.join("、") + " · 每单最多再修 " + (p.attempts || 1) + " 次");
        }
        if (p.phase === "qa_recheck") {
          for (const id of list(p.order_ids)) {
            const order = orders.get(id);
            if (order) add(e, "pm", order.instance_id, "返工", "授权补验", order.goal);
          }
        }
        break;
      case "help.requested":
        requests.set(questionKey(orderId, p.request_id), text(p.dependency));
        lastRequest.set(orderId, text(p.request_id));
        add(e, actor, "pm", "求助", p.blocking ? "请求解除阻塞" : "请求支援", text(p.dependency), !!p.blocking);
        break;
      case "help.routed": {
        const target = text(p.target_instance_id);
        // Older routes had only the source order. The coordinator resolves one
        // request per source at a time, including when several orders run in parallel.
        const key = questionKey(orderId, p.request_id ?? lastRequest.get(orderId));
        const reason = p.review ? undefined : requests.get(key);
        if (!p.review) requests.delete(key);
        lastRequest.delete(orderId);
        if (target) add(e, actor, target, "求助", p.verification ? "转交验证" : "转交支援",
          lines(p.review ? "PM 在评审中安排支援。" : "经 PM 协调转交。", reason));
        break;
      }
      case "help.reopened":
        add(e, "pm", text(p.target_instance_id), "求助", "重新安排求助",
          lines(text(p.source_instance_id) + " 的求助已纳入本轮返工。", text(p.reason)));
        break;
      case "help.received":
        add(e, actor, text(p.source_instance_id), "求助", "已收到", "问题已送达本轮工单，等待成员答复。");
        break;
      case "help.replied": {
        const evidence = list(p.evidence_ids);
        add(e, actor, text(p.source_instance_id), "求助", "已回复",
          lines(text(p.answer), evidence.length ? "证据编号 · " + evidence.join("、") : ""));
        break;
      }
      case "help.resolved":
        add(e, actor, text(p.target_instance_id), "求助", "已解决",
          p.resolution === "qa_recheck" ? "原 QA 已提交本轮补验证据，依赖问题已解决。" :
            p.consumed_by_attempt_id ? "求助方已收到答复并提交后续结果。" : "验证成员已提交对应的通过证据。");
        break;
      case "help.unresolved":
        requests.delete(questionKey(orderId, p.request_id ?? lastRequest.get(orderId)));
        lastRequest.delete(orderId);
        add(e, "pm", actor, "求助", "支援未解决", text(p.reason), true);
        break;
      case "approval.requested":
        approvals.set(text(p.approval_id), actor);
        add(e, actor, "human", "审批", "申请审批", text(p.operation));
        break;
      case "approval.decided":
        add(e, "human", approvals.get(text(p.approval_id)) ?? "pm", "审批", p.approved ? "批准" : "拒绝",
          text(p.reason), !p.approved);
        break;
      case "spec.blocked":
      case "team.blocked":
        add(e, "pm", undefined, "决策", "规划受阻", text(p.reason) || list(p.reasons).join("\n"), true);
        break;
      case "spec.resolved":
      case "spec.locked":
        add(e, "pm", undefined, "决策", e.event_type === "spec.locked" ? "锁定规格" : "修订条款",
          `规格 v${p.version} ${list(p.clauses).join("、")}`);
        break;
      case "project.reviewed": {
        const report = detail.view.latest_review;
        const summary = e.seq === lastReview && report?.snapshot_hash === p.snapshot && report?.verdict === p.verdict ? report?.summary : "";
        const verdict = p.verdict === "changes_requested" ? "要求修改" : statusLabel(text(p.verdict));
        add(e, "pm", undefined, "决策", "终审", lines(verdict, summary), p.verdict !== "accepted");
        break;
      }
    }
  }

  // Older sessions may contain saved artifacts without a corresponding timestamped event.
  records.reverse();
  for (const [key, p] of proposals) records.push({key: "p" + key, from: p.instance_id, to: "pm", group: "方案",
    action: "方案存档", body: p.design_summary, reference: `第 ${p.iteration ?? 1} 次迭代`, issue: false});
  for (const [key, d] of deliveries) records.push({key: "d" + key, from: d.instance_id, to: "pm", group: "交付",
    action: "交付存档", body: d.summary, reference: d.order_id, issue: false});

  for (const {from, to} of records) {
    for (const id of [from, to]) if (id && id !== "human" && !roles.has(id)) roles.set(id, id);
  }
  const labels = new Map([["human", "人工审批"], ["pm", "PM"]]);
  for (const [id, role] of roles) {
    if (id !== "pm") labels.set(id, id.startsWith("consult:") ? roleLabel(role) + " · 顾问" : memberLabel(role, id));
  }
  const unique = new Set<string>();
  for (const [id, label] of labels) {
    let suffix = 1;
    while (unique.has(labels.get(id)!)) labels.set(id, label + " " + ++suffix);
    unique.add(labels.get(id)!);
  }
  const name = (id: string) => labels.get(id) ?? id;
  const active = tickets.current;
  const activeIds = new Set(active.map(o => o.order_id));
  const help = (detail.help_exchanges ?? []).filter(x => activeIds.has(x.request.work_order_id));
  const pendingHelp = new Set(help.filter(x => x.request.blocks_current_order && !x.verification &&
    x.status !== "resolved" && x.status !== "replied").map(x => questionKey(x.request.work_order_id, x.target_order_id)));
  const done = new Set(active.filter(o => ["accepted", "awaiting_review"].includes(o.status)).map(o => o.order_id));
  const blocked = active.filter(o => tickets.status(o) === "blocked");
  const dependencies = active.filter(o => o.dependencies.length).map(order => ({
    order,
    upstream: order.dependencies.map(id => ({id: orders.get(id)?.instance_id ?? id, submitted: done.has(id),
      awaitingReply: pendingHelp.has(questionKey(order.order_id, id))})),
  }));
  const waiting = dependencies.filter(({order, upstream}) =>
    ["pending", "rework"].includes(order.status) && upstream.some(u => !u.submitted || u.awaitingReply));
  const state = new Map<string, string>();
  for (const [id, action] of busy) {
    if (id.startsWith("consult:") ? detail.discussing : detail.executing) state.set(id, action);
  }
  for (const order of active) state.set(order.instance_id, ticketLabel(tickets.status(order)));
  for (const {order} of waiting) state.set(order.instance_id, "等待依赖");
  if (detail.executing) for (const order of detail.answer_orders ?? []) {
    if (order.status === "in_progress" && order.answer_for && activeIds.has(order.answer_for)) {
      state.set(order.instance_id, "只读答疑中");
    }
  }
  const interactions = records.filter(r => r.to && r.group !== "审批");
  return {records, interactions, roles, name, state, active, done, blocked, dependencies, waiting, help,
    currentSnapshot: detail.latest_changeset?.result_snapshot ?? detail.view.current_snapshot};
}

export type BoardData = ReturnType<typeof collaboration>;
