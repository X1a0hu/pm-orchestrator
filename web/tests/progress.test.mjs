import assert from "node:assert/strict";
import test from "node:test";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { fileURLToPath } from "node:url";
import { createServer } from "vite";

const vite = await createServer({
  root: fileURLToPath(new URL("..", import.meta.url)),
  configFile: false,
  server: { middlewareMode: true, hmr: false, ws: false, watch: null },
  optimizeDeps: { noDiscovery: true },
});
const { duration, executionProgress, resumeLabel, verificationResume, verificationSetup } = await vite.ssrLoadModule("/src/utils/progress.ts");
const { ChatStage } = await vite.ssrLoadModule("/src/components/ChatStage.tsx");
const { AgentMessage } = await vite.ssrLoadModule("/src/components/AgentMessage.tsx");
const { activityLabel } = await vite.ssrLoadModule("/src/utils/format.ts");
const { sendDialog, getConcurrency, saveConcurrency } = await vite.ssrLoadModule("/src/api/client.ts");
const { taskText, taskPreview } = await vite.ssrLoadModule("/src/components/TaskContent.tsx");
const { activityLog } = await vite.ssrLoadModule("/src/utils/activity.ts");
await vite.close();

const event = (event_type, actor = "pm", payload = {}) => ({event_type, actor, payload});
const order = (order_id, status) => ({order_id, instance_id: order_id, role_id: order_id, status});

test("a new plan hides old work while direct dispatch and reviews are underway", () => {
  const events = [event("batch.started"), event("plan.confirmed"), event("plan.dispatching")];
  const detail = {events, view: {status: "planning", work_orders: [order("old", "accepted")]}};
  assert.equal(executionProgress(detail).stage, "拆分任务");
  assert.equal(executionProgress(detail).total, 0);
  events.push(event("team.replanning"));
  assert.match(executionProgress(detail).stage, /重新派工/);
  assert.equal(executionProgress(detail).total, 0);
  events.push(event("team.sandboxed"));
  assert.match(executionProgress(detail).stage, /沙盒/);
  events.push(event("spec.review_started", "ui"), event("spec.review_started", "qa"));
  assert.equal(executionProgress(detail).active.length, 2);
  events.push(event("spec.feedback", "qa"));
  assert.deepEqual(executionProgress(detail).active, ["界面设计师"]);
});

test("the server's current batch takes priority over older events, even when empty", () => {
  const detail = {
    current_order_ids: [], events: [event("batch.started", "pm", {previous_orders: []})],
    view: {status: "planning", work_orders: [order("old", "accepted"), order("qa", "in_progress")]},
  };
  assert.equal(executionProgress(detail).total, 0);
  detail.current_order_ids = ["qa"];
  assert.equal(executionProgress(detail).total, 1);
  assert.equal(executionProgress(detail).submitted, 0);
});

test("resuming retains batch progress and ignores newer follow-up discussion activity", () => {
  const start = event("project.resumed");
  const last = event("harness.activity", "qa", {lane: "execution", summary: "turn.progress"});
  const run = executionProgress({
    events: [event("plan.confirmed"), event("batch.started", "pm", {previous_orders: ["old"]}),
      start, event("work.started", "qa"), last, event("conversation.started"),
      event("harness.activity", "pm", {lane: "discussion"})],
    view: {status: "execution", work_orders: [order("old", "accepted"), order("ui", "awaiting_review"),
      order("docs", "blocked"), order("qa", "in_progress"), order("backend", "in_progress")]},
  });
  assert.equal(run.start, start);
  assert.equal(run.last, last);
  assert.deepEqual([run.total, run.submitted, run.blocked, run.active.length], [4, 1, 1, 2]);
});

function comparison() {
  const started = {...event("baseline.recheck_started", "pm", {
    source_run_id: "old", candidate_snapshot: "candidate", spec_version: 3,
  }), project_id: "p"};
  const qa = {...order("qa", "blocked"), project_id: "p", phase: "verification", spec_version: 3, base_snapshot: "candidate"};
  return {
    mode: "live", session_state: "active", workflow: {mode: "execute", plan: {}}, running: true, executing: true,
    current_order_ids: ["dev", "qa"], events: [event("project.resumed"), event("work.blocked"), started],
    view: {project_id: "p", current_spec_version: 3, current_snapshot: "candidate", status: "blocked", pending_approvals: [],
      work_orders: [order("history", "blocked"), order("dev", "awaiting_review"), qa]},
  };
}

