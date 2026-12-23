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
const {MessageSearch, SearchResult} = await vite.ssrLoadModule("/src/components/MessageSearch.tsx");
const {searchMessages} = await vite.ssrLoadModule("/src/api/client.ts");
await vite.close();

const workspace = "/work/demo";
const hit = {
  project_id: "x", title: "付款列表", created_at: "2026-12-13T11:12:30Z", seq: 2,
  sent_at: "2026-12-13T11:14:59Z", role: "pm", before: "🧪校验 ", match: "<img src=x>", after: " 中文",
  previous: {role: "user", text: "请看这个标签"}, next: {role: "pm", text: "<script>alert(1)</script>"},
};

test("search submits only the active workspace, query and cursor in the POST body", async t => {
  const seen = [];
  t.mock.method(globalThis, "fetch", async (url, init) => {
    seen.push([url, init.method, init.cache, JSON.parse(init.body)]);
    return Response.json({workspace, hits: [hit], next_before: 12});
  });
  const signal = new AbortController().signal;
  const {hits, next_before} = await searchMessages(workspace, "中文 %#!", undefined, signal);
  assert.deepEqual(hits, [hit]);
  await searchMessages(workspace, "中文 %#!", next_before, signal);
  assert.deepEqual(seen, [
    ["/api/workspace/messages/search", "POST", "no-store", {workspace, query: "中文 %#!"}],
    ["/api/workspace/messages/search", "POST", "no-store", {workspace, query: "中文 %#!", before: 12}],
  ]);
});

test("a response from a different workspace is rejected and cancellations reach the transport", async t => {
  const controller = new AbortController();
  t.mock.method(globalThis, "fetch", async (_url, init) => {
    if (!controller.signal.aborted) return Response.json({workspace: "/other", hits: [hit]});
    assert.equal(init.signal.aborted, true);
    throw new DOMException("cancelled", "AbortError");
  });
  await assert.rejects(searchMessages(workspace, "中文", undefined, controller.signal), /工作区已切换/);
  controller.abort();
  await assert.rejects(searchMessages(workspace, "中文", undefined, controller.signal), {name: "AbortError"});
});

test("the message search dialog describes the scope and validates long queries", () => {
  const html = renderToStaticMarkup(createElement(MessageSearch, {workspace, projects: [], initial: "长".repeat(129)}));
  assert.match(html, /<dialog[^>]*aria-label="搜索消息"/);
  assert.match(html, /aria-label="消息关键词"/);
  assert.match(html, /跳过含附件的轮次/);
  assert.match(html, /<button type="submit"[^>]*disabled/);
  assert.match(html, /role="alert"[^>]*>请输入不超过 128 个字符/);
});

test("search results render a literal highlighted match, original Unicode and escaped context", () => {
  const html = renderToStaticMarkup(createElement(SearchResult, {hit, opening: true}));
  assert.match(html, /<details.*<summary.*付款列表.*<time dateTime="2026-12-13T11:14:59Z"/s);
  assert.match(html, /🧪校验 <mark>&lt;img src=x&gt;<\/mark> 中文/);
  assert.match(html, /<b>我<\/b> 请看这个标签/);
  assert.match(html, /<b>PM<\/b> &lt;script&gt;alert\(1\)&lt;\/script&gt;/);
  assert.doesNotMatch(html, /<script|<img|dangerouslySetInnerHTML/);
  assert.match(html, /<button[^>]*disabled[^>]*>打开会话/);
});
