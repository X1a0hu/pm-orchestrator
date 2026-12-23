import assert from "node:assert/strict";
import test from "node:test";
import {fileURLToPath} from "node:url";
import {createElement} from "react";
import {renderToStaticMarkup} from "react-dom/server";
import {createServer} from "vite";

const vite = await createServer({
  root: fileURLToPath(new URL("..", import.meta.url)), configFile: false,
  server: {middlewareMode: true, hmr: false, ws: false, watch: null}, optimizeDeps: {noDiscovery: true},
});
const {Sidebar} = await vite.ssrLoadModule("/src/components/Sidebar.tsx");
const {ChatStage, shouldFollowLatest} = await vite.ssrLoadModule("/src/components/ChatStage.tsx");
const {RightDrawer} = await vite.ssrLoadModule("/src/components/RightDrawer.tsx");
const {CollaborationBoard} = await vite.ssrLoadModule("/src/components/CollaborationBoard.tsx");
const {InlineApprovalCard} = await vite.ssrLoadModule("/src/components/InlineApprovalCard.tsx");
const {WorkOrdersView} = await vite.ssrLoadModule("/src/components/WorkOrdersView.tsx");
const {TokenGate} = await vite.ssrLoadModule("/src/components/TokenGate.tsx");
const {Starters} = await vite.ssrLoadModule("/src/components/ChatWelcome.tsx");
const {BotAvatar} = await vite.ssrLoadModule("/src/components/BotAvatar.tsx");
await vite.close();

const defaults = {default_backend: "custom_api", default_model: "default-chat", role_bindings: {}};
const engines = {harnesses: [], defaults};
const config = {workspace: "/repo", llm: {configured: true}, demo_scenarios: [{id: "button", title: "按钮文案"}]};
const project = {project_id: "main", title: "工作台", mode: "live", session_state: "active", workspace_path: "/repo",
  created_at: "2026-01-05T00:00:00Z", status: "plan", harness_config: {...defaults, default_model: "session-chat"}, is_primary: true};
const planned = {instance_id: "writer", role_id: "implementer", rationale: "实现按钮", write_scope: ["ui.ts"], deliverable_owner_for: []};
const plan = {revision: 2, token: "secret-plan-token", snapshot: "abc", content: "修改按钮", write_scope: ["ui.ts"],
  dispatch_preview: {proposal: {selected_members: [planned], acceptance_criteria: []}, routes: []}};
const detail = {...project, workflow: {mode: "plan", consultants: ["ui"], plan},
  view: {project_id: "main", status: "plan", pending_approvals: [], work_orders: []},
  messages: [], events: [], specs: [], proposals: [], spec_reviews: {}, deliverables: [], evidence: [], approval_requests: []};
const render = (component, props) => renderToStaticMarkup(createElement(component, props));
const chat = (data, activeBotId = "pm") => render(ChatStage, {detail: data, activeBotId, primaryId: "main", engines, config});
const sidebar = data => render(Sidebar, {projects: [project], roles: [], selectedProjectId: "main", detail: data,
  activeBotId: "pm", activeView: "chat", skin: "midnight", engines, config});

test("streaming replies keep the last message in view unless the reader leaves the bottom", () => {
  const screen = scrollTop => ({scrollTop, clientHeight: 420, scrollHeight: 1290});
  assert.ok(shouldFollowLatest(screen(520), 520, true)); // new card before the scheduled scroll event
  assert.ok(shouldFollowLatest(screen(530), 520, true)); // browser scroll anchoring
  assert.equal(shouldFollowLatest(screen(330), 520, true), false);
  assert.equal(shouldFollowLatest(screen(400), 330, false), false);
  assert.ok(shouldFollowLatest(screen(869), 400, false));
});

