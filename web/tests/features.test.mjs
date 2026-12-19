import assert from "node:assert/strict";
import test from "node:test";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { fileURLToPath } from "node:url";
import { createServer } from "vite";

const vite = await createServer({
  root: fileURLToPath(new URL("..", import.meta.url)),
  configFile: false,
  server: { middlewareMode: true, hmr: false, watch: null },
  optimizeDeps: { noDiscovery: true },
});
const { getFeatures, saveFeatures } = await vite.ssrLoadModule("/src/api/client.ts");
const { readPreference, savePreference } = await vite.ssrLoadModule("/src/utils/preferences.ts");
const { Sidebar } = await vite.ssrLoadModule("/src/components/Sidebar.tsx");
const { ChatStage } = await vite.ssrLoadModule("/src/components/ChatStage.tsx");
const { RightDrawer } = await vite.ssrLoadModule("/src/components/RightDrawer.tsx");
const { CollaborationBoard } = await vite.ssrLoadModule("/src/components/CollaborationBoard.tsx");
await vite.close();

const disabledFeatures = {
  devops_enabled: false,
  qa_enabled: false,
  security_enabled: false,
  docs_enabled: false,
  work_orders_enabled: false,
};
const fullFeatures = {
  devops_enabled: true,
  qa_enabled: true,
  security_enabled: true,
  docs_enabled: true,
  work_orders_enabled: true,
};

test("feature toggle API client reads and writes /api/features", async t => {
  const fetch = t.mock.method(globalThis, "fetch", async () => Response.json({ settings: disabledFeatures }));
  const initial = await getFeatures();
  assert.deepEqual(initial.settings, disabledFeatures);
  await saveFeatures(fullFeatures);
  const [read, write] = fetch.mock.calls.map(c => c.arguments);
  assert.equal(read[0], "/api/features");
  assert.equal(read[1].cache, "no-store");
  assert.equal(write[0], "/api/features");
  assert.equal(write[1].method, "PUT");
  assert.deepEqual(JSON.parse(write[1].body), fullFeatures);
});

test("unavailable browser storage does not prevent startup or preference changes", t => {
  const originalWindow = globalThis.window;
  t.after(() => {
    if (originalWindow === undefined) delete globalThis.window;
    else globalThis.window = originalWindow;
  });
  globalThis.window = {get localStorage() { throw new DOMException("disabled", "SecurityError"); }};
  assert.equal(readPreference("theme"), null);
  assert.doesNotThrow(() => savePreference("theme", "daylight"));
  globalThis.window = {localStorage: {setItem() { throw new DOMException("full", "QuotaExceededError"); }}};
  assert.doesNotThrow(() => savePreference("theme", "midnight"));
});

test("Sidebar hides work-orders nav item when work_orders_enabled is false", () => {
  const originalWindow = globalThis.window;
  const originalStorage = globalThis.localStorage;
  const storage = { getItem: () => null, setItem: () => {} };
  globalThis.window = { localStorage: storage };
  globalThis.localStorage = storage;
  try {
    const baseProps = {
      open: false,
      skin: "midnight",
      roles: [{ id: "pm" }, { id: "implementer" }],
      projects: [],
      selectedProjectId: null,
      detail: null,
      activeView: "home",
      activeBotId: "pm",
      onSettings: () => {},
      onModels: () => {},
      onSelectProject: () => {},
      onGoHome: () => {},
      onSelectBot: () => {},
      onSelectView: () => {},
      onOpenNewDialog: () => {},
      onSessionChange: async () => {},
      onToggleSkin: () => {},
      onCloseMobile: () => {},
    };
    const disabledHtml = renderToStaticMarkup(createElement(Sidebar, {
      ...baseProps,
      config: { workspace: "/repo", llm: { configured: false, provider_mode: "unconfigured" }, features: disabledFeatures },
    }));
    assert.doesNotMatch(disabledHtml, /工单与进度/);
    assert.match(disabledHtml, /智能看板/);

    const enabledHtml = renderToStaticMarkup(createElement(Sidebar, {
      ...baseProps,
      config: { workspace: "/repo", llm: { configured: false, provider_mode: "unconfigured" }, features: fullFeatures },
    }));
    assert.match(enabledHtml, /工单与进度/);
  } finally {
    if (originalWindow === undefined) delete globalThis.window;
    else globalThis.window = originalWindow;
    if (originalStorage === undefined) delete globalThis.localStorage;
    else globalThis.localStorage = originalStorage;
  }
});

