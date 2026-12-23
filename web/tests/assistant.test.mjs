import assert from "node:assert/strict";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { createServer } from "vite";

const vite = await createServer({
  root: fileURLToPath(new URL("..", import.meta.url)), configFile: false,
  server: {middlewareMode: true, hmr: false, ws: false, watch: null}, optimizeDeps: {noDiscovery: true},
});
const { canBePrimary, primarySession } = await vite.ssrLoadModule("/src/utils/primarySession.ts");
const { creationOptions } = await vite.ssrLoadModule("/src/utils/delivery.ts");
const { changeSession, createProject, sendDialog, listWorkspaces, switchWorkspace } = await vite.ssrLoadModule("/src/api/client.ts");
const { previewedSession } = await vite.ssrLoadModule("/src/utils/workspaces.ts");
const { FolderShortcuts } = await vite.ssrLoadModule("/src/components/FolderBrowser.tsx");
const { ModelDialog } = await vite.ssrLoadModule("/src/components/ModelPicker.tsx");
const { ChatStage } = await vite.ssrLoadModule("/src/components/ChatStage.tsx");
await vite.close();

const project = {project_id: "main", mode: "live", workspace_path: "/repo", session_state: "active",
  created_at: "today", user_request: "更新标题", is_primary: true};
const config = {workspace: "/repo", llm: {configured: true}, demo_scenarios: [], primary_project_id: "main"};
const defaults = {default_backend: "custom_api", role_bindings: {}, max_consultants: 0};
const engines = {defaults, harnesses: []};
const detail = {...project, harness_config: defaults, workflow: {mode: "chat", consultants: [], follow_up: ""},
  view: {project_id: "main", status: "chat", current_snapshot: "abc", pending_approvals: [], work_orders: []},
  messages: [], events: [], specs: [], proposals: [], spec_reviews: {}, deliverables: [], evidence: [], approval_requests: []};
const render = (detail, primaryId) => renderToStaticMarkup(createElement(ChatStage, {
  engines, config, detail, primaryId, activeBotId: "pm",
}));
const preview = {proposal: {summary: "调整标题", selected_members: [{instance_id: "writer", role_id: "implementer",
  rationale: "调整按钮", write_scope: ["ui.ts"], read_scope: [], allowed_commands: ["npm test"],
  allowed_tools: ["edit_file", "run_command"], deliverable_owner_for: ["c"], task_guidance: "<i>保留事件</i>",
  routing_tier: "deep", routing_reason: "重点核对"}],
  acceptance_criteria: [{id: "c", mandatory: true, description: "标题为保存", verifiable_by: "writer"}]},
  routes: [{instance_id: "writer", source: "role", binding: {backend: "custom_api", model: "copy", effort: "low"}}],
  context_key: "host", decision_refs: {}};
const plan = {revision: 1, token: "once", snapshot: "abc", content: "修改按钮", write_scope: ["ui.ts"], dispatch_preview: preview};

test("workspace previews are read-only and opening a saved workspace never creates a directory", async t => {
  const path = "/repo/p + m";
  const calls = [];
  t.mock.method(globalThis, "fetch", async (url, init) => {
    calls.push([url, init.method ?? "GET", init.body ? JSON.parse(init.body) : init.cache]);
    return Response.json({workspace: "/repo", workspaces: [{path, session_count: 2}]});
  });
  assert.equal((await listWorkspaces()).workspaces[0].session_count, 2);
  await listWorkspaces({sessions: true, workspace: path});
  await listWorkspaces({sessions: true});
  await switchWorkspace(path, false, true);
  await switchWorkspace("new", true);
  assert.deepEqual(calls, [
    ["/api/workspaces", "GET", "no-store"],
    ["/api/workspaces?include_sessions=true&workspace=%2Frepo%2Fp+%2B+m", "GET", "no-store"],
    ["/api/workspaces?include_sessions=true", "GET", "no-store"],
    ["/api/workspace", "POST", {workspace: path, create_if_missing: false, existing_only: true}],
    ["/api/workspace", "POST", {workspace: "new", create_if_missing: true}],
  ]);
});

test("opening a preview requires the same active session, even when IDs or titles are reused", () => {
  const requested = {project_id: project.project_id, created_at: project.created_at, title: "原名称"};
  const renamed = {...project, title: "新名称", is_primary: false};
  assert.equal(previewedSession([renamed], requested), renamed);
  for (const fields of [{session_state: "archived"}, {session_state: "trashed"}, {created_at: "replacement"},
    {project_id: "different"}]) {
    assert.equal(previewedSession([{...project, ...fields}], requested), undefined);
  }
  assert.equal(previewedSession([{...project, created_at: ""}], {...requested, created_at: ""}), undefined);
});