function admitted() {
  const detail = comparison();
  detail.events.pop();
  Object.assign(detail.events.at(-1), {project_id: "p", seq: 12, created_at: "2026-01-01T00:00:00Z"});
  detail.view.work_orders[2].attempt_id = "interrupted";
  detail.verification_preparation = {order_id: "qa", attempt_id: "interrupted", snapshot: "candidate", spec_version: 3,
    after_seq: 12, created_at: "2026-01-01T02:00:00Z"};
  return detail;
}

test("an admitted resume starts at acknowledgement without reusing earlier activity or starting another worker", () => {
  const detail = admitted();
  const progress = executionProgress(detail);
  assert.equal(progress.stage, "正在准备验收");
  assert.equal(progress.start, detail.verification_preparation);
  assert.equal(progress.last, undefined);
  assert.deepEqual([progress.submitted, progress.blocked, progress.active, progress.verifying], [1, 0, [], false]);
  assert.equal(detail.view.work_orders[2].status, "blocked");
  assert.equal(verificationResume({...detail, resume_available: true, verification_resume: {key: "stale"}}), null);
  detail.events.push({...comparison().events.at(-1), seq: 13});
  assert.equal(executionProgress(detail).stage, "正在复测改动前的基线");
});

test("follow-up messages and queue updates leave preparation intact until the next execution event", () => {
  const detail = admitted();
  let seq = detail.verification_preparation.after_seq;
  for (const item of [event("conversation.started"), event("consult.started", "qa"),
    event("harness.activity", "consult:qa", {lane: "discussion"}), event("queue.changed", "system")]) {
    detail.events.push({...item, seq: ++seq, project_id: "p"});
    const progress = executionProgress(detail);
    assert.equal(progress.stage, "正在准备验收");
    assert.equal(progress.start, detail.verification_preparation);
    assert.equal(progress.blocked, 0);
    assert.equal(progress.last, undefined);
  }
  for (const change of [event("project.error", "system", {lane: "discussion"}), event("work.blocked", "consult:qa"),
    event("harness.activity", "qa", {lane: "execution"}), event("approval.requested"), event("unknown")]) {
    const events = [...detail.events, {...change, seq: seq + 1, project_id: "p"}];
    assert.equal(executionProgress({...detail, events}).blocked, 1);
  }
});

test("a mismatched, expired or completed acknowledgement cannot mask an actual problem", () => {
  for (const change of [
    d => {d.executing = false;}, d => {d.candidate_changed = true;}, d => {d.view.pending_approvals = [{}];},
    d => {d.events.at(-1).project_id = "other";}, d => {d.events = [];}, d => {d.view.work_orders[1].status = "blocked";},
    d => {d.view.work_orders[2].project_id = "other";}, d => {d.view.current_snapshot = "drifted";},
    d => {d.events.push({...event("project.error", "system"), seq: 13, project_id: "p"});},
    ...[{order_id: "history"}, {attempt_id: "another"}, {spec_version: 4}, {snapshot: "other"}, {after_seq: 11}, {created_at: "invalid"}]
      .map(fields => d => Object.assign(d.verification_preparation, fields)),
  ]) {
    const detail = admitted();
    change(detail);
    assert.equal(verificationSetup(detail), null);
    assert.ok(executionProgress(detail).blocked > 0);
  }
});