test("ChatStage, RightDrawer and CollaborationBoard hide rework, work orders and devops deploy badge when soft-disabled", () => {
  const detail = {
    mode: "live",
    running: false,
    executing: false,
    discussing: false,
    current_step: 4,
    extra_rework_order_ids: ["w1"],
    current_order_ids: ["w1"],
    harness_config: { default_backend: "codex", role_bindings: {} },
    workflow: {
      mode: "plan",
      plan: { revision: 1, token: "t1", snapshot: "abcdef12", content: "修改页面", write_scope: ["web/src"] },
      consultants: [],
      follow_up: "",
    },
    view: {
      project_id: "p1",
      user_request: "修改页面",
      status: "plan",
      current_spec_version: 1,
      current_snapshot: "abcdef12",
      code_accepted: false,
      deployed_to_production: false,
      pending_approvals: [],
      work_orders: [{
        order_id: "w1", instance_id: "dev", role_id: "implementer", status: "blocked",
        goal: "修改页面", dependencies: [], rework_count: 2, max_reworks: 2, blocked_reason: "失败",
      }],
      latest_review: {
        review_id: "r1", snapshot_hash: "abcdef12", verdict: "changes_requested",
        summary: "需修改", criteria_statuses: [], rework_instructions: [{ order_id: "w1", reason: "失败" }],
      },
    },
    specs: [],
    proposals: [],
    spec_reviews: {},
    deliverables: [],
    evidence: [],
    approval_requests: [],
    events: [{ seq: 1, event_type: "plan.confirmed", actor: "pm", payload: {}, created_at: "2026-12-17T00:00:00Z" }],
    messages: [],
  };

  const chatHtml = renderToStaticMarkup(createElement(ChatStage, {
    detail,
    activeBotId: "pm",
    engines: null,
    config: { workspace: "/repo", llm: { configured: false, provider_mode: "unconfigured" }, demo_scenarios: [], features: disabledFeatures },
  }));
  assert.doesNotMatch(chatHtml, /每单自动返工上限/);
  assert.match(chatHtml, /轻量直接执行模式（已停用运维、测试、安全审查、文档、工单返工/);
  assert.match(chatHtml, /确认并开工/);

  const execDetail = {
    ...detail,
    workflow: { ...detail.workflow, mode: "execute" },
    view: { ...detail.view, status: "blocked" },
  };
  const execChatHtml = renderToStaticMarkup(createElement(ChatStage, {
    detail: execDetail,
    activeBotId: "pm",
    engines: null,
    config: { workspace: "/repo", llm: { configured: false, provider_mode: "unconfigured" }, demo_scenarios: [], features: disabledFeatures },
  }));
  assert.match(execChatHtml, /直接执行/);
  assert.match(execChatHtml, /重新规划/);
  assert.doesNotMatch(execChatHtml, /生产部署/);
  assert.doesNotMatch(execChatHtml, /追加返工/);

  const drawerHtml = renderToStaticMarkup(createElement(RightDrawer, {
    open: true,
    detail: execDetail,
    features: disabledFeatures,
    activeBotId: "pm",
    onClose: () => {},
    onSelectBot: () => {},
  }));
  assert.match(drawerHtml, /交付概览/);
  assert.doesNotMatch(drawerHtml, /本轮工单/);
  assert.doesNotMatch(drawerHtml, /生产部署/);

  const boardHtml = renderToStaticMarkup(createElement(CollaborationBoard, {
    detail: execDetail,
    features: disabledFeatures,
    projects: [{ project_id: "p1", title: "测试", session_state: "active", mode: "live", workspace_path: "/repo" }],
    connected: true,
    onGrant: async () => {},
    onSelect: () => {},
    onMenu: () => {},
    onNew: () => {},
    onChat: () => {},
    onOrders: () => {},
    onApproval: () => {},
  }));
  assert.doesNotMatch(boardHtml, /追加返工/);
  assert.doesNotMatch(boardHtml, /本轮工单依赖/);
  assert.doesNotMatch(boardHtml, /查看工单/);
  assert.match(boardHtml, /查看对话/);
});
