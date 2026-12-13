import assert from "node:assert/strict";
import test from "node:test";
import { setImmediate } from "node:timers/promises";
import { fileURLToPath } from "node:url";
import { runnerImport } from "vite";

const load = async path => (await runnerImport(fileURLToPath(new URL(path, import.meta.url)), {configFile: false})).module;
const { projectSync } = await load("../src/api/projectSync.ts");
const { getRoles } = await load("../src/api/client.ts");
const { roleTargets, updateModel } = await load("../src/utils/modelConfig.ts");

const state = {status: "execution", running: true, executing: true, discussing: false, current_step: 4};
const event = (seq, event_type = "harness.activity") => ({seq, project_id: "demo", event_type});
const project = {...state, view: {status: state.status, pending_approvals: []}, events: [event(1)]};
const done = {...project, running: false, executing: false, view: {...project.view, status: "completed"}};

async function setup(t) {
  const detail = t.mock.fn(), list = t.mock.fn(), closed = t.mock.fn(), connected = t.mock.fn();
  let timeout, interval, stream;
  globalThis.window = {
    setTimeout(fn) { timeout = fn; return 1; },
    clearTimeout() { timeout = undefined; },
    setInterval(fn) { interval = fn; return 1; },
    clearInterval() { interval = undefined; },
  };
  globalThis.EventSource = class {
    static CLOSED = 2;
    constructor(url) { this.url = url; stream = this; }
    addEventListener(name, fn) { this[name] = data => fn({data: JSON.stringify(data)}); }
    close() { this.readyState = 2; }
  };
  const reads = t.mock.fn(async () => project);
  t.mock.method(globalThis, "fetch", async url => Response.json(
    url === "/api/auth/status" ? {authenticated: true} : await reads()
  ));
  const session = projectSync("demo", {onDetail: detail, onListChange: list, onConnected: connected,
    onClosed: closed, onError: message => assert.equal(message, "")});
  t.after(() => {
    session.close();
    delete globalThis.window;
    delete globalThis.EventSource;
  });
  await session.refresh();
  stream.onopen();
  return {session, stream, reads, detail, list, closed, connected,
    latest: () => detail.mock.calls.at(-1).arguments[0],
    flush: async () => { const fn = timeout; timeout = undefined; fn?.(); await setImmediate(); },
    poll: async () => { interval?.(); await setImmediate(); }};
}

test("subscribe from the snapshot cursor and batch activity without fetching detail or list", async t => {
  const {stream, reads, detail, list, latest, flush} = await setup(t);
  assert.equal(stream.url, "/api/projects/demo/events/stream?after_seq=1");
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
  await poll();
  assert.equal(reads.mock.callCount(), 3);
  assert.deepEqual(connected.mock.calls.map(call => call.arguments[0]), [true, false, true]);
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
