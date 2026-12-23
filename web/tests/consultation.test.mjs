import assert from "node:assert/strict";
import test from "node:test";
import {fileURLToPath} from "node:url";
import {createElement} from "react";
import {renderToStaticMarkup} from "react-dom/server";
import {createServer} from "vite";

const vite = await createServer({root: fileURLToPath(new URL("..", import.meta.url)), configFile: false,
  server: {middlewareMode: true, hmr: false, ws: false, watch: null}, optimizeDeps: {noDiscovery: true}});
const {consultationRounds, matchingAdvisors, mentionAt, selectableRoles, selectionLabel, toggleSelection} =
  await vite.ssrLoadModule("/src/utils/consultation.ts");
const {ConsultationCard} = await vite.ssrLoadModule("/src/components/ConsultationCard.tsx");
const {ModelDialog} = await vite.ssrLoadModule("/src/components/ModelPicker.tsx");
const {TurnQueue} = await vite.ssrLoadModule("/src/components/TurnQueue.tsx");
const {ChatStage} = await vite.ssrLoadModule("/src/components/ChatStage.tsx");
const {createProject, sendDialog} = await vite.ssrLoadModule("/src/api/client.ts");
await vite.close();
const roles = [{id: "pm"}, {id: "ui"}, {id: "architect"}, {id: "data-tools", name: "数据分析师"}];
const team = [{role_id: "ui", backend: "antigravity", model: "gemini-configured"},
  {role_id: "architect", backend: "codex", model: "saved-model"}];
const event = (event_type, actor = "pm", payload = {}) => ({event_type, actor, payload});
const marker = (message_id, requested_by = "user") => event("conversation.consulting", "pm", {message_id, requested_by, members: team});
const started = event("conversation.started");
const first = [started, marker("question-1"), event("consult.started", "ui", {excerpt: "问题"}),
  event("consult.started", "architect", {excerpt: "问题"}), event("consult.completed", "architect", {excerpt: "架构答复"})];
const render = (component, props) => renderToStaticMarkup(createElement(component, props));

test("only completing an eligible mention addresses someone, including Chinese names and fullwidth input", () => {
  for (const text of ["me@example.com", "src/@lib/example", "@ui 已结束", "调用@api", "@a/b"]) {
    assert.equal(mentionAt(text, text.length), undefined);
  }
  assert.equal(mentionAt("@abcdef", 4), undefined);
  assert.deepEqual(mentionAt("看一下\n＠设计", 7), {start: 4, end: 7, query: "设计"});
  assert.deepEqual(mentionAt("@UI", 3), {start: 0, end: 3, query: "ui"});
  const members = selectableRoles(roles);
  assert.deepEqual(matchingAdvisors(members, ["architect"], "").map(m => m.id), ["ui", "data-tools"]);
  for (const [query, expected] of [["设计", "ui"], ["数据", "data-tools"], ["arch", "architect"]]) {
    assert.equal(matchingAdvisors(members, undefined, query)[0].id, expected);
  }
});

test("automatic, only PM and selected members are distinct even at the configured limit", () => {
  assert.equal(selectionLabel(undefined), "PM 按需邀请");
  assert.equal(selectionLabel([]), "仅 PM 回答");
  assert.equal(toggleSelection(undefined, "ui", 0), undefined);
  const selected = toggleSelection([], "ui", 1);
  assert.deepEqual(selected, ["ui"]);
  assert.deepEqual(toggleSelection(selected, "architect", 1), ["ui"]);
  assert.deepEqual(toggleSelection(selected, "architect", 2), ["ui", "architect"]);
  assert.equal(toggleSelection(selected, "ui", 1), undefined);
});

test("ordered independent responses stay attached to the right question across cancellation, paging and replay", () => {
  const live = consultationRounds(first, true).get("question-1");
  assert.deepEqual(live.members.map(m => m.state), ["asking", "replied"]);
  assert.match(render(ConsultationCard, {round: live}), /点名咨询.*1\/2 已回复.*界面设计师.*gemini-configured.*咨询中.*架构答复/s);
  const replay = consultationRounds([...first.slice(1), event("conversation.stopped"), started, marker("question-2", "pm"),
    event("consult.started", "consult:ui", {excerpt: "独立提问"}), event("harness.activity", "consult:ui", {summary: "private"}),
    event("consult.completed", "ui", {excerpt: "另一轮答复", memory: "private"})], true);
  assert.deepEqual(replay.get("question-1").members.map(m => m.state), ["interrupted", "replied"]);
  assert.deepEqual(replay.get("question-2").members.map(m => m.state), ["replied", "waiting"]);
  assert.equal(replay.get("question-1").members[1].answer, "架构答复");
  const html = render(ConsultationCard, {round: replay.get("question-2")});
  assert.match(html, /PM 发起咨询.*独立提问.*另一轮答复/s);
  assert.doesNotMatch(html, /private|架构答复|再次点名/);
  assert.equal(consultationRounds([event("consult.started", "ui")], true).size, 0);
  assert.equal(consultationRounds([...first, event("conversation.completed")], true).get("question-1").members[0].state, "interrupted");
});