test("the directory picker shows all known paths including empty workspaces and duplicate names", () => {
  const workspaces = Array.from({length: 13}, (_, i) => ({path: "/work/" + i + "/same-name", session_count: i}));
  workspaces.push({path: "/unavailable", session_count: null});
  const html = renderToStaticMarkup(createElement(FolderShortcuts, {workspace: workspaces[0].path,
    current: workspaces[1].path, workspaces, recent: [workspaces[0].path, "/recent"], onOpen() {}}));
  assert.match(html, /aria-label="所有工作区"/);
  assert.equal(html.match(/<strong>same-name<\/strong>/g)?.length, 13);
  assert.match(html, /<bdi>\/work\/0<\/bdi>.*0 个会话.*当前/s);
  assert.match(html, /title="\/work\/1\/same-name" aria-current="location"/);
  assert.match(html, /title="\/unavailable" disabled=""/);
  assert.equal(html.match(/<option value="\/work\/\d+\/same-name"/g)?.length, 13);
  assert.match(html, /value="\/unavailable" disabled=""/);
  assert.match(html, /label="最近目录".*value="\/recent"/s);
});

test("only an active live session explicitly chosen by the workspace can be opened as primary", () => {
  for (const invalid of [{mode: "demo"}, {workspace_path: ""}, {created_at: ""}, {session_state: "archived"}, {session_state: "trashed"}]) {
    assert.equal(canBePrimary({...project, ...invalid}), false);
  }
  const latest = {...project, project_id: "recent", is_primary: false};
  assert.equal(primarySession([latest], config), undefined);
  assert.equal(primarySession([latest, project], config), project);
  assert.equal(primarySession([project], {...config, primary_project_id: "another"}), undefined);
  assert.equal(primarySession([project], {...config, primary_project_id: null}), undefined);
  assert.equal(primarySession([project], {...config, primary_created_at: "yesterday"}), undefined);
});

test("the main channel defaults to intelligent mode and suspends planning during execution", () => {
  assert.match(render(null), /直接发消息即可建立主会话/);
  assert.match(render(null), /aria-pressed="true"[^>]*>智能/);
  assert.match(render(null, "main"), /继续主会话/);
  assert.match(render(detail, "main"), /主会话 · .*aria-pressed="true"[^>]*>智能/s);
  assert.match(render(detail, "other"), /aria-pressed="true"[^>]*>对话/);
  for (const status of ["waiting_approval", "reconciling_operation", "execution", "blocked"]) {
    const chat = render({...detail, executing: status === "execution", view: {...detail.view, status},
      workflow: {...detail.workflow, mode: "execute", plan}}, "main");
    assert.doesNotMatch(chat, />智能<|确认并开工/);
  }
});

test("a checked dispatch displays the actual binding and limits, and keeps confirmation explicit", () => {
  const html = render({...detail, view: {...detail.view, status: "plan"}, workflow: {...detail.workflow, mode: "plan", plan}}, "main");
  assert.match(html, /派工预览.*Custom API · copy · low.*建议深入档，采用角色指定.*重点核对/s);
  assert.match(html, /读取　无.*写入　ui.ts.*仅限隔离环境.*npm test/s);
  assert.match(html, /标题为保存.*交付 writer.*核验 writer.*确认并开工/s);
  assert.match(html, /&lt;i&gt;保留事件&lt;\/i&gt;/);
  assert.doesNotMatch(html, /<i>保留事件/);
});

test("consultation can be disabled independently of the configured models", () => {
  const html = renderToStaticMarkup(createElement(ModelDialog, {config: defaults, engines, roles: [], initialRole: "", session: true}));
  assert.match(html, /每轮最多咨询.*value="0" selected="">仅 PM 回答.*3 位成员.*独立复核照常进行/s);
});

test("a stale preview leaves edit available but cannot be confirmed", () => {
  const html = render({...detail, view: {...detail.view, status: "plan"}, workflow: {...detail.workflow, mode: "plan", plan},
    dispatch_issue: "团队决策已变化，请更新计划"}, "main");
  assert.match(html, /团队决策已变化，请更新计划/);
  assert.doesNotMatch(html, /<details[^>]*>.*npm test|disabled="">编辑计划/s);
  assert.match(html, /编辑计划.*disabled="">确认并开工/s);
});

