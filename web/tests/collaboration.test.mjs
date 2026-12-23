import assert from "node:assert/strict";
import test from "node:test";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { fileURLToPath } from "node:url";
import { runnerImport } from "vite";

const load = async file => (await runnerImport(fileURLToPath(new URL(file, import.meta.url)), {configFile: false})).module;
const { collaboration } = await load("../src/utils/collaboration.ts");
const { executionProgress } = await load("../src/utils/progress.ts");
const { CollaborationBoard } = await load("../src/components/CollaborationBoard.tsx");

const order = (order_id, instance_id, status, dependencies = []) => ({
  order_id, instance_id, status, role_id: instance_id === "qa" ? "qa" : "implementer", dependencies,
});
const event = (event_type, actor, payload = {}) => ({event_type, actor, payload});
const session = (events, orders = []) => ({
  view: {project_id: "active", work_orders: orders, pending_approvals: [], status: "execution"},
  events: events.map((e, i) => ({...e, seq: i+1, created_at: "2026-12-01T00:00:00Z"})),
  proposals: [], deliverables: [], spec_reviews: {}, approval_requests: [],
  current_order_ids: orders.map(o => o.order_id),
});

test("routes help between actual instances and keeps current dependencies separate from events", () => {
  const detail = session([
    event("work.created", "frontend", {order_id:"f", goal:"页面"}),
    event("help.requested", "frontend", {request_id:"h", dependency:"需要接口"}),
    event("help.routed", "frontend", {request_id:"h", target_instance_id:"backend"}),
    event("work.blocked", "backend", {reason:"旧阻塞"}),
    event("work.reverify", "qa"),
  ], [
    order("old", "backend", "blocked"), order("f", "frontend", "pending", ["b"]),
    order("b", "backend", "in_progress"), order("q", "qa", "pending", ["b", "f"]),
  ]);
  detail.current_order_ids = ["f","b","q"];
  const data = collaboration(detail);
  assert.equal(data.blocked.length, 0);
  assert.equal(data.waiting.length, 2);
  assert.equal(data.name("frontend"), "前端开发");
  assert.equal(data.name("backend"), "后端开发");
  assert.deepEqual(data.interactions.map(r => [r.from, r.to]), [
    ["pm", "qa"], ["backend", "pm"], ["frontend", "backend"], ["frontend", "pm"], ["pm", "frontend"],
  ]);
  assert.match(data.records[2].body, /经 PM.*\n需要接口/);
  detail.view.work_orders[2].status = "awaiting_review";
  const after = collaboration(detail);
  assert.equal(after.done.size, 1);
  assert.deepEqual(after.waiting.map(w => w.order.instance_id), ["qa"]);
  assert.equal(after.interactions.length, 5);
});

test("matches legacy concurrent help routes by source order and respects request IDs on new routes", () => {
  const {records} = collaboration(session([
    event("help.requested", "frontend", {order_id:"f", dependency:"接口规范", request_id:"a"}),
    event("help.requested", "backend", {order_id:"b", dependency:"需要验证", request_id:"b"}),
    event("help.routed", "frontend", {order_id:"f", target_instance_id:"backend"}),
    event("help.routed", "backend", {order_id:"b", target_instance_id:"qa", request_id:"c"}),
    event("help.routed", "frontend", {order_id:"f", target_instance_id:"qa", review:true}),
  ]));
  assert.match(records[2].body, /接口规范/);
  assert.doesNotMatch(records[1].body, /需要验证/);
  assert.doesNotMatch(records[0].body, /接口规范/);
});

test("consultants are distinct from execution instances, and tools and private fields stay out of the feed", () => {
  const detail = session([
    event("consult.started", "qa", {memory:"private"}),
    ...Array(3000).fill(event("harness.activity", "consult:qa", {summary:"private"})),
    event("consult.completed", "consult:qa", {excerpt:"建议", memory:"private"}),
    event("consult.started", "ui", {excerpt_omitted:"attachments"}),
    event("consult.failed", "ui", {error:"private"}),
    event("work.created", "qa", {goal:"核验"}),
    event("approval.requested", "qa", {approval_id:"a", operation:"发布"}),
    event("approval.decided", "admin", {approval_id:"a", approved:false}),
  ]);
  const {records, interactions, roles} = collaboration(detail);
  assert.equal(records.length, 7);
  assert.equal(interactions.length, 5);
  assert.equal(roles.size, 4);
  assert.deepEqual([records[0].from,records[0].to], ["human","qa"]);
  assert.equal(records[5].from, "consult:qa");
  assert.equal(records[5].body, "建议");
  assert.match(records.at(-1).body, /没有保存正文/);
  assert.match(records[4].body, /附件/);
  assert.doesNotMatch(JSON.stringify(records), /private/);
});

