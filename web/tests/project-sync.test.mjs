import assert from "node:assert/strict";
import test from "node:test";
import { setImmediate } from "node:timers/promises";
import { fileURLToPath } from "node:url";
import { runnerImport } from "vite";

const load = async path => (await runnerImport(fileURLToPath(new URL(path, import.meta.url)), {configFile: false})).module;
const { projectSync } = await load("../src/api/projectSync.ts");
const { getRoles, sendDialog, createProject } = await load("../src/api/client.ts");
const { creationOptions } = await load("../src/utils/delivery.ts");
const { roleTargets, updateModel } = await load("../src/utils/modelConfig.ts");

const state = {status: "execution", running: true, executing: true, discussing: false, current_step: 4};
const event = (seq, event_type = "harness.activity") => ({seq, project_id: "demo", event_type});
const project = {...state, view: {status: state.status, pending_approvals: []}, messages: [], events: [event(1)]};
const done = {...project, running: false, executing: false, view: {...project.view, status: "completed"}};

async function setup(t, initial = async () => project) {
  const detail = t.mock.fn(), list = t.mock.fn(), closed = t.mock.fn(), connected = t.mock.fn();
  const errors = [];
  let timeout, interval, delay, stream;
  globalThis.window = {
    setTimeout(fn) { timeout = fn; return 1; },
    clearTimeout() { timeout = undefined; },
    setInterval(fn, ms) { interval = fn; delay = ms; return 1; },
    clearInterval() { interval = undefined; delay = undefined; },
  };
  globalThis.EventSource = class {
    static CLOSED = 2;
    constructor(url) { this.url = url; stream = this; }
    addEventListener(name, fn) { this[name] = data => fn({data: JSON.stringify(data)}); }
    close() { this.readyState = 2; }
  };
  const reads = t.mock.fn(initial);
  t.mock.method(globalThis, "fetch", async url => {
    const result = url === "/api/auth/status" ? {authenticated: true} : await reads();
    return result instanceof Response ? result : Response.json(result);
  });
  const session = projectSync("demo", {onDetail: detail, onListChange: list, onConnected: connected,
    onClosed: closed, onError: message => errors.push(message)});
  t.after(() => {
    session.close();
    delete globalThis.window;
    delete globalThis.EventSource;
  });
  await session.refresh();
  stream?.onopen();
  return {session, get stream() { return stream; }, reads, detail, list, closed, connected, errors,
    delay: () => delay,
    latest: () => detail.mock.calls.at(-1).arguments[0],
    flush: async () => { const fn = timeout; timeout = undefined; fn?.(); await setImmediate(); },
    poll: async () => { interval?.(); await setImmediate(); }};
}

test("subscribe from the snapshot cursor and batch activity without fetching detail or list", async t => {
  const {stream, reads, detail, list, latest, flush} = await setup(t);
  assert.equal(stream.url, "/api/projects/demo/events/stream?after_seq=1&after_message_seq=0");
  stream.project_state(state);
  for (let i = 1; i < 100; i++) stream.project_event(event(i));
  await flush();
  assert.equal(reads.mock.callCount(), 1);
  assert.equal(list.mock.callCount(), 0);
  assert.equal(detail.mock.callCount(), 2);
  assert.equal(latest().events.length, 99);
  reads.mock.mockImplementation(async () => done);
  stream.project_event(event(100, "project.reviewed"));
  stream.project_state({...state, running: false, status: "completed"});
  await flush();
  assert.equal(latest().view.status, "completed");
  assert.equal(reads.mock.callCount(), 2);
  assert.equal(list.mock.callCount(), 1);
});

test("slow reads retain newer activity and coalesce a burst into one trailing read", async t => {
  const {session, stream, reads, latest, flush} = await setup(t);
  let finish;
  reads.mock.mockImplementationOnce(() => new Promise(resolve => { finish = resolve; }));
  const first = session.refresh();
  stream.project_event(event(2));
  await flush();
  for (let i = 0; i < 10; i++) session.refresh();
  assert.equal(reads.mock.callCount(), 2);
  finish(project);
  await first;
  assert.equal(reads.mock.callCount(), 3);
  assert.equal(latest().events.at(-1).seq, 2);
});

