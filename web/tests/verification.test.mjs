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
const { InlineApprovalCard } = await vite.ssrLoadModule("/src/components/InlineApprovalCard.tsx");
const { verificationLabel, staleReview, grantLabel } = await vite.ssrLoadModule("/src/utils/verification.ts");
const { decideApproval, sendDialog } = await vite.ssrLoadModule("/src/api/client.ts");
const { deliveryInfo } = await vite.ssrLoadModule("/src/utils/delivery.ts");
await vite.close();

function sample() {
  const model = {backend: "custom_api", model: "editor-1", requested_model: "editor-1", observed_models: [], source: "binding"};
  return {
    mode: "live", auto_delivery_enabled: true,
    view: {
      code_accepted: true, current_spec_version: 1, current_snapshot: "current",
      latest_review: {
        execution_complete: true, code_accepted: true, snapshot_hash: "current", spec_version: 1,
        verdict: "accepted", summary: "done", author_models: ["editor-1"],
        model_identity: {...model, model: "verifier-2", source: "runtime"},
        criteria_statuses: [{criterion_id: "A", status: "verified", assurance: "self_check", evidence_ids: [], notes: ""}],
      },
    },
    baseline_runs: [], events: [], approval_requests: [], approval_decisions: [], external_operations: [],
    deliverables: [{order_id: "order-1", attempt_id: "try-1", instance_id: "writer", result_snapshot: "current",
      criteria_claimed: ["A"], summary: "updated", self_check_commands: [{command: "pytest -q", exit_code: 0,
        criteria_ids: ["A"], environment: "isolated", sandboxed: true, snapshot_hash: "current"}], model_identity: model}],
    grants: [{order_id: "order-1", attempt_id: "try-1", instance_id: "writer", write_scope: ["app"],
      allowed_tools: ["run_command"], base_snapshot: "earlier", expires_at: "2100-01-01", revoked_at: "2026-01-01"}],
  };
}

test("self-check, independent review, execution-only, expired reports and grants remain distinct", () => {
  const data = sample();
  const render = () => renderToStaticMarkup(createElement(EvidenceView, {detail: data}));
  assert.equal(verificationLabel(data), "开发自测通过");
  const html = render();
  for (const text of ["开发自测通过", "editor-1", "verifier-2", "显式绑定", "引擎回报", "pytest -q", "已撤销", "try-1"]) {
    assert.ok(html.includes(text), text);
  }
  data.view.latest_review.criteria_statuses[0].assurance = "independent";
  assert.equal(verificationLabel(data), "独立验证通过");
  data.view.work_orders = [{order_id: "order-1", attempt_id: "try-2"}];
  data.view.latest_review.reviewed_attempts = {"order-1": "try-1"};
  assert.equal(verificationLabel(data), "需重新验证");
  data.view.work_orders[0].attempt_id = "try-1";
  data.candidate_changed = true;
  assert.ok(staleReview(data));
  assert.equal(verificationLabel(data), "需重新验证");
  assert.doesNotMatch(render(), /独立验证通过/);
  assert.equal(deliveryInfo(data), null);
  data.candidate_changed = false;
  data.view.code_accepted = data.view.latest_review.code_accepted = false;
  assert.equal(verificationLabel(data), "已执行，待核验");
  const grant = {...data.grants[0], revoked_at: ""};
  assert.equal(grantLabel(grant, data), "已失效");
  assert.equal(grantLabel(grant, {...data, executing: true}), "执行中");
  const second = {...grant, attempt_id: "try-2"};
  assert.equal(grantLabel(grant, {...data, executing: true, grants: [grant, second]}), "已失效");
  assert.equal(grantLabel({...grant, expires_at: "2020-01-01"}, {...data, executing: true}), "已过期");
});

test("approval credential is supplied only as a header, never a chat or queue payload", async t => {
  const fetch = t.mock.method(globalThis, "fetch", async () => Response.json({}));
  const card = renderToStaticMarkup(createElement(InlineApprovalCard, {approval: {requires_principal: true}}));
  assert.match(card, /type="password"/);
  assert.doesNotMatch(card, /release-owner/);
  await decideApproval("a", "approval", {approved: false, reason: "stop", approvalToken: "sample-proof"});
  const [path, request] = fetch.mock.calls[0].arguments;
  assert.equal(path, "/api/projects/a/approvals/approval");
  assert.equal(request.headers["X-PM-Approval-Token"], "sample-proof");
  assert.deepEqual(JSON.parse(request.body), {approved: false, reason: "stop", sync: false});
  for (const action of [{queue_action: "add", mode: "chat", text: "草稿"}, {queue_action: "send", automatic: true},
    {queue_action: "send", automatic: false}, {queue_action: "pause"}, {queue_action: "cancel"}]) {
    const item = {...action, workspace: "/project", created_at: "session", queued_id: "a".repeat(16)};
    await sendDialog("a", item);
    const [route, init] = fetch.mock.calls.at(-1).arguments;
    assert.equal(route, "/api/projects/a/queue");
    assert.equal(init.headers["X-PM-Approval-Token"], undefined);
    assert.deepEqual(JSON.parse(init.body), item);
  }
});
