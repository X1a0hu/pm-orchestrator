import assert from "node:assert/strict";
import test from "node:test";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { fileURLToPath } from "node:url";
import { createServer } from "vite";

const vite = await createServer({
  root: fileURLToPath(new URL("..", import.meta.url)),
  configFile: false,
  server: { middlewareMode: true, hmr: false, watch: null },
  optimizeDeps: { noDiscovery: true },
});
const { duration, executionProgress, resumeLabel } = await vite.ssrLoadModule("/src/utils/progress.ts");
const { ChatStage } = await vite.ssrLoadModule("/src/components/ChatStage.tsx");
const { AgentMessage } = await vite.ssrLoadModule("/src/components/AgentMessage.tsx");
const { activityLabel } = await vite.ssrLoadModule("/src/utils/format.ts");
const { sendDialog, getConcurrency, saveConcurrency } = await vite.ssrLoadModule("/src/api/client.ts");
await vite.close();

const event = (event_type, actor = "pm", payload = {}) => ({event_type, actor, payload});
const order = (order_id, status) => ({order_id, instance_id: order_id, role_id: order_id, status});

test("a new plan hides old work while direct dispatch and reviews are underway", () => {
  const events = [event("batch.started"), event("plan.confirmed"), event("plan.dispatching")];
  const detail = {events, view: {status: "planning", work_orders: [order("old", "accepted")]}};
  assert.equal(executionProgress(detail).stage, "拆分任务");
  assert.equal(executionProgress(detail).total, 0);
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