test("a state reversal during a slow read still captures the final state", async t => {
  const {stream, reads, latest, flush} = await setup(t);
  let finish;
  reads.mock.mockImplementationOnce(() => new Promise(resolve => { finish = resolve; }));
  stream.project_state(state);
  stream.project_state({...state, discussing: true});
  await flush();
  stream.project_state(state);
  await flush();
  finish({...project, discussing: true});
  await setImmediate();
  assert.equal(reads.mock.callCount(), 3);
  assert.equal(latest().discussing, false);
});

test("a late placeholder cannot replace a completed project or update a closed session", async t => {
  const {session, stream, reads, latest, detail, closed, flush} = await setup(t);
  let finish;
  const action = () => new Promise(resolve => { finish = resolve; });
  const pending = session.update(action);
  reads.mock.mockImplementation(async () => done);
  await session.refresh();
  finish(project);
  await pending;
  assert.equal(latest().running, false);
  const count = detail.mock.callCount();
  const late = session.update(action);
  stream.project_event(event(2));
  stream.session_closed({});
  finish(project);
  await late;
  await flush();
  assert.equal(closed.mock.callCount(), 1);
  assert.equal(detail.mock.callCount(), count);
});

test("poll a disconnected job and reconcile once on reconnect", async t => {
  const {stream, connected, reads, flush, poll} = await setup(t);
  stream.onerror();
  await poll();
  assert.equal(reads.mock.callCount(), 2);
  stream.onopen();
  await flush();
  assert.equal(reads.mock.callCount(), 3);
  assert.deepEqual(connected.mock.calls.map(call => call.arguments[0]), [true, false, true]);
});

test("initial transient failures back off, recover the stream and stop polling once idle", async t => {
  const ctx = await setup(t, async () => new Response("unavailable", {status: 503}));
  assert.equal(ctx.stream, undefined);
  assert.equal(ctx.delay(), 1500);
  await ctx.poll();
  assert.equal(ctx.delay(), 3000);
  ctx.reads.mock.mockImplementation(async () => done);
  await ctx.poll();
  assert.equal(ctx.latest().running, false);
  ctx.stream.onopen();
  assert.equal(ctx.delay(), 30000);
  assert.equal(ctx.errors.at(-1), "");
  await ctx.poll();
  assert.equal(ctx.reads.mock.callCount(), 3);
});

test("a stalled open stream recovers completion even if the last snapshot read failed", async t => {
  const ctx = await setup(t);
  assert.equal(ctx.delay(), 15000);
  ctx.reads.mock.mockImplementationOnce(async () => { throw new TypeError("offline"); });
  ctx.stream.project_state({...state, running: false});
  await ctx.flush();
  assert.match(ctx.errors.at(-1), /连接中断/);
  assert.equal(ctx.delay(), 1500);
  ctx.reads.mock.mockImplementation(async () => done);
  await ctx.poll();
  assert.equal(ctx.latest().running, false);
  assert.equal(ctx.delay(), 30000);
});

test("an idle session rechecks its checkpoint after another project releases the workspace", async t => {
  const ctx = await setup(t, async () => ({...done, workspace_busy: true}));
  assert.equal(ctx.delay(), 5000);
  ctx.reads.mock.mockImplementation(async () => ({...done, workspace_busy: false, resume_available: true}));
  await ctx.poll();
  assert.equal(ctx.latest().resume_available, true);
  assert.equal(ctx.delay(), 30000);
});

test("delivery events and fallback polling keep the final release state in sync", async t => {
  const initial = {...done, view: {...done.view, deployed_to_production: false}};
  const ctx = await setup(t, async () => initial);
  assert.equal(ctx.delay(), 30000);
  ctx.reads.mock.mockImplementation(async () => ({...initial, delivery: {status: "running", stage: "tests"}}));
  ctx.stream.project_event(event(2, "delivery.progress"));
  await ctx.flush();
  assert.equal(ctx.latest().delivery.stage, "tests");
  assert.equal(ctx.delay(), 15000);
  ctx.reads.mock.mockImplementation(async () => ({
    ...initial, view: {...initial.view, deployed_to_production: true}, delivery: {status: "completed"},
  }));
  await ctx.poll();
  assert.equal(ctx.latest().delivery.status, "completed");
  assert.equal(ctx.delay(), 30000);
  assert.equal(ctx.list.mock.callCount(), 1);
});

