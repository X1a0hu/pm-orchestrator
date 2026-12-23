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
const { EvidenceView } = await vite.ssrLoadModule("/src/components/EvidenceView.tsx");
const { ApprovalList, ChangeList, EvidenceList } = await vite.ssrLoadModule("/src/components/EvidenceRecords.tsx");
const { evidenceOverview } = await vite.ssrLoadModule("/src/utils/evidence.ts");
await vite.close();

const render = (type, props) => renderToStaticMarkup(createElement(type, props));
const renderPage = (detail, features) => render(EvidenceView, {detail, features, onOpenPm() {}, onOrders() {}});

function fixture(size = 1) {
  const rule = i => ({id: "AC-" + i, description: "验收要求 " + i, mandatory: true, verifiable_by: "qa"});
  const criteria = Array.from({length: size}, (_, i) => rule(i + 1));
  const order = {order_id: "task", attempt_id: "try-2", role_id: "qa", instance_id: "qa-worker", spec_version: 3, status: "accepted"};
  const report = {
    project_id: "p", spec_version: 3, snapshot_hash: "snapshot", verdict: "accepted", code_accepted: true,
    summary: "检查完毕", blocking_reasons: [], execution_complete: true, reviewed_attempts: {task: "try-2"},
    criteria_statuses: criteria.map(c => ({criterion_id: c.id, status: "verified", assurance: "independent", notes: "",
      evidence_ids: ["record"]})),
  };
  const record = {
    evidence_id: "record", project_id: "p", role_id: "qa", produced_by: "qa-worker", order_id: "task", attempt_id: "try-2",
    snapshot_hash: "snapshot", artifact_version: "snapshot", spec_version: 3, stale: false, passed: true,
    criteria_ids: criteria.map(c => c.id), summary: "<script>unexpected()</script>", expected_vs_actual: "与预期相符",
    check_kind: "command_verification", test_cases: ["用例甲"],
    commands: [{command: "pytest -q", exit_code: 0, environment: "isolated", snapshot_hash: "snapshot", attempt_id: "try-2"}],
  };
  return {
    mode: "live", session_state: "active", workflow: {mode: "execute", plan: {}}, current_order_ids: ["task"], events: [],
    specs: [{version: 3, acceptance_criteria: criteria}], evidence: [record], deliverables: [],
    view: {project_id: "p", status: "completed", work_orders: [order], current_spec_version: 3, current_snapshot: "snapshot",
      code_accepted: true, latest_review: report, pending_approvals: []},
  };
}

function blocked() {
  const detail = fixture(15);
  detail.evidence = [];
  detail.view.status = "blocked";
  detail.view.code_accepted = false;
  Object.assign(detail.view.work_orders[0], {status: "blocked", blocked_reason: "上次任务返回无效结果"});
  Object.assign(detail.view.latest_review, {verdict: "blocked", code_accepted: false, summary: "仍需核对",
    blocking_reasons: ["缺少 QA 的最终结论", "复核基线", "核对环境"]});
  for (const criterion of detail.view.latest_review.criteria_statuses) {
    Object.assign(criterion, {status: "unverified", assurance: "none", evidence_ids: []});
  }
  return detail;
}

test("a direct criterion link selects AC-1 without matching AC-10 or AC-11", () => {
  const detail = fixture(15);
  const html = render(EvidenceView, {detail, initialCriterion: "AC-1", features: {work_orders_enabled: false}, onOrders() {}});
  assert.match(html, /显示 1 \/ 15.*验收要求 1</s);
  assert.doesNotMatch(html, /验收要求 10|查看工单/);
});

test("current checklist and linked evidence retain human context without injecting markup", () => {
  const detail = fixture();
  const html = renderPage(detail);
  for (const text of ["验收概览", "搜索验收项", "筛选验收项", "验收要求 1", "独立验证通过", "关联证据", "与预期相符", "用例甲", "查看工单"])
    assert.ok(html.includes(text), text);
  assert.ok(html.includes("&lt;script&gt;"));
  assert.ok(!html.includes("<script>"));
  assert.equal(evidenceOverview(detail).passed, 1);
  detail.view.latest_review = null;
  assert.match(renderPage(detail), /验收要求 1/);
  assert.equal(evidenceOverview(detail).pending, 1);
  assert.match(renderPage(null), /暂无验收记录/);
});