test("the board distinguishes named consultations from PM invitations, including legacy turns", () => {
  const {interactions} = collaboration(session([
    event("conversation.consulting", "pm", {requested_by: "user"}),
    event("consult.started", "ui"), event("consult.started", "qa"),
    event("conversation.started", "pm"), event("consult.started", "ui"),
    event("conversation.consulting", "pm", {requested_by: "pm"}), event("consult.started", "qa"),
  ]));
  assert.deepEqual(interactions.map(r => [r.from, r.to, r.action]), [
    ["pm", "consult:qa", "发起咨询"], ["pm", "consult:ui", "发起咨询"],
    ["pm", "consult:qa", "转交点名问题"], ["pm", "consult:ui", "转交点名问题"],
  ]);
});

test("matches proposals, versioned reviews and retry deliveries once, without inventing legacy timestamps", () => {
  const detail = session([
    event("proposal.submitted","qa",{iteration:2,round:1}),
    event("spec.review_started","qa",{version:3,round:1,clauses:["b"]}),
    event("spec.feedback","qa",{version:3}),
    event("work.finished","qa",{order_id:"q",snapshot:"s",status:"awaiting_review"}),
    event("work.finished","qa",{order_id:"q",snapshot:"s",status:"awaiting_review"}),
    event("project.reviewed","pm",{verdict:"accepted",code_accepted:true}),
  ]);
  detail.spec_reviews["3"] = [{reviewer_instance_id:"qa",clause_feedbacks:[
    {clause_id:"a", decision:"approve",basis_or_conflict:"沿用"},
    {clause_id:"b", decision:"object",basis_or_conflict:"缺少数据",resolution_condition:"补齐样例"},
  ]}];
  detail.proposals = [1,2].map(iteration => ({
    iteration, instance_id:"qa", role_id:"qa", round_number:1, design_summary:"第"+iteration+"版",
  }));
  detail.deliverables = [{order_id:"q", instance_id:"qa", result_snapshot:"s", summary:"最终结果", unresolved_issues:[]}];
  const {records, interactions} = collaboration(detail);
  assert.equal(records.length, 7);
  assert.equal(interactions.length, 6);
  assert.equal(records[1].body, "最终结果");
  assert.doesNotMatch(records[2].body, /最终结果/);
  assert.equal(records[3].issue, true);
  assert.match(records[3].body, /缺少数据\n补齐样例/);
  assert.doesNotMatch(records[3].body, /沿用/);
  assert.equal(records[5].body, "第2版");
  assert.equal(records[6].body, "第1版");
  assert.equal(records[6].time, undefined);
});

test("the board renders a scoped session selector, accessible routes, pending status and empty states", () => {
  const render = detail => renderToStaticMarkup(createElement(CollaborationBoard, {
    detail, connected:true, projects:[
      {project_id:"active",title:"当前需求",session_state:"active",workspace_path:"/demo"},
      {project_id:"hidden",title:"已归档会话",session_state:"archived"},
    ],
  }));
  assert.match(render(null), /新建会话/);
  assert.match(render(session([])), /当前会话还没有协作记录/);
  const detail = session([event("work.created","qa",{goal:"检查 <script> 标签"})]);
  detail.view.pending_approvals = [{approval_id:"a"}];
  const html = render(detail);
  assert.match(html, /实时同步/);
  assert.match(html, /处理审批/);
  assert.match(html, /查看测试工程师，PM发出 1 次，收到 0 次/);
  assert.match(html, /&lt;script&gt;/);
  assert.doesNotMatch(html, /已归档会话/);
});

test("manual rework appears only on eligible idle orders and never on an outdated review", async () => {
  const { ReworkCard } = await load("../src/components/ReworkCard.tsx");
  const detail = session([], [{...order("f","frontend","blocked"), rework_count:2, max_reworks:5}]);
  Object.assign(detail.view,{status:"blocked", current_snapshot:"v1", latest_review:{
    review_id:"r", verdict:"changes_requested", snapshot_hash:"v1",
    rework_instructions:[{order_id:"f",reason:"缺少空状态"}],
  }});
  const render=()=>renderToStaticMarkup(createElement(ReworkCard,{detail}));
  assert.equal(render(),"");
  detail.extra_rework_order_ids=["f"];
  assert.match(render(),/追加返工.*连续两轮无进展.*缺少空状态.*确认追加并复验/s);
  detail.running=true;
  assert.equal(render(),"");
  detail.running=false;
  detail.view.current_snapshot="v2";
  assert.equal(render(),"");
});

