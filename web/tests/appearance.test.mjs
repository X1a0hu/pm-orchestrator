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
const {readSkin, applySkin} = await vite.ssrLoadModule("/src/utils/skin.ts");
const {SkinPicker} = await vite.ssrLoadModule("/src/components/SkinPicker.tsx");
await vite.close();

function browser(t) {
  const {window, document} = globalThis;
  const storage = new Map();
  const media = Object.assign(new EventTarget(), {matches: true});
  const dataset = {};
  globalThis.document = {documentElement: {dataset}};
  globalThis.window = {
    localStorage: {getItem: key => storage.get(key) ?? null, setItem: (key, value) => storage.set(key, value)},
    matchMedia(query) { assert.equal(query, "(prefers-color-scheme: light)"); return media; },
  };
  t.after(() => {
    if (window === undefined) delete globalThis.window;
    else globalThis.window = window;
    if (document === undefined) delete globalThis.document;
    else globalThis.document = document;
  });
  return {storage, media, dataset};
}

test("old palette choices survive upgrades and corrupt values fall back to midnight", t => {
  const {storage} = browser(t);
  assert.equal(readSkin(), "midnight");
  for (const id of ["midnight", "daylight", "classic", "system"]) {
    storage.set("pm-orch-skin", id);
    assert.equal(readSkin(), id);
  }
  for (const id of ["", "invalid", "constructor", "__proto__"]) {
    storage.set("pm-orch-skin", id);
    assert.equal(readSkin(), "midnight");
  }
});

test("system changes the visible colors while preserving the choice, then detaches for fixed themes", t => {
  const {media, dataset} = browser(t);
  const unsubscribe = applySkin("system");
  assert.equal(dataset.skin, "daylight");
  media.matches = false;
  media.dispatchEvent(new Event("change"));
  assert.equal(dataset.skin, "midnight");
  assert.equal(readSkin(), "system");
  unsubscribe();
  applySkin("classic");
  media.matches = true;
  media.dispatchEvent(new Event("change"));
  assert.equal(dataset.skin, "classic");
  assert.equal(readSkin(), "classic");
});

test("the appearance picker exposes one selected option and keeps every action non-submitting", () => {
  const html = renderToStaticMarkup(createElement(SkinPicker, {skin: "classic"}));
  assert.match(html, /切换外观，当前为经典蓝.*aria-haspopup="dialog"/);
  assert.match(html, /<dialog .*深色.*浅色.*aria-pressed="true".*经典蓝.*跟随系统/s);
  assert.equal(html.match(/aria-pressed="true"/g)?.length, 1);
  assert.equal(html.match(/<button type="button"/g)?.length, 6);
});
