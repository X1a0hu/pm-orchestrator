import assert from "node:assert/strict";
import test from "node:test";
import {fileURLToPath} from "node:url";
import {createElement} from "react";
import {renderToStaticMarkup as render} from "react-dom/server";
import {createServer} from "vite";

const vite = await createServer({
  root: fileURLToPath(new URL("..", import.meta.url)), configFile: false,
  server: {middlewareMode: true, hmr: false, ws: false, watch: null}, optimizeDeps: {noDiscovery: true},
});
const {SpecView, specSelection} = await vite.ssrLoadModule("/src/components/SpecView.tsx");
const {specRows, filterSpecRows} = await vite.ssrLoadModule("/src/components/SpecRecords.tsx");
await vite.close();

const page = (detail, features) => render(createElement(SpecView, {detail, features, onOpenPm() {}, onEvidence() {}}));
const clauses = Array.from({length: 10}, (_, i) => ({
  clause_id: "C-" + (i + 1), title: "服务条款" + (i + 1), owner_instance_id: "backend", required_reviewers: ["qa"],
  details: "说明".repeat(140) + "历史记录持久化", related_criteria_ids: ["AC-" + (i + 1)],
}));
const acceptance_criteria = Array.from({length: 15}, (_, i) => ({
  id: "AC-" + (i + 1), description: "查询条件" + (i + 1), verifiable_by: "轮换浏览器缓存", mandatory: i < 12,
}));
const current = {
  version: 2, status: "blocked", summary: "当前摘要", clauses, acceptance_criteria, revision_reason: "复核数据范围",
  blocked_reason: "缺少合法的输入示例", user_decisions_needed: ["是否允许空查询？"],
  contracts: [{contract_id: "api.search", title: "搜索接口", spec_summary: "路径和响应", provider_instance_id: "backend",
    consumer_instance_ids: ["frontend"], examples: [
      {kind: "normal", name: "带参数", request_or_input: {q: "alpha"}, expected_output: {code: 200}, notes: "分页返回"},
      {kind: "error", name: "空参数", request_or_input: {}, expected_output: {code: 400}, notes: "拒绝空值"},
    ]}],
  preservation_contract: {preserved_interfaces: ["旧版查询"], preserved_behaviors: ["排序"], allowed_changes: ["外观"],
    baseline_checks: ["单元测试"], regression_checks: ["集成测试"]},
  contract_paths: ["src/schemas/**"], shared_file_owners: {"src/types.ts": "frontend"},
};
const old = {...current, version: 1, summary: "旧摘要", revision_reason: "旧版说明", blocked_reason: "旧版问题",
  user_decisions_needed: ["上次确认事项"], clauses: [{...clauses[0], owner_instance_id: "docs"}]};
const review = {spec_version: 2, role_id: "qa", round_number: 3, reviewer_instance_id: "qa", clause_feedbacks: [
  {clause_id: "C-1", decision: "object", basis_or_conflict: "缺少默认页码", consequence: "翻页出错", resolution_condition: "补齐边界"},
  {clause_id: "C-10", decision: "approve", basis_or_conflict: "已明确接口", consequence: "", resolution_condition: ""},
]};
const detail = {title: "查询服务", workspace_path: "/repo/demo", workflow: {mode: "execute", plan: null},
  view: {project_id: "p", current_spec_version: 2, work_orders: [], status: "blocked"}, specs: [current, old],
  brief: {change_intent: "refactor", selected_members: [{role_id: "implementer", instance_id: "frontend", deliverable_owner_for: ["AC-1"]}]},
  spec_reviews: {"2": [review, {...review, spec_version: 1}], "1": []}};
const records = (spec = current, historical = false) => specRows({detail, spec, historical}, () => {});