test("automatic execution is explicit for a new plan and retry posts only to the delivery endpoint", async t => {
  const fetch = t.mock.method(globalThis, "fetch", async () => Response.json({running: true}));
  assert.deepEqual(creationOptions("chat"), {workflow: "chat"});
  assert.deepEqual(creationOptions("plan"), {workflow: "plan"});
  await createProject({mode: "live", ...creationOptions("auto"), user_request: "调整标题"});
  await sendDialog("p 1", {mode: "plan", text: "调整标题", attachments: [], auto_execute: true});
  await sendDialog("p 1", {deliver: true});
  assert.deepEqual(fetch.mock.calls.map(({arguments: [path, init]}) =>
    [path, init.method, JSON.parse(init.body)]), [
    ["/api/projects", "POST", {mode: "live", workflow: "plan", auto_execute: true, user_request: "调整标题"}],
    ["/api/projects/p%201/turn", "POST", {mode: "plan", text: "调整标题", attachments: [], auto_execute: true}],
    ["/api/projects/p%201/deliver", "POST", {sync: false}],
  ]);
});

test("slow reads don't pile up from fallback polling or survive navigation", async t => {
  const ctx = await setup(t);
  ctx.stream.onerror();
  let finish;
  ctx.reads.mock.mockImplementationOnce(() => new Promise(resolve => { finish = resolve; }));
  await ctx.poll();
  await ctx.poll();
  assert.equal(ctx.reads.mock.callCount(), 2);
  finish(project);
  await setImmediate();
  assert.equal(ctx.reads.mock.callCount(), 2);
  ctx.session.close();
  assert.equal(ctx.delay(), undefined);
});

test("permanent request errors don't start an automatic retry loop", async t => {
  const ctx = await setup(t, async () => new Response("", {status: 403}));
  assert.equal(ctx.delay(), undefined);
  assert.match(ctx.errors.at(-1), /403/);
  await ctx.poll();
  assert.equal(ctx.reads.mock.callCount(), 1);
});

test("a lost action reply reconciles server state without resubmission", async t => {
  const ctx = await setup(t);
  ctx.reads.mock.mockImplementation(async () => done);
  const send = t.mock.fn(async () => { throw new Error("connection lost"); });
  await assert.rejects(ctx.session.update(send), /connection lost/);
  await setImmediate();
  assert.equal(ctx.latest().running, false);
  assert.equal(send.mock.callCount(), 1);
});

test("validation errors identify fields without exposing submitted values", async t => {
  t.mock.method(globalThis, "fetch", async () => Response.json({
    detail: [{loc: ["body", "api_key"], msg: "invalid", input: "private"}],
  }, {status: 422}));
  await assert.rejects(getRoles(), error =>
    error.status === 422 && error.message.includes("api_key") && !error.message.includes("private"));
});

test("a hung submission times out once and asks the user to verify the outcome", async t => {
  let expire;
  t.mock.method(globalThis, "setTimeout", fn => { expire = fn; return 1; });
  t.mock.method(globalThis, "clearTimeout", () => {});
  const fetch = t.mock.method(globalThis, "fetch", (_, {signal}) => new Promise((_, reject) => {
    signal.addEventListener("abort", () => reject(signal.reason), {once: true});
  }));
  const request = sendDialog("demo", {text: "go", mode: "chat"});
  expire();
  await assert.rejects(request, /请求超时.*核对操作结果/);
  assert.equal(fetch.mock.callCount(), 1);
});

test("caller cancellation is preserved and never presented as a timeout", async t => {
  t.mock.method(globalThis, "fetch", (_, {signal}) => new Promise((_, reject) => {
    signal.addEventListener("abort", () => reject(signal.reason), {once: true});
  }));
  const controller = new AbortController();
  const request = getRoles("demo", controller.signal);
  controller.abort();
  await assert.rejects(request, {name: "AbortError"});
});

