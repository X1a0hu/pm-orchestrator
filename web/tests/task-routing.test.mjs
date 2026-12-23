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
const { modelLabel, engineLabel, routingSummary } = await vite.ssrLoadModule("/src/utils/format.ts");
const { updateModel, updateTier } = await vite.ssrLoadModule("/src/utils/modelConfig.ts");
const { ModelDialog } = await vite.ssrLoadModule("/src/components/ModelPicker.tsx");
const { NewProjectDialog } = await vite.ssrLoadModule("/src/components/NewProjectDialog.tsx");
const { TaskContent } = await vite.ssrLoadModule("/src/components/TaskContent.tsx");
const { ExecutionLedger } = await vite.ssrLoadModule("/src/components/ExecutionLedger.tsx");
await vite.close();

const config = {default_backend: "custom_api", default_model: "base", role_bindings: {}};
const deep = updateTier(config, "deep", "codex", "expert", {effort: "xhigh", service_tier: "priority"});

test("a saved Antigravity variant supplies its level while other engines retain their independent tuning", () => {
  for (const [name, level] of [["gemini-4-neon-xhigh", "xhigh"], ["claude-sonnet-5-5-medium", "medium"]]) {
    const saved = updateModel(config, "review", "antigravity", name, {effort: "max"});
    const html = renderToStaticMarkup(createElement(ModelDialog, {
      engines: {harnesses: [{backend: "antigravity", authenticated: true}]}, config: saved,
      roles: [], initialRole: "review", session: true, running: false,
    }));
    assert.match(html, /aria-label="模型思考强度" disabled=""/);
    assert.ok(html.includes(level + "（随模型）"));
    assert.doesNotMatch(html, /value="max"/);
    assert.equal(modelLabel(null, saved, "review"), "Antigravity · " + name);
    assert.equal(saved.role_bindings.review.effort, "max");
    assert.equal(modelLabel(null, updateModel(config, "qa", "custom_api", name, {effort: "max"}), "qa"),
      "Custom API · " + name + " · max");
  }
  const manual = updateModel(config, "review", "antigravity", "manual-model", {effort: "max"});
  assert.equal(modelLabel(null, manual, "review"), "Antigravity · manual-model · max");
});

test("inherited Codex labels use host role caps, explicit assignments retain their requested effort", () => {
  const status = {harnesses: [], codex_effort_caps: {docs: "medium", implementer: "high"}};
  const inherited = {...deep, default_backend: "codex", default_effort: "xhigh"};
  assert.equal(modelLabel(status, inherited, "docs"), "Codex · base · 角色上限 medium");
  assert.equal(modelLabel(status, inherited, "implementer"), "Codex · base · 角色上限 high");
  assert.equal(modelLabel(status, inherited, "docs", "author", "deep"), "Codex · expert · xhigh · Fast");
  assert.equal(modelLabel(status, inherited, "pm"), "Codex · base · xhigh");
});

test("task bindings are opt-in, removable, and distinct from roles or instances with similar names", () => {
  assert.equal(engineLabel(deep), "混合引擎");
  assert.equal(config.tier_bindings, undefined);
  assert.equal(modelLabel(null, deep, "implementer", "one", "deep"), "Codex · expert · xhigh · Fast");
  assert.equal(modelLabel(null, deep, "implementer", "one", "fast"), "Custom API · base");
  const role = updateModel(deep, "deep", "antigravity", "role");
  const member = updateModel(role, "one", "custom_api", "instance");
  assert.equal(modelLabel(null, role, "deep", "one", "deep"), "Antigravity · role");
  assert.equal(modelLabel(null, member, "deep", "one", "deep"), "Custom API · instance");
  assert.equal(modelLabel(null, updateModel(deep, "", "codex", "default"), "docs", "two", "deep"),
    "Codex · expert · xhigh · Fast");
  const next = updateTier(member, "deep", "antigravity", "new");
  assert.deepEqual(next.tier_bindings.deep, {backend: "antigravity", model: "new"});
  assert.deepEqual(next.role_bindings, member.role_bindings);
  assert.deepEqual(updateTier(deep, "deep", ""), config);
});