test("selected version controls summary, objections and the full set of expandable clauses", () => {
  const html = page(detail);
  assert.match(html, /统一方案 v2.*已阻断.*代码重构.*当前摘要/s);
  assert.match(html, /切换方案版本.*v2 · 已阻断 · 当前.*v1 · 已阻断/s);
  assert.match(html, /缺少合法的输入示例.*是否允许空查询.*去对话答复.*复核数据范围/s);
  assert.match(html, /验收项<span>15.*评审意见<span>2.*查看 1 条异议/s);
  assert.equal((html.match(/<details class="spec-record"/g) ?? []).length, 10);
  assert.match(html, /搜索条款.*历史记录持久化.*定向评审者.*测试工程师.*查看验收项 AC-1/s);
  assert.doesNotMatch(html, /旧摘要|旧版问题|上次确认事项|<table/);
  assert.equal(specSelection(detail, 1).historical, true);
  assert.equal(specSelection(detail, 89).spec, current);
  assert.equal(specSelection({...detail, view: {...detail.view, current_spec_version: 1}}, null).spec, old);
  assert.equal(specSelection({...detail, view: {...detail.view, current_spec_version: undefined}}, null).spec, current);
  assert.deepEqual(detail.specs.map(s => s.version), [2, 1]);
});

test("a blocked project can retain a locked spec, while archived records never point to current actions", () => {
  const locked = {...current, status: "locked", blocked_reason: "", user_decisions_needed: []};
  const html = page({...detail, specs: [locked], spec_reviews: {}});
  assert.match(html, /已锁定.*项目已阻断.*查看证据.*回到对话/s);
  assert.doesNotMatch(html, /方案阻断原因|切换方案版本/);
  const archived = page({...detail, specs: [old]});
  assert.match(archived, /历史方案 v1.*当时的阻断原因.*旧版问题.*上次确认事项/s);
  assert.doesNotMatch(archived, /项目已阻断|代码重构|去对话答复|查看证据|回到对话/);
});

test("the spec page honors current feature switches even if it still has an earlier recovery offer", () => {
  const ready = {...detail, mode: "live", session_state: "active", workflow: {mode: "execute", plan: {}},
    view: {...detail.view, pending_approvals: []}, resume_available: true,
    specs: [{...current, status: "locked", blocked_reason: "", user_decisions_needed: []}],
    verification_resume: {key: "key", reason: "report"}};
  assert.match(page(ready), /去对话继续验收/);
  for (const features of [{qa_enabled: false}, {work_orders_enabled: false}]) {
    assert.doesNotMatch(page(ready, features), /去对话继续验收/);
    assert.match(page(ready, features), /项目已阻断.*回到对话/s);
  }
});

test("the current spec acknowledges preparation only until the next execution update", () => {
  const qa = {project_id: "p", role_id: "qa", order_id: "q", attempt_id: "try", phase: "verification",
    spec_version: 2, base_snapshot: "candidate", status: "blocked"};
  const state = {...detail, executing: true, running: true, current_order_ids: ["q"],
    view: {...detail.view, current_snapshot: "candidate", work_orders: [qa]},
    specs: [{...current, status: "locked", blocked_reason: "", user_decisions_needed: []}],
    events: [{project_id: "p", seq: 1, actor: "qa", event_type: "work.blocked", payload: {}}],
    verification_preparation: {order_id: "q", attempt_id: "try", spec_version: 2, snapshot: "candidate",
      after_seq: 1, created_at: "2026-01-01T00:00:00Z"}};
  assert.match(page(state), /已锁定.*正在准备验收/s);
  assert.doesNotMatch(page(state), /项目已阻断|去对话继续验收/);
  state.events.push({project_id: "p", seq: 2, actor: "system", event_type: "project.error", payload: {}});
  assert.match(page(state), /项目已阻断/);
});