test("same-snapshot re-execution or an explicitly empty batch never reuses old results", () => {
  for (const change of [
    detail => {detail.view.work_orders[0].attempt_id = "try-3";},
    detail => {detail.current_order_ids = [];},
    detail => {detail.candidate_changed = true;},
    detail => {detail.view.current_snapshot = "changed";},
    detail => {detail.view.current_spec_version = 4;},
    detail => {delete detail.current_order_ids; detail.events.push({event_type: "plan.confirmed", payload: {}});},
  ]) {
    const detail = fixture();
    change(detail);
    const data = evidenceOverview(detail);
    assert.ok(data.historical);
    assert.ok(data.records[0].history);
    assert.equal(data.passed, 0);
    assert.doesNotMatch(renderPage(detail), /独立验证通过/);
    assert.match(renderPage(detail), /上次终审记录/);
  }
});

test("command verification needs an applicable receipt and respects an actual rerun of the same check", () => {
  const detail = fixture();
  const evidence = detail.evidence[0];
  const [receipt] = evidence.commands;
  const failed = {...receipt, exit_code: 1};
  for (const changes of [null, {exit_code: 1}, {criteria_ids: ["AC-2"]}, {verification_eligible: false},
    {snapshot_hash: "old"}, {attempt_id: "previous"}]) {
    evidence.commands = changes ? [{...receipt, ...changes}] : [];
    assert.equal(evidenceOverview(detail).passed, 0);
  }
  evidence.commands = [failed, {...receipt, command: "pytest -q tests"}];
  assert.equal(evidenceOverview(detail).passed, 0);
  evidence.commands = [failed, receipt];
  assert.equal(evidenceOverview(detail).passed, 1);
  const diagnostic = {...receipt, command: "ls", snapshot_hash: "before"};
  evidence.commands = [diagnostic, receipt];
  assert.equal(evidenceOverview(detail).passed, 1);
  for (const change of [{exit_code: 1}, {attempt_id: "previous"}]) {
    evidence.commands = [{...diagnostic, ...change}, receipt];
    assert.equal(evidenceOverview(detail).passed, 0);
  }
  evidence.commands = [diagnostic, {...receipt, snapshot_hash: "before"}];
  assert.equal(evidenceOverview(detail).passed, 0);
  evidence.commands = [receipt];
  evidence.check_kind = "static_inspection";
  assert.equal(evidenceOverview(detail).passed, 0);
  evidence.commands = [];
  assert.equal(evidenceOverview(detail).passed, 1);
});

test("a current block takes precedence over changed files, a past review or incomplete records", () => {
  const detail = blocked();
  detail.view.latest_review.spec_version = 1;
  detail.view.latest_review.summary = "旧版本摘要";
  const page = renderPage(detail);
  assert.match(page, /data-tone="danger">已阻断<.*本轮尚无终审结果.*上次任务返回无效结果.*上次终审记录.*旧版本摘要/s);
  assert.doesNotMatch(page.split("上次终审记录")[0], /旧版本摘要|需重新验证/);
  detail.candidate_changed = true;
  assert.match(renderPage(detail), /data-tone="danger">已阻断 · 文件已变更</);
  detail.candidate_changed = false;
  detail.view.latest_review.spec_version = 3;
  Object.assign(detail.view.latest_review.criteria_statuses[0], {status: "verified", assurance: "independent"});
  assert.match(renderPage(detail), /data-tone="danger">已阻断<.*缺少可核对的本轮独立验证记录/s);
});

test("missing, unrelated, inconclusive and stale evidence cannot display an independent pass", () => {
  for (const patch of [null, {passed: false}, {inconclusive: true}, {criteria_ids: ["other"]}, {stale: true},
    {spec_version: 2}, {attempt_id: "try-1"}, {order_id: "other"}, {artifact_version: "earlier"}, {produced_by: "other"}]) {
    const detail = fixture();
    if (patch) Object.assign(detail.evidence[0], patch);
    else detail.evidence = [];
    const data = evidenceOverview(detail);
    assert.equal(data.pending, 1);
    assert.equal(data.failed, 0);
    assert.match(renderPage(detail), /证据待核验/);
    assert.doesNotMatch(renderPage(detail), /独立验证通过/);
  }
  const detail = fixture();
  detail.evidence[0].inconclusive = true;
  assert.match(render(EvidenceList, {records: evidenceOverview(detail).records}), /无结论/);
});