test("streamed QA starts bridge a slow detail refresh only for the current candidate and new attempt", () => {
  const detail = admitted();
  const frame = (seq, type, actor, payload) => ({...event(type, actor, payload), project_id: "p", seq});
  const resume = frame(13, "project.resumed", "pm", {phase: "verification", order_ids: ["qa"], snapshot: "candidate"});
  const ids = {order_id: "qa", attempt_id: "new"};
  const start = frame(14, "work.started", "qa", {...ids, version: 3, snapshot: "candidate"});
  const routed = frame(15, "work.routed", "qa", ids);
  const command = frame(16, "qa.regression", "qa", {...ids, snapshot: "candidate"});
  const check = (...frames) => executionProgress({...detail, events: [...detail.events, ...frames]});
  for (const frames of [[resume], [resume, start], [resume, start, routed, command],
    [resume, start, routed, command, frame(17, "harness.activity", "qa", {})]]) {
    const progress = check(...frames);
    assert.equal(progress.start, resume);
    assert.equal(progress.stage, "正在同步验收进度");
    assert.deepEqual([progress.blocked, progress.verifying, progress.active], [0, false, []]);
  }
  for (const type of ["work.blocked", "project.error", "project.stopped", "approval.requested", "project.reviewed", "unknown"]) {
    assert.equal(check(resume, start, frame(15, type, "qa", ids)).blocked, 1);
  }
  for (const patch of [{phase: "rework"}, {order_ids: ["other"]}, {order_ids: ["qa", "other"]}, {snapshot: "old"}]) {
    assert.equal(check({...resume, payload: {...resume.payload, ...patch}}, start).blocked, 1);
  }
  for (const patch of [{version: 2}, {order_id: "other"}, {snapshot: "old"}, {attempt_id: "interrupted"}]) {
    assert.equal(check(resume, {...start, payload: {...start.payload, ...patch}}).blocked, 1);
  }
  for (const frames of [[resume, routed], [{...resume, actor: "qa"}], [resume, {...start, project_id: "other"}],
    [resume, start, {...routed, payload: {...ids, attempt_id: "other"}}]]) assert.equal(check(...frames).blocked, 1);
});

test("only a matching baseline result can bridge the final eligibility check before QA", () => {
  for (const type of ["baseline.completed", "baseline.recheck_skipped"]) {
    const detail = comparison();
    const result = {...detail.events.at(-1), event_type: type};
    detail.events.push(result);
    assert.equal(executionProgress(detail).stage, "正在准备验收");
    assert.equal(executionProgress(detail).blocked, 0);
    result.payload = {...result.payload, candidate_snapshot: "other"};
    assert.equal(executionProgress(detail).blocked, 1);
  }
});

test("a live baseline comparison starts a new timer and retains the old QA block only as history", () => {
  const detail = comparison();
  const started = detail.events.at(-1);
  detail.events.push(...[event("queue.changed"), event("conversation.started"), event("harness.activity", "pm", {lane: "discussion"})]
    .map(item => ({...item, project_id: "p"})));
  assert.equal(verificationSetup(detail).qa, detail.view.work_orders[2]);
  const progress = executionProgress(detail);
  assert.equal(progress.start, started);
  assert.equal(progress.stage, "正在复测改动前的基线");
  assert.deepEqual([progress.total, progress.submitted, progress.blocked], [2, 1, 0]);
  assert.equal(detail.view.work_orders[2].status, "blocked");
  assert.equal(verificationResume({...detail, resume_available: true, verification_resume: {key: "stale"}}), null);
});

test("a stale or mismatched baseline start never obscures an active block", () => {
  for (const change of [
    d => {d.executing = false;}, d => {d.candidate_changed = true;}, d => {d.view.pending_approvals = [{}];},
    d => {d.view.status = "stopped";}, d => {d.events.at(-1).project_id = "other";}, d => {d.events.at(-1).actor = "dev";},
    d => {delete d.events.at(-1).payload.source_run_id;}, d => {d.events.at(-1).payload.spec_version = 2;},
    d => {d.events.at(-1).payload.candidate_snapshot = "old";}, d => {d.current_order_ids = ["history", "dev"];},
    d => {d.view.work_orders[1].status = "blocked";}, d => {d.view.work_orders[1].status = "in_progress";},
    ...[{phase: "execution"}, {role_id: "ui"}, {base_snapshot: "old"}, {project_id: "other"}, {spec_version: 2}]
      .map(fields => d => Object.assign(d.view.work_orders[2], fields)),
    ...["baseline.completed", "baseline.recheck_skipped", "work.blocked", "project.stopped", "project.resumed"]
      .map(type => d => d.events.push(event(type))),
  ]) {
    const detail = comparison();
    change(detail);
    assert.equal(verificationSetup(detail), null);
    const progress = executionProgress(detail);
    assert.notEqual(progress.stage, "正在复测改动前的基线");
    assert.ok(progress.blocked >= 1);
  }
});

