import assert from "node:assert/strict";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { runnerImport } from "vite";

const load = async file => (await runnerImport(fileURLToPath(new URL(file, import.meta.url)), {configFile: false})).module;
const { UsageSummary, UsagePanel } = await load("../src/components/UsagePanel.tsx");
const { getProjectUsage } = await load("../src/api/client.ts");
const sample = {
  calls: 4, reported_calls: 3, input_calls: 3, output_calls: 3, cache_calls: 2, failed_calls: 1,
  input_tokens: 1000, output_tokens: 90, total_tokens: 1090, reasoning_tokens: 9,
  cached_input_tokens: 240, cache_sample_input: 300, cache_sample_hits: 240, session_calls: 2,
  reused_calls: 1, prompt_chars: 1287,
};
const render = (totals, group_by = "actor", row = {actor: "pm"}) => renderToStaticMarkup(createElement(UsageSummary, {
  page: {totals, group_by, groups: [{...totals, ...row}], has_more: false},
}));

test("usage panel starts collapsed and reports coverage and cache rate over comparable calls", () => {
  const panel = renderToStaticMarkup(createElement(UsagePanel, {
    workspace: "/private", createdAt: "now", projectId: "a", running: false,
  }));
  assert.match(panel, /aria-expanded="false"/);
  assert.match(panel, /模型用量/);
  assert.doesNotMatch(panel, /private/);
  const html = render(sample);
  assert.match(html, /调用 4 次，3 次有总量记录，1 次调用异常/);
  assert.match(html, /1,090/);
  assert.match(html, /80%/);
  assert.doesNotMatch(html, /24%/);
  assert.match(html, /项目经理/);
  assert.match(html, /复用 1 \/ 2 次/);
});

test("missing, zero, requested-only and no-history usage are distinguishable", () => {
  const unknown = render({calls: 1, reported_calls: 0, total_tokens: null});
  assert.match(unknown, /未知/);
  assert.doesNotMatch(unknown, /0%|NaN|Infinity/);
  const zero = render({...sample, cache_sample_hits: 0}, "model", {
    backend: "custom_api", model: "<script>", model_source: "requested", effort: "high",
  });
  assert.match(zero, /兼容 API · &lt;script&gt; · 仅请求值 · high/);
  assert.match(zero, /0%/);
  assert.doesNotMatch(zero, /<script>/);
  assert.match(render({calls: 0}), /还没有调用记录/);
  assert.match(render(sample, "phase", {phase: "discussion"}), /主控对话/);
  assert.match(render(sample, "attempt", {spec_version: 2, order_id: "o1", attempt_id: "r1"}), /v2 · o1 · r1/);
  assert.match(render(sample, "actor", {actor: "consult:ui"}), /界面设计师 · 顾问/);
});

test("usage request remains session-bound and sends no chat, model or credential content", async t => {
  const fetch = t.mock.method(globalThis, "fetch", async () => Response.json({groups: [], totals: {calls: 0}}));
  await getProjectUsage({projectId: "p + a", workspace: "/tmp/work", created_at: "s1", secret: "never"}, "phase", 6, 6);
  const [url, request] = fetch.mock.calls[0].arguments;
  assert.equal(url, "/api/projects/p%20%2B%20a/usage");
  assert.equal(request.method, "POST");
  assert.deepEqual(JSON.parse(request.body), {workspace: "/tmp/work", created_at: "s1", group_by: "phase", offset: 6, limit: 6});
});