test("blocked, verified recovery offers and new failures are distinct across a large checklist", () => {
  const detail = blocked();
  assert.equal(evidenceOverview(detail).pending, 15);
  const html = renderPage(detail);
  for (const text of ["已阻断", "阻断原因", "缺少 QA 的最终结论", "复核基线", "验收要求 15"]) assert.ok(html.includes(text));
  assert.ok(!html.includes("可继续验收"));
  detail.resume_available = true;
  detail.verification_resume = {key: "internal-offer", reason: "report", changed_files: 10, passed_checks: 5, criteria_count: 15};
  const recovery = renderPage(detail);
  assert.match(recovery, /可继续验收/);
  assert.match(recovery, /未能读取有效的 QA 验收报告/);
  assert.match(recovery, /10 个文件的改动和 5 项通过的自测/);
  assert.match(recovery, /上次任务返回无效结果/);
  assert.doesNotMatch(recovery, /internal-offer|已阻断|data-tone="danger"/);
  assert.doesNotMatch(renderPage(detail, {qa_enabled: false}), /可继续验收/);
  detail.verification_resume.reason = "launch";
  assert.match(renderPage(detail), /未能正常启动/);
  delete detail.verification_resume.reason;
  assert.match(renderPage(detail), /未能正常启动/);
  detail.view.pending_approvals = [{approval_id: "request"}];
  assert.doesNotMatch(renderPage(detail), /可继续验收/);
  detail.view.pending_approvals = [];
  detail.resume_available = false;
  detail.redispatch = {key: "internal-retry"};
  detail.dispatch_issue = "派工参数缺失";
  assert.match(renderPage(detail), /待确认派工/);
  assert.doesNotMatch(renderPage(detail, {work_orders_enabled: false}), /待确认派工/);
  detail.view.latest_review.criteria_statuses[0].status = "failed";
  assert.equal(evidenceOverview(detail).failed, 1);
});

test("an admitted request preserves pending criteria and shows any subsequent error", () => {
  const detail = blocked();
  detail.running = detail.executing = true;
  Object.assign(detail.view.work_orders[0], {project_id: "p", phase: "verification", base_snapshot: "snapshot"});
  detail.events.push({seq: 6, event_type: "work.blocked", actor: "qa-worker", project_id: "p", payload: {}});
  detail.verification_preparation = {order_id: "task", attempt_id: "try-2", spec_version: 3, snapshot: "snapshot",
    after_seq: 6, created_at: "2026-01-01T01:01:01Z"};
  const html = renderPage(detail);
  assert.match(html, /正在准备验收.*正在核对验收条件.*上次终审与中断记录.*缺少 QA 的最终结论/s);
  assert.doesNotMatch(html, /已阻断|阻断原因|去对话继续验收|回到 PM 对话|独立验证通过/);
  assert.equal(evidenceOverview(detail).pending, 15);
  detail.events.push({seq: 7, event_type: "project.error", actor: "system", project_id: "p", payload: {}});
  assert.match(renderPage(detail), /已阻断.*阻断原因/s);
});

test("a live comparison keeps the original evidence inspectable without a second recovery action", () => {
  const detail = blocked();
  detail.running = detail.executing = true;
  Object.assign(detail.view.work_orders[0], {project_id: "p", phase: "verification", base_snapshot: "snapshot"});
  detail.events.push({event_type: "baseline.recheck_started", actor: "pm", project_id: "p", payload: {
    source_run_id: "before", spec_version: 3, candidate_snapshot: "snapshot",
  }});
  const html = renderPage(detail);
  assert.match(html, /基线复测中.*上次终审与中断记录.*缺少 QA 的最终结论/s);
  assert.doesNotMatch(html, /已阻断|阻断原因|去对话继续验收|回到 PM 对话|独立验证通过/);
  assert.equal(evidenceOverview(detail).pending, 15);
  assert.match(renderPage({...detail, candidate_changed: true}), /已阻断 · 文件已变更/);
  assert.match(renderPage({...detail, executing: false}), /已阻断/);
  detail.events.push({event_type: "baseline.completed", project_id: "p", actor: "pm", payload: {}});
  assert.match(renderPage(detail), /已阻断/);
});

test("current QA work takes precedence over a historical verdict without manufacturing new passes", () => {
  const detail = blocked();
  detail.running = detail.executing = true;
  detail.view.status = "execution";
  Object.assign(detail.view.work_orders[0], {project_id: "p", phase: "verification", base_snapshot: "snapshot",
    status: "in_progress", attempt_id: "new", blocked_reason: ""});
  assert.match(renderPage(detail), /独立验收中.*上次终审记录/s);
  detail.events.push({event_type: "qa.report_retry", project_id: "p", actor: "qa-worker", payload: {
    snapshot: "snapshot", attempt_id: "new", order_id: "task",
  }});
  const html = renderPage(detail);
  assert.match(html, /正在重新生成报告.*不会重复执行.*上次终审记录/s);
  assert.doesNotMatch(html, /需重新验证|已阻断|独立验证通过/);
  assert.equal(evidenceOverview(detail).passed, 0);
  assert.match(renderPage({...detail, candidate_changed: true}), /需重新验证/);
  detail.view.status = "blocked";
  assert.match(renderPage(detail), /已阻断/);
});