test("only the current independent QA attempt can be shown as regenerating a report", () => {
  const detail = comparison();
  detail.view.status = "execution";
  Object.assign(detail.view.work_orders[2], {status: "in_progress", attempt_id: "active"});
  const retry = {...event("qa.report_retry", "qa", {order_id: "qa", attempt_id: "active", snapshot: "candidate"}), project_id: "p"};
  detail.events.push(event("project.resumed"), event("work.started", "qa"), retry, event("harness.activity", "qa"));
  const progress = executionProgress(detail);
  assert.ok(progress.verifying && progress.resubmitting);
  assert.equal(progress.stage, "正在重新生成验收报告");
  for (const patch of [{actor: "dev"}, {project_id: "other"}, ...[{order_id: "history"}, {attempt_id: "old"}, {snapshot: "old"}]
    .map(values => ({payload: {...retry.payload, ...values}}))]) {
    const events = detail.events.map(e => e === retry ? {...retry, ...patch} : e);
    assert.equal(executionProgress({...detail, events}).stage, "独立验证");
  }
  for (const fields of [{base_snapshot: "old"}, {project_id: "other"}, {spec_version: 1}]) {
    const work_orders = detail.view.work_orders.map(o => o.role_id === "qa" ? {...o, ...fields} : o);
    const mismatch = executionProgress({...detail, view: {...detail.view, work_orders}});
    assert.equal(mismatch.verifying, false);
    assert.equal(mismatch.resubmitting, false);
  }
  const empty = structuredClone(detail);
  empty.view.current_snapshot = empty.view.work_orders[2].base_snapshot = empty.events.at(-2).payload.snapshot = "";
  assert.equal(executionProgress(empty).resubmitting, false);
  detail.answer_orders = [{status: "in_progress", instance_id: "qa", answer_for: "qa"}];
  assert.equal(executionProgress(detail).verifying, false);
  assert.equal(executionProgress(detail).resubmitting, false);
});

test("timeout labels distinguish idle from total limits and timers support long runs", () => {
  const label = timeout_kind => activityLabel(event("harness.activity", "pm", {summary: "turn.timeout", timeout_kind}));
  assert.match(label("idle"), /无响应/);
  assert.match(label("total"), /时限/);
  assert.equal(duration(-1), "00:00");
  assert.equal(duration(3661000), "1:01:01");
});

test("resume uses the dedicated endpoint and never posts a plan or new turn", async t => {
  const fetch = t.mock.method(globalThis, "fetch", async () => Response.json({executing: true}));
  const detail = await sendDialog("example", {resume: true});
  assert.equal(detail.executing, true);
  assert.equal(fetch.mock.callCount(), 1);
  const [url, options] = fetch.mock.calls[0].arguments;
  assert.equal(url, "/api/projects/example/resume");
  assert.equal(options.method, "POST");
  assert.deepEqual(JSON.parse(options.body), {sync: false});
});

test("resume distinguishes technical review, interrupted planning and unfinished orders", () => {
  const detail = {
    events: [event("plan.confirmed")], specs: [{status: "reviewing"}],
    view: {work_orders: [order("old", "accepted")]},
  };
  assert.equal(resumeLabel(detail), "规划");
  detail.events.push(event("plan.dispatch_interrupted"), event("project.error"), event("conversation.completed"));
  assert.equal(resumeLabel(detail), "派工");
  detail.events.push(event("team.selected"));
  assert.equal(resumeLabel(detail), "规划");
  detail.specs.push({status: "blocked"});
  assert.equal(resumeLabel(detail), "评审");
  detail.events.push(event("project.resumed", "pm", {phase: "review"}));
  assert.equal(executionProgress(detail).stage, "继续评审");
  detail.events.push(event("spec.resolving"));
  assert.match(executionProgress(detail).stage, /异议/);
  detail.events.push(event("spec.resolved"));
  assert.match(executionProgress(detail).stage, /已修订/);
  detail.events.push(event("batch.started", "pm", {previous_orders: ["old"]}));
  detail.view.work_orders.push(order("new", "pending"));
  assert.equal(resumeLabel(detail), "施工");
  detail.view.work_orders.pop();
  detail.specs.push({status: "locked"});
  assert.equal(resumeLabel(detail), "施工");
});