test("complete identifiers and related identifiers match exactly, while descriptions and people remain searchable", () => {
  const {clauses, criteria, reviews} = records();
  const ids = (rows, query, filter = "") => filterSpecRows(rows, query, filter).map(r => r.id);
  assert.deepEqual(ids(clauses, " ac-1 "), ["C-1"]);
  assert.deepEqual(ids(criteria, "C-1"), ["AC-1"]);
  assert.deepEqual(ids(criteria, "AC-1"), ["AC-1"]);
  assert.deepEqual(ids(clauses, "测试工程师", "object"), ["C-1"]);
  assert.deepEqual(ids(clauses, "查询条件2"), ["C-2"]);
  assert.deepEqual(ids(criteria, "前端开发"), ["AC-1"]);
  assert.deepEqual(ids(criteria, "轮换浏览器缓存", "optional"), ["AC-13", "AC-14", "AC-15"]);
  assert.deepEqual(ids(criteria, "服务条款", "required"), clauses.flatMap(row => row.related));
  assert.deepEqual(ids(reviews, "补齐边界"), ["C-1"]);
  assert.deepEqual(ids(reviews, "翻页", "approve"), []);
  assert.deepEqual(ids(reviews, "C-10"), ["C-10"]);
  assert.deepEqual(ids(clauses, "未知关键字"), []);
});

test("objections and acceptance methods retain the reviewer, condition and actual owners from that version", () => {
  const {criteria, reviews} = records();
  assert.match(render(criteria[0].body), /验收方法.*轮换浏览器缓存.*交付负责人.*前端开发.*条款负责人.*后端开发.*查看条款 C-1/s);
  assert.match(render(criteria[0].badge), /必选/);
  assert.match(render(criteria.at(-1).badge), /可选/);
  assert.match(reviews[0].meta, /测试工程师 · 第 3 轮/);
  assert.match(render(reviews[0].body), /查看条款 C-1.*可能后果.*翻页出错.*解除条件.*补齐边界/s);
  assert.doesNotMatch(render(reviews[1].body), /已满足|解除条件/);
  const past = records(old, true);
  assert.equal(past.reviews.length, 0);
  assert.match(render(past.criteria[0].body), /文档工程师/);
  assert.doesNotMatch(render(past.criteria[0].body), /交付负责人|前端开发/);
});

test("contract examples, preservation checks, shared writers and contract paths are independently searchable", () => {
  const {contracts} = records();
  assert.equal(contracts.length, 4);
  const result = (query, kind) => render(filterSpecRows(contracts, query, kind)[0].body);
  assert.match(result("ALPHA", "interface"), /提供方.*后端开发.*消费方.*前端开发.*正常样例.*分页返回.*200.*异常样例.*拒绝空值.*400/s);
  assert.match(result("排序", "preservation"), /旧版查询.*排序.*外观.*单元测试.*集成测试/s);
  assert.ok(result("schemas", "path").includes("src/schemas"));
  assert.match(result("types.ts", "shared"), /唯一写入负责人.*前端开发/s);
});

test("an unconfirmed plan remains distinct from signed versions and keeps internal fields private", () => {
  const plan = {revision: 8, token: "private-token", snapshot: "private-revision", content: "## 方案初稿\n![图](https://example.org/media.png)",
    write_scope: ["client/**"], dispatch_preview: {context_key: "private-dispatch"}};
  const planning = {...detail, view: {...detail.view, status: "plan"}, workflow: {mode: "plan", plan}};
  const html = page(planning);
  assert.match(html, /计划草稿.*第 8 版.*回到对话.*方案初稿.*计划写入范围.*client/s);
  assert.doesNotMatch(html, /private-|<img|example.org|当前摘要|已阻断.*代码重构|查看证据/);
  const longPlan = {...plan, content: "```js\nconst name = 10;\n```\n\n| 名称 | 值 |\n| --- | --- |\n| name | 10 |"};
  const formatted = page({...planning, workflow: {mode: "plan", plan: longPlan}});
  assert.match(formatted, /<pre tabindex="0" role="region" aria-label="代码块".*const name/i);
  assert.match(formatted, /class="message-table" tabindex="0" role="region" aria-label="表格".*<table>/i);
  assert.equal(specSelection(planning, 2).historical, true);
  assert.doesNotMatch(page({...detail, workflow: {mode: "execute", plan}}), /计划草稿|方案初稿|private-/);
  assert.match(page({...detail, specs: []}), /尚未生成统一方案.*回到对话/s);
  assert.match(page(null), /选择一个项目会话/);
});