test("large diffs render file summaries only, including the truncation and history markers", () => {
  const patches = Array.from({length: 10}, (_, index) => ({path: "src/module-" + index + ".tsx", change_type: "added",
    truncated: index === 1, unified_diff: "+expensive-line".repeat(1000)}));
  const html = render(ChangeList, {changes: {base_snapshot: "before", result_snapshot: "after", patches, truncated: true}, historical: true});
  assert.ok(html.includes("src/module-9.tsx"));
  assert.match(html, /补丁已截断/);
  assert.match(html, /仅显示部分变更/);
  assert.match(html, /历史快照/);
  assert.doesNotMatch(html, /expensive-line/);
});

test("approval history preserves expiry, decisions and external receipts without an approval form", () => {
  const detail = fixture();
  detail.approval_requests = ["pending", "approved", "expired", "rejected"].map(status => ({status,
    approval_id: status, operation: "publish <prod>", target_environment: "production", artifact_version: "release"}));
  detail.approval_decisions = [{approval_id: "approved", approver: "operator", reason: "人工核对完成"}];
  detail.external_operations = [{op_id: "op", approval_id: "approved", status: "confirmed_failed", external_ref: "receipt-9"}];
  const html = render(ApprovalList, {detail});
  for (const text of ["待审批", "已批准", "已过期", "已拒绝", "已确认失败", "operator", "人工核对完成", "receipt-9"]) assert.ok(html.includes(text));
  assert.doesNotMatch(html, /<form|<input|<prod>|待执行/);
});

test("host receipts remain separate from QA acceptance and disappear only for the same delivered attempt", () => {
  const detail = blocked();
  const receipt = {seq: 8, actor: "qa-worker", event_type: "qa.regression", project_id: "p", payload: {
    order_id: "task", attempt_id: "try-2", snapshot: "snapshot", checks: [
      {command: "pytest approved.py", exit_code: 0, sandboxed: true, verification_eligible: true, stdout_excerpt: "untrusted output"},
      {command: "lint <approved>", exit_code: 2, sandboxed: true, verification_eligible: false},
      {command: "malformed unrelated command"}, null,
    ], unavailable: ["npm run smoke", {output: "untrusted output"}],
  }};
  detail.events = [receipt];
  const html = renderPage(detail);
  for (const text of ["仅为宿主检查，不能代替独立验收", "尚无交付报告", "pytest approved.py", "退出码 2",
    "lint &lt;approved&gt;", "未获回执", "npm run smoke", "不计入验收"]) assert.ok(html.includes(text), text);
  assert.doesNotMatch(html, /独立验证通过|untrusted output|malformed unrelated command|暂无交付、工单授权或基线记录/);
  assert.equal(evidenceOverview(detail).pending, 15);
  assert.equal(evidenceOverview(detail).records.length, 0);
  const delivery = {order_id: "task", attempt_id: "try-1", instance_id: "qa-worker", criteria_claimed: [], self_check_commands: []};
  detail.deliverables = [delivery, {...delivery, order_id: "other", attempt_id: "try-2"}];
  assert.equal(evidenceOverview(detail).hostChecks.length, 1);
  detail.view.work_orders[0].attempt_id = "try-3";
  assert.ok(evidenceOverview(detail).hostChecks[0].historical);
  detail.deliverables = [{...delivery, attempt_id: "try-2"}];
  assert.doesNotMatch(renderPage(detail), /QA 宿主检查回执|pytest approved.py/);
});

test("an unavailable baseline comparison is labeled on its exact original run", () => {
  const detail = blocked();
  const run = {project_id: "p", spec_version: 3, snapshot_hash: "before", commands: [], passed: false};
  detail.baseline_runs = [{...run, run_id: "original", summary: "旧环境异常"}, {...run, run_id: "other", summary: "测试断言失败"}];
  detail.events = [{event_type: "baseline.recheck_skipped", actor: "pm", project_id: "p", payload: {
    source_run_id: "original", reason: "原始环境无法复现，请单独验证候选版本。",
  }}];
  const html = renderPage(detail);
  assert.equal(html.match(/无法比较/g).length, 1);
  assert.ok(html.includes("原始环境无法复现"));
  assert.ok(html.includes("旧环境异常"));
  assert.ok(html.includes('data-tone="danger">失败'));
  assert.equal(evidenceOverview(detail).failed, 0);
});