test("agent messages format GFM without executing HTML, loading images or linking unsafe URLs", () => {
  const text = [
    "**评审**", "", "- `blocked`", "", "| 条款 | 结果 |", "|---|---|", "| S-07 | 复审 |",
    "", "```js", "x < 2", "```", "", "![说明](https://tracker.test/x)", "",
    "[链接](javascript:alert(1))", "[文档](https://example.org/docs)", "",
    "<img src=x onerror=alert(1)>", "<script>alert(1)</script>",
  ].join("\n");
  const html = renderToStaticMarkup(createElement(AgentMessage, {text}));
  assert.match(html, /<strong>评审<\/strong>/);
  assert.match(html, /<li><code>blocked<\/code>/);
  assert.match(html, /<table>.*<td>S-07<\/td>/s);
  assert.match(html, /x &lt; 2/);
  assert.match(html, /rel="noopener noreferrer"/);
  assert.doesNotMatch(html, /<img|<script|javascript:|tracker.test|onerror/);
});

test("concurrency saves limits without forwarding live counts", async t => {
  const settings = {global_limit: 8, codex: 6, antigravity: 2, custom_api: 4, adaptive: true};
  const fetch = t.mock.method(globalThis, "fetch", async () => Response.json({settings, status: {}}));
  const initial = await getConcurrency();
  const updated = {...initial.settings, global_limit: 12, adaptive: false};
  await saveConcurrency(updated);
  const [read, write] = fetch.mock.calls.map(c => c.arguments);
  assert.equal(read[0], "/api/concurrency");
  assert.equal(read[1].cache, "no-store");
  assert.equal(write[0], "/api/concurrency");
  assert.equal(write[1].method, "PUT");
  assert.deepEqual(JSON.parse(write[1].body), updated);
});

test("current QA work reports independent verification and excludes earlier implementations", () => {
  const history = order("old", "in_progress");
  const qa = {...order("qa", "in_progress"), phase: "verification"};
  const run = executionProgress({
    events: [event("plan.confirmed"), event("work.started", "qa")],
    current_order_ids: ["qa"], view: {work_orders: [history, qa]},
  });
  assert.equal(run.total, 1);
  assert.equal(run.stage, "独立验证");
});

test("new live sessions use three steps and retain explicit approval, demos keep five", () => {
  const detail = {
    harness_config: {default_backend: "custom_api", role_bindings: {}},
    view: {status: "execution", pending_approvals: [], work_orders: []},
    messages: [], events: [], current_step: 4, workflow: {mode: "execute"},
  };
  const render = mode => renderToStaticMarkup(createElement(ChatStage, {
    detail: {...detail, mode}, roles: [], activeBotId: "pm", engines: null, config: null,
  }));
  const live = render("live");
  assert.equal(live.match(/<li /g).length, 3);
  assert.match(live, /准备.*aria-current="step".*执行.*验收/s);
  assert.equal(render("demo").match(/<li /g).length, 5);
  detail.view.status = "plan";
  detail.workflow = {mode: "plan", plan: {revision: 1, token: "p", snapshot: "hash", write_scope: ["app"]}};
  assert.match(render("live"), /允许写入.*app.*确认并开工/s);
});

