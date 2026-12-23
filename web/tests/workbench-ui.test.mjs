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
const {WorkOrderDetail} = await vite.ssrLoadModule("/src/components/WorkOrderDetail.tsx");
const {workOrderList} = await vite.ssrLoadModule("/src/utils/workOrders.ts");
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

test("a linked confirmation keeps its heading visible when it only just exceeds the chat pane", () => {
  const pane = {scrollTop: 825, clientHeight: 420, scrollHeight: 1290};
  assert.ok(shouldFollowLatest(pane, 825, false));
  assert.equal(shouldFollowLatest(pane, 825, false, true), false);
  assert.ok(shouldFollowLatest({...pane, scrollTop: 870}, 825, false, true));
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
  const report = roster({...retry, verification_resume: {...retry.verification_resume, reason: "report"}});
  assert.match(report, /QA 报告无效，可继续验收/);
  assert.doesNotMatch(report, /模型参数已修正/);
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
  const html = render(WorkOrdersView, {detail: {...detail, view: {...detail.view, current_spec_version: 1, work_orders: [order]}}});
  assert.match(html, /<button[^>]*aria-controls="order-detail" aria-pressed="true".*后端开发/s);
  assert.match(html, /data-label="验收项".*data-label="写入范围".*id="order-detail".*order-123/s);
});

const criteria = Array.from({length: 15}, (_, i) => ({id: "AC-" + String(i + 1).padStart(2, "0"), description: "验证要求 " + (i + 1)}));
const writer = {order_id: "work-writer", instance_id: "writer", role_id: "implementer", goal: "实现登录页", status: "awaiting_review",
  title: "新版界面", phase: "execution", spec_version: 3, criteria_ids: criteria.map(c => c.id), max_reworks: 5, rework_count: 1,
  write_scope: Array.from({length: 10}, (_, i) => "src/app/screens/very/long/path/part-" + i + ".tsx"),
  allowed_tools: ["edit_file", "run_command"], allowed_environments: ["isolated"], allowed_commands: ["npm test"],
  read_scope: ["styles/global.css"], dependencies: [], attempt_id: "writer-attempt-2"};
const verifier = {...writer, order_id: "work-verify", role_id: "qa", instance_id: "qa", goal: "核对页面", phase: "verification",
  status: "in_progress", write_scope: [], read_scope: null, allowed_tools: ["read_file"], criteria_ids: ["AC-01"], attempt_id: "qa-attempt"};
const previous = {...writer, order_id: "work-previous", status: "blocked", blocked_reason: "旧错误", goal: "归档的目标", write_scope: []};
const batch = {...detail, workflow: {mode: "execute", plan}, running: true, executing: true,
  specs: [{version: 3, clauses: [], acceptance_criteria: criteria}], current_order_ids: [writer.order_id, verifier.order_id],
  brief: {selected_members: [planned], summary: "调整前端"},
  view: {...detail.view, current_spec_version: 3, status: "execution", work_orders: [previous, writer, verifier]}};

test("work orders count only the latest batch and keep long lists out of the tickets", () => {
  const html = render(WorkOrdersView, {detail: batch});
  const [list, panel] = html.split('id="order-detail"');
  assert.equal(list.match(/class="order-ticket"/g)?.length, 2);
  assert.match(list, /本轮 <span>2.*历史 <span>1/s);
  assert.match(list, /本轮工单提交进度" value="1" max="2".*本轮工单验收进度" value="0" max="2"/s);
  assert.match(list, /15 项验收.*10 个路径.*返工 1\/5.*aria-pressed="true".*测试工程师.*验收中.*只读/s);
  assert.doesNotMatch(list, /AC-01|part-9\.tsx|旧错误|work-previous|归档的目标|已阻断/);
  assert.match(panel, /测试工程师.*核对页面.*验证要求 1.*工单与权限/s);
  assert.doesNotMatch(panel, /AC-02|实现登录页/);
  assert.match(sidebar(batch), /工单与进度[^>]*>.*?aria-label="2 条".*测试工程师.*验收中/s);
});