test("role settings include target plugins and previously bound roles, with independent overrides", async t => {
  const fetch = t.mock.method(globalThis, "fetch", async () => Response.json({roles: [{id: "custom"}]}));
  const roles = await getRoles("/a b");
  assert.equal(fetch.mock.calls[0].arguments[0], "/api/roles?workspace=%2Fa%20b");
  const initial = {default_backend: "codex", role_bindings: {removed: {backend: "codex"}}};
  const next = updateModel(initial, "custom", "custom_api", "model", {effort: "high"});
  assert.deepEqual(roleTargets(roles, next), ["custom", "pm", "removed"]);
  assert.equal(next.role_bindings.custom.effort, "high");
  assert.deepEqual(updateModel(next, "custom", ""), initial);
  assert.equal(initial.role_bindings.custom, undefined);
});

const message = seq => ({seq, message: {project_id: "demo", message_id: "m" + seq, actor: "pm", role: "pm",
  kind: "chat", created_at: "2026-12-20T16:00:00Z", content: "消息" + seq, metadata: {}}});

test("messages appear without a full read, deduplicate on replay and stop on close", async t => {
  const ctx = await setup(t, async () => ({...project, messages: [message(1).message]}));
  assert.match(ctx.stream.url, /after_seq=1&after_message_seq=1$/);
  for (const seq of [1, 2, 2, 3]) ctx.stream.project_message(message(seq));
  assert.deepEqual(ctx.latest().messages.map(m => m.content), ["消息1", "消息2", "消息3"]);
  assert.equal(ctx.detail.mock.callCount(), 3);
  await ctx.flush();
  assert.equal(ctx.reads.mock.callCount(), 1);
  ctx.session.close();
  ctx.stream.project_message(message(4));
  assert.equal(ctx.latest().messages.length, 3);
});

test("a single reconciliation fills missing messages and events without displaying out-of-order data", async t => {
  const ctx = await setup(t);
  ctx.stream.project_message(message(2));
  ctx.stream.project_message({seq: 1, message: {...message(1).message, project_id: "other"}});
  ctx.stream.project_message({seq: 1, message: {...message(1).message, metadata: null}});
  ctx.stream.project_event(event(3));
  assert.deepEqual(ctx.latest().messages, []);
  const full = {...project, events: [event(1), event(2), event(3)], messages: [message(1).message, message(2).message]};
  ctx.reads.mock.mockImplementation(async () => full);
  await ctx.flush();
  assert.equal(ctx.reads.mock.callCount(), 2);
  assert.equal(ctx.detail.mock.callCount(), 2);
  assert.deepEqual(ctx.latest(), full);
});

test("a slow GET or submission acknowledgement preserves newer messages and release steps", async t => {
  const ctx = await setup(t);
  let resolve;
  ctx.reads.mock.mockImplementationOnce(() => new Promise(r => { resolve = r; }));
  const pending = ctx.session.refresh();
  ctx.stream.project_message(message(1));
  ctx.stream.project_event({...event(2, "delivery.progress"), payload: {stage: "deploy", status: "running", summary: "发布中"}});
  await ctx.flush();
  assert.equal(ctx.latest().delivery.stage, "deploy");
  resolve(project);
  await pending;
  assert.equal(ctx.latest().messages.length, 1);
  assert.equal(ctx.latest().delivery.stage, "deploy");
  await ctx.session.update(async () => {
    ctx.stream.project_message(message(2));
    return project;
  });
  assert.equal(ctx.latest().messages.length, 2);
  assert.equal(ctx.latest().delivery.stage, "deploy");
});

test("idle heartbeat does not reload detail, a silent connection is replaced from both cursors", async t => {
  let now = 0;
  t.mock.method(Date, "now", () => now);
  const ctx = await setup(t, async () => ({...done, messages: [message(1).message]}));
  const first = ctx.stream;
  now = 30_000;
  first.project_heartbeat({});
  now = 60_000;
  await ctx.poll();
  assert.equal(ctx.reads.mock.callCount(), 1);
  assert.equal(ctx.stream, first);
  now = 90_000;
  await ctx.poll();
  assert.equal(ctx.reads.mock.callCount(), 2);
  assert.equal(first.readyState, EventSource.CLOSED);
  assert.notEqual(ctx.stream, first);
  assert.match(ctx.stream.url, /after_seq=1&after_message_seq=1$/);
});
