import assert from "node:assert/strict";
import test from "node:test";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { fileURLToPath } from "node:url";
import { runnerImport } from "vite";

const load = async file => (await runnerImport(fileURLToPath(new URL(file, import.meta.url)), {configFile: false})).module;
const { ProjectMemory, MemoryCard } = await load("../src/components/ProjectMemory.tsx");
const { searchMemory, updateMemory, forgetMemory } = await load("../src/api/client.ts");
const entry = {
  item_id: "todo-45", version: 2, kind: "todo", text: "export <script> alert", status: "open",
  source_id: "msg-35", owner: "frontend", applies_to: [], target_revision: 8, source_revision: 2,
  updated_at: "2026-12-10T13:07:10Z", updated_by: "pm", dependencies: ["todo-14"], evidence: "",
};
const render = (fields = {}, history = false) => renderToStaticMarkup(createElement(MemoryCard, {
  entry: {...entry, ...fields}, history, busy: false,
}));

test("shows incomplete and pending decision counts on the project drawer", () => {
  const html = renderToStaticMarkup(createElement(ProjectMemory, {
    detail: {view: {project_id: "p"}, memory_counts: {open: 2, in_progress: 1, proposed: 5, done: 27}},
    workspace: "/root", createdAt: "t1",
  }));
  assert.match(html, /记忆与待办/);
  assert.match(html, /3 未完成 · 5 待确认/);
});

test("shows only legal actions and makes historical versions read-only", () => {
  const active = render();
  assert.match(active, /目标计划 v8/);
  assert.match(active, /todo-14/);
  assert.match(active, /frontend/);
  assert.match(active, /查看来源/);
  assert.match(active, /版本记录/);
  assert.match(active, /撤销待办/);
  assert.doesNotMatch(active, /<script>|确认决策/);
  const done = render({status: "done", evidence: "test-123"});
  assert.match(done, /test-123/);
  assert.match(done, /重新打开/);
  assert.doesNotMatch(done, /编辑|撤销待办/);
  assert.doesNotMatch(render({}, true), /开始|完成|编辑|撤销待办|版本记录/);
  const decision = render({kind: "decision", status: "proposed", applies_to: ["qa"]});
  assert.match(decision, /确认决策/);
  assert.match(decision, /适用成员　qa/);
  assert.doesNotMatch(decision, /开始|撤销待办/);
});

test("notes without a public source stay editable and offer no dead link", () => {
  for (const note of [{}, {kind: "decision", status: "proposed"}]) {
    const html = render({...note, source_id: ""});
    assert.match(html, /编辑/);
    assert.doesNotMatch(html, /查看来源/);
    assert.doesNotMatch(render({...note, source_id: ""}, true), /查看来源/);
  }
});

test("memory requests keep scope, filters and optimistic version out of URLs", async t => {
  const requests = [];
  t.mock.method(globalThis, "fetch", async (url, init) => {
    requests.push({url, ...init, body: JSON.parse(init.body)});
    return new Response("{}", {status: 200, headers: {"Content-Type": "application/json"}});
  });
  const session = {workspace: "/another", created_at: "created", projectId: "a + b"};
  await searchMemory(session, "sources", {source_id: "", query: "human note", offset: 10});
  await updateMemory(session, {kind: "todo", action: "start", item_id: entry.item_id, version: 2});
  await forgetMemory(session, {actor: "pm", updated_at: "second", summary: "never send"});
  for (const request of requests) {
    assert.match(request.url, /^\/api\/projects\/a%20%2B%20b\/memory/);
    assert.doesNotMatch(request.url, /human note|another/);
    assert.equal(request.body.workspace, "/another");
    assert.equal(request.body.created_at, "created");
  }
  assert.equal(requests[0].body.offset, 10);
  assert.equal(requests[1].body.edit.version, 2);
  assert.equal(requests[2].body.updated_at, "second");
  assert.equal(requests[2].body.summary, undefined);
});