test("only the queue head can pause or resume, and stale snapshots cannot enable a manual send", () => {
  const detail = {
    mode: "live", session_state: "active", harness_config: {default_backend: "custom_api", role_bindings: {}},
    view: {status: "chat", pending_approvals: [], work_orders: []}, messages: [], events: [], current_step: 1,
    workflow: {mode: "chat"}, pending_turns: ["a", "b"].map(k => ({queued_id: k.repeat(16), text: k, mode: "chat"})),
  };
  const render = fields => renderToStaticMarkup(createElement(ChatStage, {
    detail: {...detail, ...fields}, activeBotId: "pm", engines: null, config: null,
  }));
  const active = render({discussing: true});
  assert.match(active, /停止回复并暂停排队，保留待发消息/);
  assert.equal(active.match(/暂停排队<\/button>/g).length, 1);
  assert.equal(active.match(/取消排队/g).length, 2);
  for (const item of detail.pending_turns) item.paused = true;
  assert.equal(render({}).match(/继续发送/g).length, 1);
  assert.doesNotMatch(render({}), /disabled="">继续发送/);
  for (const fields of [{queueSyncing: true}, {discussing: true}, {workspace_busy: true}, {session_state: "archived"}]) {
    assert.match(render(fields), /disabled="">继续发送/);
  }
});

test("without an engine the home composer offers setup and keeps demo launches explicit", () => {
  const html = renderToStaticMarkup(createElement(ChatStage, {
    detail: null, roles: [], activeBotId: "pm", engines: {harnesses: []},
    config: {llm: {configured: false}, demo_scenarios: [{id: "button", title: "按钮文案"}]},
  }));
  assert.match(html, /按钮文案.*离线演练.*配置引擎/s);
  assert.doesNotMatch(html, /class="send-circle-btn"/);
});

test("manual repair posts the exact review, candidate, selected orders and new budget", async t => {
  const fetch = t.mock.method(globalThis, "fetch", async () => Response.json({executing: true}));
  const extra_rework = {review_id: "review", snapshot_hash: "v1", order_ids: ["one"], attempts: 3, note: "复现"};
  await sendDialog("p", {resume:true, extra_rework});
  const [url, req] = fetch.mock.calls[0].arguments;
  assert.equal(url, "/api/projects/p/resume");
  assert.deepEqual(JSON.parse(req.body), {sync:false, extra_rework});
  await sendDialog("p", {plan:{revision:1}, rework_limit:6});
  assert.equal(fetch.mock.calls[1].arguments[0], "/api/projects/p/execute");
  assert.equal(JSON.parse(fetch.mock.calls[1].arguments[1].body).rework_limit,6);
});

const assignment = {role_id: "implementer", instance_id: "implementer-rag", rationale: "统一检索链路",
  deliverable_owner_for: Array.from({length: 12}, (_, i) => "AC-" + String(i + 1).padStart(2, "0"))};
const planBody = ["## 目标", "提高检索质量", "", "## 实施方案", "1. **统一分节**，保留来源", "2. 优化 `search`", "",
  "![安全说明](https://tracker.test/)", "<script>alert(1)<\/script>"].join("\n");
function memberDetail() {
  const item = {...assignment, order_id: "one", spec_version: 3, status: "in_progress", criteria_ids: assignment.deliverable_owner_for,
    goal: [assignment.rationale, ...assignment.deliverable_owner_for, planBody].join("\n"), write_scope: ["src/rag.py", "tests", "README.md"]};
  return {
    mode: "live", workflow: {mode: "execute"}, harness_config: {default_backend: "custom_api", role_bindings: {}},
    running: true, executing: true, current_step: 4, current_order_ids: [item.order_id], brief: {selected_members: [assignment]},
    specs: [{version: 3, clauses: [{owner_instance_id: item.instance_id, details: planBody}],
      acceptance_criteria: item.criteria_ids.map(id => ({id, description: "核对结果 " + id}))}],
    view: {project_id: "p", status: "execution", work_orders: [item], pending_approvals: []},
    events: [], messages: [], evidence: [], proposals: [], spec_reviews: {}, deliverables: [],
  };
}