test("same-snapshot handoffs preserve both attempts, routes and evidence", () => {
  const detail = session([
    event("help.requested", "frontend", {order_id: "f", request_id: "a", dependency: "问题一"}),
    event("help.requested", "frontend", {order_id: "f", request_id: "b", dependency: "问题二"}),
    event("help.routed", "frontend", {order_id: "f", request_id: "a", target_instance_id: "backend"}),
    event("help.routed", "frontend", {order_id: "f", request_id: "b", target_instance_id: "backend"}),
    event("work.finished", "frontend", {order_id: "f", snapshot: "s", attempt_id: "A1"}),
    event("help.received", "backend", {order_id: "f", request_id: "a", source_instance_id: "frontend"}),
    event("help.replied", "backend", {order_id: "f", request_id: "a", source_instance_id: "frontend",
      answer: "答复一", evidence_ids: ["ev-1"]}),
    event("help.resolved", "frontend", {order_id: "f", request_id: "a", target_instance_id: "backend",
      consumed_by_attempt_id: "A2"}),
    event("work.finished", "frontend", {order_id: "f", snapshot: "s", attempt_id: "A2"}),
  ]);
  detail.deliverables = ["A1", "A2"].map(attempt_id => ({order_id: "f", instance_id: "frontend",
    attempt_id, result_snapshot: "s", summary: "交付" + attempt_id, unresolved_issues: []}));
  const {records} = collaboration(detail);
  assert.deepEqual(records.filter(r => r.group === "交付").map(r => r.body), ["交付A2", "交付A1"]);
  assert.deepEqual(records.filter(r => r.action === "转交支援").map(r => r.body.split("\n").at(-1)), ["问题二", "问题一"]);
  const answer = records.find(r => r.action === "已回复");
  assert.match(answer.body, /答复一.*ev-1/s);
  assert.deepEqual([answer.from, answer.to], ["backend", "frontend"]);
  assert.equal(records.filter(r => r.action === "已解决").length, 1);
});

test("PM-directed reopening and QA recheck stay traceable to the original question", () => {
  const detail = session([
    event("help.reopened", "pm", {order_id: "q", target_order_id: "b", request_id: "r-1",
      source_instance_id: "qa", target_instance_id: "backend", source_attempt_id: "try-1", reason: "等待返工"}),
    event("help.resolved", "qa", {order_id: "q", target_order_id: "b", request_id: "r-1",
      target_instance_id: "backend", consumed_by_attempt_id: "try-2", resolution: "qa_recheck"}),
  ]);
  const {records} = collaboration(detail);
  const opened = records.find(r => r.action === "重新安排求助");
  assert.deepEqual([opened.from, opened.to], ["pm", "backend"]);
  assert.match(opened.body, /qa.*等待返工/s);
  assert.match(opened.reference, /r-1.*try-1/);
  assert.match(records.find(r => r.action === "已解决").body, /补验证据/);
});

test("a submitted provider does not clear a waiting handoff and old batches stay out of the inbox", () => {
  const detail = session([], [order("f", "frontend", "pending", ["b"]), order("b", "backend", "awaiting_review")]);
  detail.answer_orders = [{...order("answer-1", "backend", "in_progress"), answer_for: "b"}];
  detail.executing = true;
  const progress = executionProgress(detail);
  assert.equal(progress.stage, "只读答疑");
  assert.deepEqual([progress.total, progress.submitted, progress.active], [2, 1, ["后端开发"]]);
  detail.help_exchanges = [{
    request: {request_id: "a", work_order_id: "f", from_instance_id: "frontend", blocks_current_order: true,
      discovered_dependency: "核对空状态"},
    status: "received", target_instance_id: "backend", target_order_id: "b", answer_order_id: "answer-1",
    evidence_ids: [], reason: "", answer: "",
  }, {request: {work_order_id: "old", discovered_dependency: "先前批次"}}];
  assert.equal(collaboration(detail).waiting.length, 1);
  const render = () => renderToStaticMarkup(createElement(CollaborationBoard, {detail, projects: [], connected: true}));
  assert.match(render(), /等待.*答复求助.*已收到.*核对空状态.*只读答疑单 answer-1/s);
  assert.doesNotMatch(render(), /先前批次/);
  Object.assign(detail.help_exchanges[0], {status: "replied", answer: "改用 <empty>", evidence_ids: ["ev-42"]});
  assert.equal(collaboration(detail).waiting.length, 0);
  assert.match(render(), /已回复.*改用 &lt;empty&gt;.*ev-42/s);
});
