import assert from "node:assert/strict";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { runnerImport } from "vite";

const entry = fileURLToPath(new URL("../src/components/NewProjectDialog.tsx", import.meta.url));
const { module: { NewProjectDialog } } = await runnerImport(entry, {configFile: false});
const codex = {backend: "codex", available: true, authenticated: true, default_model: "base"};
const engines = {harnesses: [codex], defaults: null};
const dialog = (props = {}) => renderToStaticMarkup(createElement(NewProjectDialog, {
  open: true, config: {workspace: "/current"}, engines, ...props,
}));

test("live sessions start with workspace and request, planning selected and advanced settings collapsed", () => {
  const html = dialog({initialPath: "/selected"});
  assert.match(html, /value="\/selected".*id="new-project-request".*aria-pressed="true">先规划.*只对话.*高级设置/s);
  assert.match(html, /Codex · base.*已认证.*引擎与 API/s);
  assert.match(html, /type="submit"[^>]*>生成计划/);
  assert.doesNotMatch(html, /<details[^>]* open|model-picker|demo-scenario-select/);
});

test("automatic delivery is opt-in and only available for the authorized live workspace", () => {
  const config = {workspace: "/current", auto_delivery_enabled: true};
  const html = dialog({config});
  assert.match(html, /aria-pressed="true">先规划.*aria-pressed="false">自动交付/s);
  assert.match(html, /验收通过.*部署到生产环境并推送代码.*type="submit"[^>]*>生成计划/s);
  for (const props of [{}, {config, initialPath: "/other"}, {config, initialDemo: true}]) {
    assert.doesNotMatch(dialog(props), /自动交付|部署到生产环境/);
  }
});

test("saved model and unready role engines remain visible when settings are collapsed", () => {
  const defaults = {default_backend: "codex", default_model: "saved", default_effort: "high",
    role_bindings: {qa: {backend: "custom_api"}}};
  const html = dialog({engines: {...engines, defaults}});
  assert.match(html, /Codex · saved · high/);
  assert.match(html, /1 个角色单独配置/);
  assert.match(html, /尚未就绪.*自定义接口/);
});

test("offline demo stays available without credentials or when requested explicitly", () => {
  const unconfigured = {harnesses: [], defaults: null};
  for (const html of [dialog({engines: unconfigured}), dialog({initialDemo: true})]) {
    assert.match(html, /demo-scenario-select.*无需密钥.*启用澄清提问.*启动演示/s);
    assert.doesNotMatch(html, /目标本地路径|高级设置/);
  }
  assert.match(dialog({engines: unconfigured}), /配置真实引擎/);
  assert.match(dialog({engines: unconfigured, initialPath: "/selected"}), /目标本地路径.*引擎与 API/s);
});