test("the card renders public excerpts as text and never falls back to attachments, errors or the current engine", () => {
  const rounds = consultationRounds([started, marker("q"), event("consult.started", "ui", {excerpt: "secret"}),
    event("consult.completed", "ui", {excerpt: "secret", excerpt_omitted: "attachments"}),
    event("consult.failed", "architect", {reason: "timeout", error: "secret"})], false);
  const html = render(ConsultationCard, {round: rounds.get("q"), onInvite() {}});
  assert.match(html, /再次点名.*未保存咨询摘录.*追问界面设计师.*等待回复超时/s);
  assert.doesNotMatch(html, /secret/);
  const limited = consultationRounds([...first, event("consult.failed", "ui", {reason: "rate_limit", error: "secret"})], false);
  assert.equal(limited.get("question-1").members[0].answer, "服务商限流，请稍后再试。");
  const completed = consultationRounds([...first, event("consult.completed", "ui", {excerpt: "<a>外部文字<\/a>"})], false);
  assert.match(render(ConsultationCard, {round: completed.get("question-1")}), /&lt;a&gt;外部文字/);
});

test("per-consultant settings inherit the role model, with dedicated ids separated from implementation", () => {
  const config = {default_backend: "codex", default_model: "fallback", role_bindings: {ui: {backend: "custom_api", model: "writer"}}};
  const dialog = render(ModelDialog, {engines: null, roles, config, initialRole: "consult:ui", session: true});
  assert.match(dialog, /仅用于只读咨询.*value="role:consult:ui" selected="">界面设计师 · 顾问.*沿用角色 · Custom API · writer/s);
  assert.equal(dialog.match(/value="role:consult:ui"/g).length, 1);
  assert.equal(dialog.match(/value="role:ui"/g).length, 1);
  assert.doesNotMatch(dialog, /role:consult:pm/);
});

test("the timeline shows each round after its own user message, with one-click follow-up and a live-only picker", () => {
  const harness_config = {default_backend: "codex", role_bindings: {ui: {backend: "codex", model: "new-config"}}};
  const props = {roles, config: {workspace: "/tmp", llm: {configured: true}}, activeBotId: "pm", engines: {harnesses: []},
    detail: {view: {project_id: "x", status: "chat", work_orders: [], pending_approvals: []}, harness_config,
      mode: "live", workflow: {mode: "chat", consultants: []}, events: first, specs: [], messages: [
        {message_id: "question-1", content: "用户问题", role: "user", actor: "user", metadata: {}},
        {message_id: "answer", content: "汇总结论", role: "pm", actor: "pm", metadata: {}}]}};
  const html = render(ChatStage, props);
  assert.match(html, /用户问题.*点名咨询.*再次点名.*gemini-configured.*已中断.*架构答复.*汇总结论.*点名咨询 · PM 按需邀请/s);
  assert.doesNotMatch(html, /new-config/);
  assert.doesNotMatch(render(ChatStage, {...props, detail: {...props.detail, mode:"demo", events: []}}), /点名咨询/);
});

test("queue receipts and both entry points preserve recipients without turning messages into execution", async t => {
  const requests = [];
  t.mock.method(globalThis, "fetch", async (url, init) => {
    requests.push({url, body: JSON.parse(init.body)});
    return Response.json({});
  });
  await createProject({mode: "live", workflow: "assistant", user_request: "第一轮", consultants: ["ui"]});
  await sendDialog("a", {mode: "chat", text: "第二轮", attachments: [], consultants: []});
  const item = {queued_id: "q".repeat(16), text: "排队", mode: "plan", consultants: ["architect", "ui"]};
  await sendDialog("a", {...item, queue_action: "add", workspace: "/w", created_at: "v"});
  assert.deepEqual(requests.map(r => r.url), ["/api/projects", "/api/projects/a/turn", "/api/projects/a/queue"]);
  assert.deepEqual(requests.map(r => r.body.consultants), [["ui"], [], ["architect", "ui"]]);
  assert.ok(requests.every(r => !r.body.auto_execute));
  assert.match(render(TurnQueue, {queue: [item]}), /系统架构师、界面设计师/);
});