test("an old read-only dispatch shows PM guidance without offering to replay the failed execution", () => {
  const blocked = {...detail, view: {...detail.view, status: "blocked"}, workflow: {...detail.workflow, mode: "execute", plan},
    dispatch_issue: "上次分工没有编辑工具", plan_warnings: ["计划涉及重构，需要独立复核。"]};
  const html = renderToStaticMarkup(createElement(ChatStage, {engines, detail: blocked, activeBotId: "pm",
    config: {...config, features: {work_orders_enabled: false, qa_enabled: false}}}));
  assert.match(html, /派工诊断.*上次分工没有编辑工具.*独立复核.*模块开关.*选择终审模型/s);
  assert.match(html, /重新规划/);
  assert.doesNotMatch(html, /继续施工|继续派工|确认并开工|确认并重新派工/);
  assert.equal(html.match(/>重新规划</g)?.length, 1);
  assert.doesNotMatch(render({...blocked, dispatch_issue: ""}, "main"), /派工诊断/);
});

test("only an idle host-checked retry shows the original scope, QA, final model and delivery impact", () => {
  const oldPlan = {...plan, dispatch_preview: undefined, content: "<原计划>"};
  const redispatch = {key: "a".repeat(64), writer_model: "writer", qa_model: "reader", reviewer_model: "final", criteria_count: 1};
  const ready = {...detail, auto_delivery_enabled: true, view: {...detail.view, status: "blocked"},
    workflow: {...detail.workflow, mode: "execute", plan: oldPlan}, brief: preview.proposal, redispatch,
    dispatch_issue: "原工单只读"};
  const html = render(ready, "main");
  assert.match(html, /重新派工确认.*开发.*writer.*独立代码验收.*reader.*终审.*final/s);
  assert.match(html, /原计划 v1 · 1 个文件 · 1 项验收.*&lt;原计划&gt;.*ui.ts.*c · 标题为保存/s);
  assert.match(html, /每单自动返工上限.*部署到生产环境并推送代码.*确认并重新派工/s);
  assert.doesNotMatch(html, /派工诊断|继续施工|确认并开工|<原计划>|step-pill--bad/);
  assert.equal(html.match(/>确认并重新派工</g)?.length, 1);
  const shared = render({...ready, auto_delivery_enabled: false, redispatch: {...redispatch, qa_model: "final"}}, "main");
  assert.match(shared, /独立代码验收与终审.*final.*沿用会话的 QA 模型设置/s);
  assert.doesNotMatch(shared, /部署到生产环境并推送代码/);
  for (const changed of [{running: true}, {candidate_changed: true}, {workspace_busy: true}, {redispatch: undefined},
    {view: {...ready.view, status: "completed"}}, {view: {...ready.view, status: "waiting_approval"}}]) {
    assert.doesNotMatch(render({...ready, ...changed}, "main"), /确认并重新派工/);
  }
  const busy = renderToStaticMarkup(createElement(ChatStage, {engines, config, detail: ready, activeBotId: "pm", busy: true}));
  assert.match(busy, /<button[^>]*disabled=""[^>]*><svg[^]*?<\/svg>确认并重新派工<\/button>/);
});