test("planned assignees and previous consultants keep independent actions and model scopes", () => {
  const html = sidebar(detail);
  assert.match(html, /计划成员.*writer · 设置当前会话模型.*咨询成员.*界面设计师 · 查看成员记录/s);
  assert.match(html, /新会话默认模型 · Custom API · default-chat/);
  assert.match(html, /待处理 1/);
  assert.doesNotMatch(sidebar({...detail, dispatch_issue: "已过期"}), /计划成员/);
  assert.doesNotMatch(sidebar({...detail, workflow: {mode: "plan", plan: null}}), /待确认|待处理 1/);
  assert.doesNotMatch(sidebar({...detail, running: true}), /待确认/);
});

test("the sidebar distinguishes active discussion and execution from requests for approval", () => {
  const html = render(Sidebar, {projects: [project,
    {...project, project_id: "question", title: "等待计划补充", has_plan: false},
    {...project, project_id: "idea", title: "并行讨论", running: true, discussing: true},
    {...project, project_id: "task", title: "已开工", running: true, executing: true},
    {...project, project_id: "follow", title: "审批追问", running: true, discussing: true, pending_approval_count: 2}],
    roles: [], selectedProjectId: "main", detail, activeBotId: "pm", activeView: "chat", skin: "midnight", engines, config});
  assert.match(html, /进行中 3.*待处理 2/s);
  assert.equal(html.match(/>待确认</g)?.length, 1);
  assert.match(html, /并行讨论<.*>讨论中<.*已开工<.*>执行中<.*审批追问<.*待审批 2/s);
});

test("a verified redispatch appears as pending in the PM and selected session, leaving the old member history intact", () => {
  const order = {instance_id: "writer", role_id: "implementer", order_id: "old", status: "blocked", blocked_reason: "旧单只读"};
  const ready = {...detail, workflow: {mode: "execute", plan: {...plan, dispatch_preview: undefined}},
    view: {...detail.view, status: "blocked", work_orders: [order]}, current_order_ids: ["old"], dispatch_issue: "只读",
    redispatch: {key: "a".repeat(64), writer_model: "writer", qa_model: "qa", reviewer_model: "qa", criteria_count: 1}};
  const roster = data => render(Sidebar, {projects: [project, {...project, project_id: "other", is_primary: false}]
    .map(p => ({...p, status: "blocked"})), roles: [], selectedProjectId: "main", detail: data,
    activeBotId: "pm", activeView: "chat", skin: "midnight", engines, config});
  const html = roster(ready);
  assert.match(html, /PM 主助手.*data-tone="waiting">待确认.*上次受阻.*旧单只读.*待处理 1/s);
  assert.equal(html.match(/>待确认</g)?.length, 2);
  assert.match(html, /重新派工待确认/);
  const retry = {...ready, redispatch: undefined, dispatch_issue: "", resume_available: true,
    verification_resume: {key: "b".repeat(64), changed_files: 10, passed_checks: 5, criteria_count: 15},
    view: {...ready.view, work_orders: [{...order, role_id: "qa", instance_id: "qa", blocked_reason: "old error"}]}};
  const qa = roster(retry);
  assert.match(qa, /PM 主助手.*data-tone="waiting">待验收.*模型参数已修正.*待处理 1.*可继续验收/s);
  assert.equal(qa.match(/>待验收</g)?.length, 3);
  assert.doesNotMatch(qa, /重新派工待确认|old error/);
  assert.doesNotMatch(roster({...retry, candidate_changed: true}), /待验收|可继续验收/);
  for (const changed of [{redispatch: undefined}, {candidate_changed: true}, {workspace_busy: true}, {running: true},
    {pending_turns: [{}]}, {resume_available: true}, {session_state: "archived"}]) {
    const stale = roster({...ready, ...changed});
    assert.doesNotMatch(stale, /上次受阻|重新派工待确认|待处理 1|>待确认</);
    assert.match(stale, /已阻断/);
  }
});