test("work order filters intersect the assigned criteria, paths, member and displayed status", () => {
  const list = (filters = {}) => workOrderList(batch, filters);
  assert.equal(list().active.order, verifier);
  assert.equal(list({selectedId: writer.order_id}).active.order, writer);
  for (const query of ["  PART-9.tsx  ", "styles/global.css", "ac-15", "验证要求 12", "work-writer", "开发工程师"]) {
    assert.deepEqual(list({query}).visible.map(item => item.order), [writer], query);
  }
  assert.deepEqual(list({query: "PART-9"}).active.match, {label: "写入", text: writer.write_scope[9]});
  assert.equal(list({query: "验证要求 12"}).active.match.label, "AC-12");
  assert.equal(list({query: "styles/global.css"}).active.match.label, "读取");
  assert.equal(list({query: "AC-01", statusFilter: "verifying"}).active.order, verifier);
  const empty = list({query: "AC-15", statusFilter: "verifying"});
  assert.equal(empty.active, undefined);
  assert.ok(empty.options.some(option => option.status === "verifying" && option.count === 0));
  assert.deepEqual(list({showHistory: true, selectedId: writer.order_id}).visible.map(item => item.order), [previous]);
  assert.equal(list({query: "归档的目标"}).visible.length, 0);
  assert.equal(list({showHistory: true, query: "归档的目标"}).active.order, previous);
  assert.deepEqual(batch.view.work_orders, [previous, writer, verifier]);
});

test("empty or newly confirmed batches never select an older blocked order", () => {
  assert.match(render(WorkOrdersView, {detail: null}), /选择一个项目会话/);
  assert.match(render(WorkOrdersView, {detail}), /尚未生成工单.*回到对话/s);
  for (const overrides of [{current_order_ids: []}, {current_order_ids: undefined, events: [{event_type: "plan.confirmed"}]}]) {
    const html = render(WorkOrdersView, {detail: {...batch, ...overrides}});
    assert.match(html, /本轮尚未派工.*查看历史工单/s);
    assert.doesNotMatch(html, /id="order-detail"|旧错误|<progress/);
  }
});

test("only a current blocked QA order with a valid recovery offer appears as ready", () => {
  const stopped = {...verifier, status: "blocked", blocked_reason: "模型启动错误"};
  const paused = {...batch, executing: false, running: false, resume_available: true, verification_resume: {key: "private-key"},
    view: {...batch.view, status: "blocked", work_orders: [{...stopped, order_id: "old-qa"}, writer, stopped]}};
  const html = render(WorkOrdersView, {detail: paused});
  assert.match(html, /去对话继续验收.*待验收（1）.*上次验收未启动.*模型启动错误/s);
  const report = render(WorkOrdersView, {detail: {...paused, verification_resume: {key: "private-key", reason: "report"}}});
  assert.match(report, /上次 QA 报告无效 · 查看原始错误/);
  assert.doesNotMatch(report, /上次验收未启动|private-key/);
  assert.doesNotMatch(html, /private-key|已阻断|type="submit"/);
  assert.equal(workOrderList(paused, {showHistory: true}).active.status, "blocked");
  assert.equal(workOrderList(paused, {statusFilter: "ready"}).active.order, stopped);
  for (const props of [{features: {qa_enabled: false}}, {detail: {...paused, candidate_changed: true}},
    {detail: {...paused, running: true}}, {detail: {...paused, workspace_busy: true}}, {detail: {...paused, session_state: "archived"}}]) {
    const stale = render(WorkOrdersView, {detail: paused, ...props});
    assert.doesNotMatch(stale, /去对话继续|待验收|上次验收未启动/);
    assert.match(stale, /已阻断.*阻断说明.*模型启动错误/s);
  }
});