test("model settings list all task presets and the live project dialog flags an unavailable preset engine", () => {
  const engines = {harnesses: [{backend: "custom_api", authenticated: true, available: true}], defaults: deep};
  const html = renderToStaticMarkup(createElement(ModelDialog, {
    engines: null, config: deep, roles: [{id: "deep"}], initialRole: "deep", session: true,
  }));
  assert.match(html, /按任务档位.*tier:fast.*tier:balanced.*tier:deep.*已指定.*role:deep/s);
  const create = renderToStaticMarkup(createElement(NewProjectDialog, {open: true, engines, config: {workspace: "/p"}}));
  assert.match(create, /1 个任务档位/);
  assert.match(create, /尚未就绪.*Codex/);
});

test("preview and current members have a single editable target and inherit the selected tier until overridden", () => {
  const members = [
    {instance_id: "qa", role_id: "qa"},
    {instance_id: "first", role_id: "implementer", routing_tier: "fast"},
    {instance_id: "second", role_id: "implementer", routing_tier: "deep"},
    {instance_id: "first", role_id: "implementer", routing_tier: "deep"},
  ];
  const render = draft => renderToStaticMarkup(createElement(ModelDialog, {
    engines: null, config: draft, roles: [{id: "implementer"}, {id: "qa"}], members,
    initialRole: "first", session: true, running: false,
  }));
  const html = render(deep);
  assert.match(html, /按会话成员.*value="role:first" selected="".*value="role:second"/s);
  assert.equal(html.match(/value="role:first"/g).length, 1);
  assert.equal(html.match(/value="role:qa"/g).length, 1);
  assert.match(html, /沿用角色或任务配置 · Codex · expert · xhigh · Fast/);
  const next = updateModel(deep, "first", "custom_api", "selected");
  assert.equal(modelLabel(null, next, "implementer", "first", "deep"), "Custom API · selected");
  assert.equal(modelLabel(null, next, "implementer", "second", "deep"), "Codex · expert · xhigh · Fast");
  assert.match(render(next), /value="role:first" selected="">first · [^<]+ · 已指定/);
});

test("work orders and grants use the pinned attempt, distinguish alternates and hide untrusted markup", () => {
  const order = {order_id: "one", attempt_id: "second", instance_id: "qa", role_id: "qa", spec_version: 1,
    goal: "check", write_scope: [], criteria_ids: [], routing_tier: "deep", task_guidance: "<b>Only this task</b>"};
  const route = {event_type: "work.routed", actor: "qa", payload: {order_id: "one", attempt_id: "second",
    requested_tier: "deep", backend: "codex", model: "verification-only", effort: "high", source: "independent",
    routing_reason: "复杂流程"}};
  const prior = {...route, payload: {...route.payload, attempt_id: "first", model: "previous"}};
  const detail = {specs: [], deliverables: [], view: {}, harness_config: deep, events: [prior, route],
    grants: [{...order, phase: "verification", allowed_tools: ["read_file"], issued_at: "2026-01-01", revoked_at: "date"}]};
  for (const component of [TaskContent, ExecutionLedger]) {
    const html = renderToStaticMarkup(createElement(component, {detail, order}));
    assert.match(html, /建议深入档，采用独立复核备选/);
    assert.match(html, /Codex · verification-only · high/);
    assert.match(html, /复杂流程/);
    assert.doesNotMatch(html, /previous|expert|<b>Only this task/);
    if (component === TaskContent) assert.match(html, /&lt;b&gt;Only this task/);
  }
  const pending = renderToStaticMarkup(createElement(TaskContent, {detail, order: {...order, attempt_id: undefined}}));
  assert.match(pending, /建议深入档/);
  assert.match(pending, /暂无本次派工记录/);
  assert.doesNotMatch(pending, /verification-only|previous|expert/);
  assert.equal(routingSummary({...route, payload: {...route.payload, source: "tier"}}).label, "深入档");
});