test("live advice and member history follow the current turn while a previous plan remains open", () => {
  const event = (event_type, actor = "pm", payload = {}) => ({event_type, actor, payload, created_at: project.created_at});
  const state = {...detail, running: true, discussing: true, events: [
    event("conversation.started"), event("conversation.consulting", "pm", {message_id: "q", requested_by: "user", members: [
      {role_id: "architect", backend: "antigravity", model: "gemini-test"}, {role_id: "qa", backend: "codex"},
    ]}), event("consult.started", "architect", {excerpt: "重试怎么处理？"}), event("consult.started", "qa"),
    event("consult.completed", "architect", {excerpt: "操作保持幂等"}),
  ].map((e, seq) => ({...e, seq: seq + 1}))};
  const html = sidebar(state);
  assert.match(html, /咨询成员.*系统架构师.*已回复.*gemini-test.*测试工程师.*咨询中/s);
  assert.doesNotMatch(html, /界面设计师|施工中/);
  assert.match(chat(state, "architect"), /咨询记录 · 只读摘录.*我 · 点名.*重试怎么处理.*操作保持幂等/s);
  const next = sidebar({...state, events: [...state.events, event("conversation.completed"), event("conversation.started")]});
  assert.match(next, /界面设计师.*查看咨询记录/s);
  assert.doesNotMatch(next, /系统架构师|测试工程师|咨询中|施工中|参与讨论/);
});

test("all workspaces and current sessions have distinct sidebar controls and one search field", () => {
  const navigation = {disabled: false, switching: null, browse() {}, open() {}};
  const html = render(Sidebar, {projects: [project], roles: [], detail, selectedProjectId: "main",
    activeBotId: "pm", activeView: "chat", skin: "midnight", engines, config, workspaceNavigation: navigation});
  assert.match(html, /搜索工作区、会话或成员.*所有工作区.*刷新工作区列表.*打开其他工作区.*项目会话/s);
  assert.equal(html.match(/type="search"/g)?.length, 1);
});

test("the board offers explicit project selection when the current conversation is unsent", () => {
  const html = render(CollaborationBoard, {detail: null, projects: [project,
    {...project, title: "旧项目", project_id: "old", session_state: "archived"}]});
  assert.match(html, /返回对话.*切换看板会话.*<option[^>]*selected=""[^>]*>选择会话.*工作台/s);
  assert.doesNotMatch(html, /旧项目|还没有可查看的会话/);
});

test("single-user approvals open a confirmation with a safe first action, principal approvals keep their token field", () => {
  const approval = {operation: "发布服务", target_environment: "演练环境", artifact_version: "demo-v2",
    requested_by: "devops", expires_at: project.created_at};
  const single = render(InlineApprovalCard, {approval, disabled: false});
  assert.match(single, /<dialog[^>]*确认批准高危操作.*发布服务.*演练环境.*demo-v2.*>取消<.*>确认批准</s);
  assert.doesNotMatch(single, /个人审批令牌/);
  const identified = render(InlineApprovalCard, {approval: {...approval, requires_principal: true}, disabled: false});
  assert.match(identified, /type="password"[^>]*个人审批令牌/);
  assert.doesNotMatch(identified, /<dialog/);
});

test("plan status is separate from the composer mode and the view action is non-submitting", () => {
  const html = chat(detail);
  assert.match(html, /主会话 · 计划 v2 待确认/);
  assert.match(html, /继续追问，或选「规划」修改计划/);
  assert.match(html, /aria-pressed="true"[^>]*>智能/);
  assert.match(html, /type="button" class="plan-action"[^>]*>.*查看计划/s);
  assert.equal(html.match(/class="composer-engine-pill"/g).length, 1);
  assert.match(html, /当前会话模型 · Custom API · session-chat/);
  assert.doesNotMatch(html, /secret-plan-token|default-chat|create-plan/);
});

test("the compact model name cannot be confused with a reasoning effort or priority setting", () => {
  const html = chat({...detail, harness_config: {default_backend: "codex", default_effort: "high",
    default_service_tier: "priority", role_bindings: {}}});
  assert.match(html, /class="model-full">Codex · high · Fast</);
  assert.match(html, /class="model-short">Codex</);
});