test("the PM, board, inspector and QA task agree throughout a recovery without erasing the audit history", () => {
  const qa = {...verifier, project_id: "main", base_snapshot: "abc", status: "blocked", blocked_reason: "上次报告未解析"};
  const state = {...batch, running: false, executing: false, resume_available: true,
    verification_resume: {key: "private-key", reason: "report"},
    events: [{seq: 1, project_id: "main", actor: "qa", event_type: "work.blocked", created_at: project.created_at,
      payload: {order_id: qa.order_id, reason: qa.blocked_reason}}],
    view: {...batch.view, status: "blocked", current_snapshot: "abc", work_orders: [previous, writer, qa]}};
  const drawer = (inspectedMember = "", features) => render(RightDrawer, {detail: state, inspectedMember, features, activeBotId: "pm", open: true});
  const board = features => render(CollaborationBoard, {detail: state, projects: [project], connected: true, features});
  assert.match(board(), /可继续验收.*去对话继续验收.*报告阻塞.*上次报告未解析/s);
  assert.match(drawer(), /可继续验收.*测试工程师.*待验收/s);
  assert.match(drawer("member:qa"), /待验收.*查看上次受阻原因.*上次报告未解析/s);
  assert.match(chat(state, "qa"), /待验收.*查看上次受阻原因/s);
  for (const features of [{qa_enabled: false}, {work_orders_enabled: false}]) {
    assert.doesNotMatch(board(features), /去对话继续验收|可继续验收/);
    assert.match(drawer("member:qa", features), /已阻断.*阻断原因/s);
  }
  Object.assign(state, {executing: true, running: true, resume_available: false, verification_resume: undefined});
  state.verification_preparation = {order_id: qa.order_id, attempt_id: qa.attempt_id, spec_version: 3,
    snapshot: "abc", after_seq: 1, created_at: project.created_at};
  for (const page of [board(), drawer(), drawer("member:qa"), chat(state), chat(state, "qa"), render(WorkOrdersView, {detail: state})]) {
    assert.match(page, /正在准备验收/);
    assert.doesNotMatch(page, /去对话继续验收|已阻断|当前流程受阻|工单受阻|step-pill--bad|单阻塞|PM 实时进度|private-key/);
  }
  assert.match(sidebar(state), /PM 已收到请求，正在核对验收条件/);
  assert.match(board(), /报告阻塞.*上次报告未解析/s);
  assert.equal(workOrderList(state, {}).next, "");
  state.events.push({seq: 2, actor: "pm", project_id: "main", event_type: "baseline.recheck_started", created_at: project.created_at,
    payload: {source_run_id: "orig", spec_version: 3, candidate_snapshot: "abc"}});
  for (const page of [board(), drawer(), drawer("member:qa"), chat(state, "qa"), render(WorkOrdersView, {detail: state})]) {
    assert.match(page, /基线复测中/);
    assert.doesNotMatch(page, /去对话继续验收|已阻断|当前流程受阻|工单受阻|private-key/);
  }
  assert.match(board(), /报告阻塞.*上次报告未解析/s);
  const stale = render(WorkOrdersView, {detail: {...state, verification_resume: {key: "stale-key"}}});
  assert.match(stale, /基线复测中 · 查看上次受阻原因/);
  assert.doesNotMatch(stale, /上次验收未启动|去对话继续验收|stale-key/);
  assert.equal(qa.status, "blocked");
  state.candidate_changed = true;
  assert.match(board(), /已阻断.*工单受阻/s);
  assert.match(drawer("member:qa"), /已阻断.*阻断原因/s);
  state.candidate_changed = false;
  state.view.status = "execution";
  Object.assign(qa, {status: "in_progress", blocked_reason: "", attempt_id: "new"});
  state.events.push({seq: 3, actor: "pm", project_id: "main", event_type: "project.resumed", created_at: project.created_at,
    payload: {phase: "verification", order_ids: [qa.order_id], snapshot: "abc"}});
  assert.match(board(), /独立验收中.*继续验收.*开发改动已保留.*报告阻塞/s);
  assert.match(drawer(), /独立验收中/);
});

test("historical details do not inherit the current brief or checks for a reused member and spec", () => {
  const reviewed = {...batch, view: {...batch.view, latest_review: {spec_version: 3,
    criteria_statuses: [{criterion_id: "AC-01", status: "verified", assurance: "independent"}]}}};
  const html = render(WorkOrderDetail, {detail: reviewed, order: previous, status: "blocked", historical: true});
  assert.match(html, /历史工单.*历史阻断说明.*旧错误.*归档的目标.*验证要求 1/s);
  assert.doesNotMatch(html, /实现按钮|独立验证通过/);
  const current = render(WorkOrderDetail, {detail: reviewed, order: writer, status: writer.status});
  assert.match(current, /独立验证通过.*实现按钮.*part-9\.tsx.*复制编号.*隔离环境.*npm test.*styles\/global.css/s);
});

test("the latest delivery keeps both check streams, prior attempts and unresolved issues", () => {
  const record = {order_id: writer.order_id, attempt_id: "writer-attempt-1", summary: "首次交付", changed_files: ["first.ts"],
    unresolved_issues: [], self_check_commands: []};
  const retry = {...record, attempt_id: writer.attempt_id, summary: "修订交付", unresolved_issues: ["待修正布局"],
    self_check_commands: [{command: "npm test", environment: "isolated", exit_code: 2, stdout_excerpt: "start", stderr_excerpt: "failure"}]};
  const html = render(WorkOrderDetail, {detail: {...batch, deliverables: [record, retry]}, order: writer, status: writer.status});
  assert.match(html, /最新交付.*writer-attempt-2.*修订交付.*未决事项.*待修正布局.*0 \/ 1 条成功.*start.*failure.*历次交付.*writer-attempt-1.*首次交付/s);
  assert.equal(html.match(/修订交付/g)?.length, 1);
});

