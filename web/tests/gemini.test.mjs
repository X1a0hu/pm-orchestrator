import assert from "node:assert/strict";
import test from "node:test";
import {fileURLToPath} from "node:url";
import {createElement} from "react";
import {renderToStaticMarkup} from "react-dom/server";
import {createServer} from "vite";

const vite = await createServer({
  root: fileURLToPath(new URL("..", import.meta.url)), configFile: false,
  server: {middlewareMode: true, hmr: false, ws: false, watch: null}, optimizeDeps: {noDiscovery: true},
});
const {HarnessSettingsDialog} = await vite.ssrLoadModule("/src/components/HarnessSettingsDialog.tsx");
await vite.close();

const gemini = {id: "gemini", display_name: "Gemini", base_url: "https://generativelanguage.googleapis.com/v1beta/openai/",
  default_model: "gemini-helium", suggested_models: ["gemini-helium", "gemini-4-neon", "gemini-4-carbon"]};
function render(stored_key) {
  const custom_api = {configured: true, stored_key, masked_api_key: "****9876", preset: gemini.id,
    model: gemini.default_model, base_url: gemini.base_url};
  const harnesses = [{backend: "antigravity", display_name: "Antigravity", available: true, authenticated: true}];
  return renderToStaticMarkup(createElement(HarnessSettingsDialog, {engines: {harnesses, presets: [gemini], custom_api}}));
}

test("the official Gemini preset fixes the Google endpoint and offers model choices next to the key", () => {
  const html = render(true);
  assert.match(html, /Antigravity · Gemini.*已认证/s);
  assert.match(html, /服务商预设.*aria-pressed="true"[^>]*>Gemini<.*Google AI Studio.*Gemini · 兼容接口/s);
  assert.match(html, /type="url"[^>]*readOnly=""[^>]*generativelanguage\.googleapis\.com\/v1beta\/openai\//i);
  assert.match(html, /常用模型.*gemini-helium.*gemini-4-neon.*gemini-4-carbon/s);
  const input = html.match(/<input id="api-key"[^>]+>/)[0];
  assert.match(input, /type="password".*已保存 \*\*\*\*9876.*value=""/);
  assert.doesNotMatch(input, /required/);
});

test("an environment credential cannot be reused as a stored key", () => {
  const html = render(false);
  assert.match(html, /id="api-key"[^>]*required=""[^>]*value=""/);
  assert.match(html, /当前使用环境配置.*需要重新输入密钥/);
  assert.doesNotMatch(html, /9876|留空保持原密钥/);
});