test("a rejected QA launch has one candidate-bound action and preserves the current work", () => {
  const offer = {key: "d".repeat(64), changed_files: 10, passed_checks: 5, criteria_count: 15};
  const criteria = [...preview.proposal.acceptance_criteria, ...Array.from({length: 14}, (_, index) =>
    ({id: "item-" + index, description: "检查页面 " + index}))];
  const qa = {role_id: "qa", status: "blocked", blocked_reason: "old selector failure", spec_version: 3,
    criteria_ids: criteria.map(c => c.id)};
  const ready = {...detail, auto_delivery_enabled: true, workflow: {mode: "execute", plan},
    view: {...detail.view, current_spec_version: 3, status: "blocked", work_orders: [qa]},
    resume_available: true, verification_resume: offer,
    deliverables: [{changed_files: ["<safe>.ts"], result_snapshot: "abc", spec_version: 3}],
    specs: [{version: 3, status: "locked", acceptance_criteria: [...criteria, {id: "other", description: "其他成员负责"}]}]};
  const html = render(ready, "main");
  assert.match(html, /可继续验收.*开发改动已保留.*10 个文件.*开发自测通过.*5 项.*待验收.*15 项/s);
  assert.match(html, /&lt;safe&gt;.ts.*c · 标题为保存.*部署到生产环境并推送代码/s);
  assert.equal(html.match(/ · 检查页面 /g)?.length, 14);
  assert.doesNotMatch(html, /其他成员负责/);
  assert.equal(html.match(/>继续验收<\/button>/g)?.length, 1);
  const message = {role: "system", actor: "system", kind: "error", content: "old selector failure", metadata: {},
    message_id: "history", created_at: "2026-01-01T00:00:00Z"};
  const history = render({...ready, messages: [message, {...message, message_id: "other", content: "new error"}]}, "main");
  assert.match(history, /上次验收未启动 · 查看原始错误.*old selector failure.*bubble--error.*new error/s);
  assert.equal(history.match(/bubble--error/g)?.length, 1);
  const interrupted = {...ready, verification_resume: {...offer, reason: "report"},
    view: {...ready.view, latest_review: {verdict: "blocked", summary: "缺少报告", spec_version: 3,
      snapshot_hash: "abc", reviewed_attempts: {current: "try"}},
      work_orders: [{...qa, order_id: "current", blocked_reason: "bad report", base_snapshot: "abc", attempt_id: "try"}]},
    events: [{event_type: "work.blocked", actor: "qa", payload: {order_id: "current", reason: "invalid model selection (old)"}}],
    messages: [{...message, content: "invalid model selection (old)"}, {...message, message_id: "unrelated"},
      {...message, actor: "pm", role: "pm", message_id: "decision", kind: "review_summary", content: "终审 blocked：缺少报告"}]};
  const badReport = render(interrupted, "main");
  for (const previous of [{spec_version: 2}, {snapshot_hash: "old"}, {reviewed_attempts: {current: "older"}}]) {
    const latest_review = {...interrupted.view.latest_review, ...previous};
    const older = render({...interrupted, view: {...interrupted.view, latest_review}}, "main");
    assert.doesNotMatch(older, /上次终审缺少 QA 报告/);
    assert.match(older, /终审 blocked：缺少报告/);
  }
  assert.match(badReport, /首次启动错误已修正.*bubble--error.*old selector failure.*上次终审缺少 QA 报告.*上次 QA 已启动.*报告格式有误/s);
  const admitted = {...interrupted, executing: true, running: true, resume_available: false, verification_resume: undefined,
    events: [{...interrupted.events[0], project_id: "main", seq: 9}],
    view: {...interrupted.view, work_orders: [{...interrupted.view.work_orders[0], project_id: "main", phase: "verification"}]},
    verification_preparation: {order_id: "current", attempt_id: "try", spec_version: 3, snapshot: "abc", after_seq: 9,
      created_at: "2026-01-01T00:00:00Z"}};
  const pending = render(admitted, "main");
  assert.match(pending, /正在准备验收.*首次启动错误已修正.*bubble--error.*old selector failure.*上次终审缺少 QA 报告/s);
  assert.equal(pending.match(/bubble--error/g)?.length, 1);
  assert.doesNotMatch(pending, /PM 实时进度|继续验收<|已阻断|step-pill--bad|单阻塞/);
  assert.doesNotMatch(badReport, /上次验收未启动|思考强度冲突未能启动/);
  assert.equal(badReport.match(/>继续验收<\/button>/g)?.length, 1);
  assert.doesNotMatch(html, /<safe>|重新规划|继续施工|确认并开工|重新派工|step-pill--bad/);
  assert.doesNotMatch(render({...ready, auto_delivery_enabled: false}), /部署到生产环境并推送代码/);
  for (const changed of [{running: true}, {candidate_changed: true}, {workspace_busy: true}, {pending_turns: [{}]},
    {session_state: "archived"}, {resume_available: false}, {view: {...ready.view, status: "completed"}}]) {
    assert.doesNotMatch(render({...ready, ...changed}), /恢复独立验收|继续施工/);
  }
});