test("initial engine discovery lets users draft without offering a premature submit or setup", () => {
  const html = render(ChatStage, {detail: null, activeBotId: "pm", config, engines: null, checkingEngines: true});
  assert.match(html, /<textarea[^>]*placeholder="可以先写下需求…"/);
  assert.match(html, /正在检测引擎/);
  assert.doesNotMatch(html, /class="send-circle-btn"|配置引擎|class="auto-mode"|class="composer-engine-pill"/);
});

test("auto delivery is an explicit opt-in outside ordinary modes and stays unavailable for queued work", () => {
  const enabled = {...detail, auto_delivery_enabled: true};
  const html = chat(enabled);
  assert.match(html, /工作模式.*智能.*对话.*规划.*发送消息.*工作区与计划操作.*class="auto-mode" aria-pressed="false"/s);
  assert.doesNotMatch(html, /发送并自动交付/);
  assert.doesNotMatch(chat(detail), /class="auto-mode"/);
  const queued = chat({...enabled, pending_turns: [{queued_id: "123", text: "稍后修改", mode: "plan", paused: true}]});
  assert.match(queued, /class="auto-mode"[^>]*disabled/);
  assert.match(queued, /<details>.*规划 · 已暂停.*稍后修改.*<\/details>.*aria-label="取消排队"/s);
});

test("consultant history exposes only the selected role's public excerpts, including omission and failure notices", () => {
  const event = (seq, actor, event_type, payload) => ({seq, actor, event_type, payload, created_at: project.created_at});
  const html = chat({...detail, events: [
    event(1, "ui", "consult.started", {excerpt: "怎样排列按钮？", memory: "private"}),
    event(2, "consult:ui", "consult.completed", {excerpt: "保留主操作"}),
    event(3, "ui", "consult.started", {excerpt: "private", excerpt_omitted: "attachments"}),
    event(4, "ui", "consult.failed", {error: "private"}),
    event(5, "ui", "harness.activity", {excerpt: "private"}),
    event(6, "architect", "consult.completed", {excerpt: "other-role"}),
  ]}, "ui");
  assert.match(html, /咨询记录 · 只读摘录.*怎样排列按钮.*保留主操作.*未保存咨询摘录.*未收到有效建议/s);
  assert.doesNotMatch(html, /private|other-role|composer-dock|确认并开工/);
  assert.equal(html.match(/class="chat-day-stamp"/g).length, 1);
});

test("the inspector separates work and read-only advice with the same underlying member ID", () => {
  const event = (seq, actor, event_type, payload) => ({seq, actor, event_type, payload, created_at: project.created_at});
  const state = {...detail, workflow: {mode: "execute", consultants: []},
    brief: {selected_members: [{...planned, role_id: "ui", instance_id: "ui", rationale: "本轮设计任务"}]}, events: [
      event(1, "ui", "consult.started", {excerpt: "旧问题"}),
      event(2, "ui", "consult.completed", {excerpt: "旧回复"}),
      event(3, "pm", "conversation.consulting", {requested_by: "user"}),
      event(4, "ui", "consult.started", {excerpt: "本轮问题"}),
      event(5, "ui", "consult.completed", {excerpt: "本轮回复", memory: "private"}),
      event(6, "qa", "consult.completed", {excerpt: "其他成员回复"})]};
  const drawer = inspectedMember => render(RightDrawer, {detail: state, inspectedMember, activeBotId: "pm", open: true});
  assert.match(drawer("consult:ui"), /成员记录.*界面设计师 · 只读咨询.*界面设计师 · 任务记录.*我 · 点名.*本轮问题.*本轮回复.*旧问题.*旧回复/s);
  assert.doesNotMatch(drawer("consult:ui"), /本轮设计任务|private|其他成员回复/);
  assert.match(drawer("member:ui"), /本轮设计任务/);
  assert.doesNotMatch(drawer("member:ui"), /本轮问题|旧回复|其他成员回复/);
});