test("member thread formats the assigned plan and keeps IDs and scope in separate disclosures", () => {
  const detail = memberDetail();
  const html = renderToStaticMarkup(createElement(ChatStage, {detail, activeBotId: assignment.instance_id, engines: null, config: null}));
  const [body, ...folds] = html.split('<details class="task-fold">');
  assert.equal(folds.length, 2);
  assert.match(body, /<h2>目标<\/h2>.*<p>提高检索质量<\/p>.*<ol>.*<strong>统一分节<\/strong>.*<code>search<\/code>/s);
  assert.doesNotMatch(body, /AC-01|统一检索链路|## |\*\*|<script|tracker.test/);
  assert.match(folds[0], /验收明细.*12 项.*核对结果 AC-12/s);
  assert.match(folds[1], /分工与文件范围.*3 个路径.*统一检索链路.*src\/rag.py/s);
  assert.doesNotMatch(html, /composer-dock|<textarea/);
  assert.match(html, /aria-label="回到 PM 对话"/);
});

test("assignment parsing preserves feedback and references inside the actual plan", () => {
  const detail = memberDetail();
  const item = detail.view.work_orders[0];
  assert.equal(taskPreview(detail, item), "提高检索质量");
  item.goal = "请补充验证\n" + item.goal;
  assert.equal(taskText(detail, item), "请补充验证\n\n" + planBody);
  item.goal = "## 原文\n\n~~~\nAC-01\n统一检索链路\n~~~";
  assert.equal(taskText(detail, item), item.goal);
});

test("milestones group repeated tool events, retain parallel discussion and omit raw model output", () => {
  const detail = memberDetail();
  const actor = assignment.instance_id;
  const tool = summary => event("harness.activity", actor, {summary, tool_name: "file_change", text: "private"});
  detail.events = [event("conversation.started"), event("conversation.read", "pm", {path: "old"}),
    event("plan.confirmed"), event("work.started", actor), tool("item.started"), tool("item.completed"),
    tool("item.started"), tool("item.completed"), event("conversation.started", "pm", {follow_up: true}),
    event("conversation.completed"), event("delivery.progress", "system", {stage: "tests"})];
  const log = activityLog(detail);
  assert.equal(log.edits, 2);
  assert.equal(log.toolCalls, 2);
  assert.equal(log.reads, 0);
  assert.equal(log.records.find(entry => entry.text.includes("修改文件")).count, 2);
  assert.doesNotMatch(JSON.stringify(log.records), /private|old/);
  assert.match(log.records.at(-1).text, /运行测试/);
  assert.doesNotMatch(JSON.stringify(activityLog(detail, actor).records), /追问|运行测试/);
});

test("a new automatic plan cannot present a previous release as current progress", () => {
  const detail = memberDetail();
  detail.view.status = "plan";
  detail.workflow.mode = "plan";
  detail.auto_delivery_enabled = true;
  detail.delivery = {status: "completed", stage: "completed", summary: "旧版本已部署"};
  detail.events = [{...event("conversation.started", "pm", {mode: "plan"}), created_at: new Date().toISOString()}];
  const html = renderToStaticMarkup(createElement(ChatStage, {detail, activeBotId: "pm", engines: null, config: null}));
  assert.match(html, /正在规划.*PM 实时进度.*PM 正在分析需求/s);
  assert.doesNotMatch(html, /旧版本已部署|已完成交付|等待审校/);
});

test("completed delivery is shown once with the original review available, failures remain visible", () => {
  const detail = memberDetail();
  const review = "改进检索。" + "这是成员的本地验证情况。".repeat(20);
  detail.running = detail.executing = false;
  detail.view.status = "completed";
  detail.view.latest_review = {summary: review};
  detail.view.work_orders[0].status = "accepted";
  detail.deliverables = [{order_id: "one", summary: review, changed_files: ["src/rag.py"]}];
  detail.auto_delivery_enabled = true;
  detail.delivery = {status: "completed", stage: "completed", summary: "已发布并推送当前版本"};
  const msg = {actor: "system", role: "system", kind: "status", message_id: "notice", metadata: {}, created_at: new Date().toISOString()};
  detail.messages = [{...msg, actor: "pm", role: "pm", kind: "review_summary", message_id: "review", content: review,
    metadata: {lightweight: true, code_accepted: true}}, {...msg, content: detail.delivery.summary}];
  const render = () => renderToStaticMarkup(createElement(ChatStage, {detail, activeBotId: "pm", engines: null, config: null}));
  const html = render();
  assert.equal(html.split(detail.delivery.summary).length, 2);
  assert.match(html, /变更 1 个文件.*改进检索。.*完整执行记录.*本地验证情况/s);
  detail.messages[0].metadata.code_accepted = false;
  assert.doesNotMatch(render(), /完整执行记录/);
});