test("a confirmed QA resume only archives the original launch and missing report from that exact attempt", () => {
  const timestamp = n => new Date(Date.UTC(2026, 1, 1, 2, 0, n)).toISOString();
  const reason = "invalid model selection (old)";
  const qa = {order_id: "q", role_id: "qa", instance_id: "qa", phase: "verification", spec_version: 3,
    base_snapshot: "abc", project_id: "main", status: "in_progress", attempt_id: "fresh", goal: "检查页面", criteria_ids: []};
  const ev = (seq, actor, event_type, payload) => ({project_id: "main", seq, actor, event_type, payload, created_at: timestamp(seq)});
  const start = (n, attempt_id) => ev(n, "qa", "work.started", {order_id: "q", version: 3, snapshot: "abc", attempt_id});
  const resume = n => ev(n, "pm", "project.resumed", {order_ids: ["q"], phase: "verification", snapshot: "abc"});
  const events = [start(1, "first"), ev(2, "qa", "work.blocked", {order_id: "q", reason}),
    ev(4, "system", "project.error", {error: reason}), resume(5), start(6, "second"),
    ev(7, "qa", "work.blocked", {order_id: "q", reason: "bad report"}),
    ev(9, "pm", "project.reviewed", {snapshot: "abc", verdict: "blocked", reviewed_attempts: {q: "second"}, failed: []}),
    resume(10), start(11, "fresh")];
  const error = {role: "system", actor: "system", kind: "error", project_id: "main", metadata: {},
    created_at: timestamp(3), message_id: "first", content: reason};
  const messages = [error, {...error, role: "pm", actor: "pm", kind: "review_summary", message_id: "summary",
    metadata: {verdict: "blocked"}, created_at: timestamp(8), content: "终审 blocked：旧记录"},
    {...error, message_id: "again", created_at: timestamp(12)}];
  const state = {...detail, messages, events, running: true, executing: true, workflow: {mode: "execute", plan},
    current_order_ids: ["q"], view: {...detail.view, status: "execution", current_spec_version: 3, work_orders: [qa]}};
  const html = render(state);
  assert.match(html, /首次启动错误已修正.*上次终审缺少 QA 报告.*旧记录.*bubble--error.*invalid model selection/s);
  assert.equal(html.match(/bubble--error/g)?.length, 1);
  assert.doesNotMatch(html, /恢复独立验收|>继续验收</);
  for (const patch of [{actor: "other"}, {project_id: "other"}, ...[{order_ids: ["other"]}, {phase: "rework"}, {snapshot: "old"}]
    .map(fields => ({payload: {...resume(5).payload, ...fields}}))]) {
    const changed = events.map(e => e.event_type === "project.resumed" ? {...e, ...patch} : e);
    assert.doesNotMatch(render({...state, events: changed}), /首次启动错误已修正|上次终审缺少 QA 报告/);
  }
  for (const values of [{snapshot: "old"}, {failed: ["AC-01"]}, {reviewed_attempts: {q: "other"}}]) {
    const changed = events.map(e => e.event_type === "project.reviewed" ? {...e, payload: {...e.payload, ...values}} : e);
    assert.doesNotMatch(render({...state, events: changed}), /上次终审缺少 QA 报告/);
  }
  const duplicate = {...error, message_id: "duplicate"};
  assert.doesNotMatch(render({...state, messages: [duplicate, ...messages]}), /首次启动错误已修正/);
  assert.doesNotMatch(render({...state, events: [...events, ev(13, "pm", "batch.started", {})]}), /首次启动错误已修正|上次终审缺少/);
  assert.doesNotMatch(render({...state, candidate_changed: true}), /首次启动错误已修正|上次终审缺少/);
});

test("pin, unpin, assistant messages and explicit confirmation use distinct request bodies", async t => {
  const calls = [];
  t.mock.method(globalThis, "fetch", async (url, init) => {
    if (url.startsWith("/api/projects/")) assert.equal(init.headers["X-PM-Session-Created-At"], "today");
    calls.push([url, init.method, JSON.parse(init.body), init.headers["X-PM-History-Limit"]]);
    return Response.json({});
  });
  for (const action of ["primary", "unprimary"]) await changeSession("/repo", project, action);
  const first = {mode: "live", primary_workspace: "/repo", user_request: "解释一下", ...creationOptions("assistant")};
  await createProject(first);
  const turn = {mode: "assistant", text: "修改标题", attachments: []};
  await sendDialog("main", turn, project.created_at);
  await sendDialog("main", {plan}, project.created_at);
  const retry = {plan: {...plan, dispatch_preview: undefined}, redispatch_key: "a".repeat(64), rework_limit: 4};
  await sendDialog("main", retry, project.created_at);
  const verification_key = "c".repeat(64);
  await sendDialog("main", {resume: true, verification_key}, project.created_at);
  await sendDialog("main", {resume: true}, project.created_at);
  assert.deepEqual(calls, [
    ...[true, false].map(primary => ["/api/workspace/primary-session", "PUT",
      {workspace: "/repo", project_id: "main", created_at: "today", primary}, undefined]),
    ["/api/projects", "POST", {...first, workflow: "assistant"}, "80"],
    ["/api/projects/main/turn", "POST", turn, "80"],
    ["/api/projects/main/execute", "POST", {plan}, "80"],
    ["/api/projects/main/execute", "POST", JSON.parse(JSON.stringify(retry)), "80"],
    ["/api/projects/main/resume", "POST", {sync: false, verification_key}, "80"],
    ["/api/projects/main/resume", "POST", {sync: false}, "80"],
  ]);
  assert.equal("auto_execute" in first, false);
});