test("a rework grant remains explicit and is suppressed when the reviewed candidate changes", () => {
  const rework = {...batch, running: false, executing: false, extra_rework_order_ids: [writer.order_id],
    view: {...batch.view, status: "blocked", current_snapshot: "candidate", latest_review: {snapshot_hash: "candidate",
      review_id: "report", verdict: "blocked", rework_instructions: [{order_id: writer.order_id, reason: "核对布局"}]}}};
  assert.match(render(WorkOrdersView, {detail: rework}), /追加返工.*核对布局.*确认追加并复验/s);
  assert.doesNotMatch(render(WorkOrdersView, {detail: {...rework, candidate_changed: true}}), /追加返工/);
  assert.doesNotMatch(render(WorkOrdersView, {detail: {...rework, running: true}}), /追加返工/);
});

test("long numeric assignee IDs stay available in permissions without an invalid member number", () => {
  const instance_id = "implementer-" + "8".repeat(350);
  const html = render(WorkOrderDetail, {detail: batch, order: {...writer, instance_id}, status: writer.status});
  assert.doesNotMatch(html, /Infinity号/);
  assert.ok(html.includes(instance_id + " · 开发工程师"));
});

test("a prepared redispatch keeps the previous failure available without a new blocking alert", () => {
  const retry = {...batch, running: false, executing: false, current_order_ids: [previous.order_id],
    redispatch: {key: "hidden-redispatch-key"}, dispatch_issue: "缺少写入范围",
    view: {...batch.view, status: "blocked", work_orders: [previous]}};
  const html = render(WorkOrdersView, {detail: retry});
  assert.match(html, /去对话确认派工.*上次受阻（1）.*原工单只读.*旧错误/s);
  assert.doesNotMatch(html, /已阻断|hidden-redispatch-key/);
  assert.match(sidebar(retry), /data-tone="waiting">上次受阻.*旧错误/s);
  const earlier = {...previous, order_id: "archived-order"};
  const withHistory = {...retry, view: {...retry.view, work_orders: [earlier, previous]}};
  const history = workOrderList(withHistory, {showHistory: true});
  assert.equal(history.active.order, earlier);
  assert.equal(history.active.status, "blocked");
  assert.equal(workOrderList(retry, {features: {qa_enabled: false}}).active.status, "blocked");
  const changed = render(WorkOrdersView, {detail: {...retry, candidate_changed: true}});
  assert.match(changed, /已阻断.*阻断说明.*旧错误/s);
  assert.doesNotMatch(changed, /上次受阻|去对话确认派工/);
});

test("a changed candidate keeps a real block visible and does not imply a prior acceptance", () => {
  const changed = {...batch, candidate_changed: true, running: false, executing: false,
    view: {...batch.view, status: "blocked", work_orders: [writer, {...verifier, status: "blocked"}]}};
  const html = render(WorkOrdersView, {detail: changed});
  assert.match(html, /orders-phase" data-state="blocked">已阻断 · 文件已变更.*已验收 <b>0/s);
  assert.doesNotMatch(html, /上次验收|需重新核验/);
  const accepted = {...changed, view: {...changed.view, status: "completed", work_orders: [{...writer, status: "accepted"}]}};
  assert.match(render(WorkOrdersView, {detail: accepted}), /需重新核验.*上次验收 <b>1/s);
});

test("the order's policy defaults and empty scopes agree with the execution ledger", () => {
  const permissions = overrides => render(WorkOrderDetail, {detail: batch, order: {...writer, ...overrides}, status: writer.status});
  const defaults = permissions({allowed_commands: null, allowed_environments: null, read_scope: null});
  assert.match(defaults, /按宿主策略限制.*按宿主策略逐条检查.*项目可见文件/s);
  const none = permissions({allowed_commands: [], allowed_environments: [], read_scope: []});
  for (const label of ["允许的执行环境", "允许的命令", "读取范围"]) assert.ok(none.includes(label + "</dt><dd>无</dd>"));
  assert.doesNotMatch(none, /按宿主策略|项目可见文件/);
  assert.doesNotMatch(permissions({allowed_tools: ["read_file"]}), /npm test|按宿主策略逐条检查/);
});