test("opening a message hit locates its actual sequence or shows the safe excerpt outside the loaded window", () => {
  const state = {...detail, history: {message_offset: 84}, messages: ["第一条", "第二条"].map((content, i) => (
    {role: "user", actor: "user", kind: "request", message_id: String(i), metadata: {}, content}))};
  const hit = {seq: 86, project_id: "main", created_at: project.created_at, role: "user", match: "已脱敏", before: "", after: ""};
  const locate = overrides => render(ChatStage, {detail: state, searchHit: {...hit, ...overrides}, activeBotId: "pm", engines, config});
  assert.match(locate({}), /第一条.*data-located="true".*第二条.*已定位搜索结果/s);
  assert.match(locate({seq: 84}), /更早的消息摘录 · 第 84 条.*<mark>已脱敏<.*加载更早的消息/s);
  for (const old of [{created_at: "earlier"}, {project_id: "other"}]) {
    assert.doesNotMatch(locate(old), /已脱敏|data-located|已定位搜索结果/);
  }
});

test("transcript groups consecutive local dates and offers copy only on replies", () => {
  const messages = ["user", "pm", "pm"].map((actor, i) => ({message_id: String(i), actor, role: actor,
    content: "消息 " + i, metadata: {}, kind: "chat", created_at: new Date(2026, 3, i === 2 ? 2 : 1, 12, i).toISOString()}));
  const html = chat({...detail, messages});
  assert.equal(html.match(/class="chat-day-stamp"/g).length, 2);
  assert.equal(html.match(/aria-label="复制回复"/g).length, 2);
});

test("welcome prompts respect drafts and leave offline scenarios available without credentials", () => {
  const common = {scenarios: config.demo_scenarios, busy: false, canFill: false};
  const configured = render(Starters, {...common, offline: false});
  assert.equal(configured.match(/disabled=""/g).length, 3);
  assert.match(configured, /了解项目.*制定计划.*排查问题.*离线演练/s);
  assert.doesNotMatch(configured, /按钮文案|type="submit"/);
  const offline = render(Starters, {...common, offline: true});
  assert.match(offline, /按钮文案/);
  assert.doesNotMatch(offline, /了解项目|disabled=""/);
});

test("login is masked by default and role portraits do not insert interactive or external content", () => {
  const gate = render(TokenGate, {skin: "midnight", initialError: ""});
  const field = gate.match(/<input [^>]*id="access-token"[^>]*>/)?.[0];
  assert.match(field, /type="password"/);
  assert.match(field, /name="password"/);
  assert.match(field, /autoComplete="current-password"/i);
  assert.match(gate, /aria-label="显示令牌"/);
  const portrait = (roleId, instanceId) => render(BotAvatar, {roleId, instanceId, mood: "working"});
  assert.match(portrait("pm"), /data-mood="working" data-portrait="orca"/);
  assert.match(portrait("implementer", "backend"), /data-portrait="penguin"/);
  assert.doesNotMatch(portrait("constructor"), /href=|<button|<img|undefined/);
});

test("work-order details can be selected by a native button and retain narrow-screen field labels", () => {
  const order = {order_id: "order-123", role_id: "implementer", instance_id: "backend", goal: "修改接口", status: "pending",
    spec_version: 1, criteria_ids: [], write_scope: ["api.py"], read_scope: [], dependencies: [], allowed_tools: []};
  const html = render(WorkOrdersView, {detail: {...detail, view: {...detail.view, work_orders: [order]}}, statusFilter: "all"});
  assert.match(html, /<button[^>]*aria-controls="order-detail" aria-pressed="true".*后端开发/s);
  assert.match(html, /data-label="验收项".*data-label="写入范围".*id="order-detail".*order-123/s);
});
