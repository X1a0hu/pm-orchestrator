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
const {browseWorkspaces} = await vite.ssrLoadModule("/src/api/client.ts");
const {folderCrumbs, childPath, splitFolder, folderShortcuts, filterFolders, folderNameError} =
  await vite.ssrLoadModule("/src/utils/folders.ts");
const {FolderBreadcrumbs, FolderContents} = await vite.ssrLoadModule("/src/components/FolderBrowser.tsx");
const {PathFields} = await vite.ssrLoadModule("/src/components/WorkspaceDialog.tsx");
await vite.close();

const render = (component, props) => renderToStaticMarkup(createElement(component, props));
const folder = {current_path: "/work", parent_path: "/", entries: [
  {name: "Admin", path: "/work/Admin", is_git_repo: true, has_pm_state: true},
  {name: "设计稿", path: "/work/设计稿"}, {name: "临时 <HTML>", path: "/work/临时 <HTML>"},
]};

test("breadcrumbs retain server path separators, drive roots, spaces and non-ASCII names", () => {
  for (const paths of [
    ["/", "/home", "/home/项目 1", "/home/项目 1/原型"],
    ["C:\\", "C:\\work", "C:\\work\\Tab A"],
    ["\\\\server\\share\\", "\\\\server\\share\\work"],
  ]) {
    assert.deepEqual(folderCrumbs(paths.at(-1)).map(crumb => crumb.path), paths);
    for (const path of paths.slice(1)) {
      const {parent, name} = splitFolder(path);
      assert.equal(childPath(parent, name), path);
    }
  }
  assert.deepEqual(splitFolder("first"), {parent: ".", name: "first"});
  assert.deepEqual(splitFolder("/work/a b/"), {parent: "/work", name: "a b"});
  assert.deepEqual(folderCrumbs("/"), [{path: "/", name: "/"}]);
  const root = render(FolderBreadcrumbs, {path: "/", hasParent: false});
  assert.match(root, /aria-current="location">根目录/);
  assert.doesNotMatch(root, /<button|<select/);
  const limited = render(FolderBreadcrumbs, {path: "/work/root", hasParent: false});
  assert.equal(limited.match(/<button[^>]+disabled=""/g)?.length, 2);
  assert.doesNotMatch(limited, /<select/);
});

test("folder names are single children and duplicate visible names never create a second selection", () => {
  for (const value of ["", "  ", ".", "..", "a/b", "a\\b", "/root", "a\u0000b", "\n", ".git", ".pm-agent", "Admin"]) {
    assert.ok(folderNameError(value, folder.entries), JSON.stringify(value));
  }
  for (const value of ["作品 2026", "project-v1.2", "hello + %", "文档 #1"]) {
    assert.equal(folderNameError(value, folder.entries), "");
  }
});

test("filtering is local, case-insensitive, literal and limited to subfolder names", () => {
  const {entries} = folder;
  assert.equal(filterFolders(entries, "   "), entries);
  for (const [query, index] of [["adMin ", 0], ["计稿", 1], ["<html>", 2]]) {
    assert.deepEqual(filterFolders(entries, query), [entries[index]]);
  }
  for (const query of ["work", ".*", "git"]) assert.deepEqual(filterFolders(entries, query), []);
  const html = render(FolderContents, {folder, query: "", workspace: "/work/Admin"});
  assert.match(html, /Admin.*Git.*当前.*设计稿.*临时 &lt;HTML&gt;/s);
  const filtered = render(FolderContents, {folder, query: "other"});
  assert.match(filtered, /没有匹配的文件夹.*清除筛选/s);
  assert.doesNotMatch(filtered, /没有可见的子文件夹/);
  const empty = render(FolderContents, {folder: {...folder, entries: []}, query: "", workspace: "/work"});
  assert.match(empty, /没有可见的子文件夹.*查看同级文件夹/s);
  assert.doesNotMatch(render(FolderContents, {folder: {...folder, entries: [], parent_path: null}, query: "", workspace: "/work"}), /查看同级文件夹/);
});

test("recent directories never duplicate or re-enable a known unavailable workspace", () => {
  const groups = folderShortcuts([{path: "/work", session_count: 0}, {path: "/saved", session_count: null}],
    ["/saved", "/recent", "/work", "/recent"]);
  assert.deepEqual(groups[0].items, [{path: "/work", count: 0}, {path: "/saved", count: null}]);
  assert.deepEqual(groups[1].items, [{path: "/recent", count: undefined}]);
});

test("a full response explains the search limit and keeps direct path entry discoverable", () => {
  const entries = Array.from({length: 200}, (_, index) => ({name: String(index), path: "/work/" + index}));
  const list = render(FolderContents, {folder: {...folder, entries}, query: "199"});
  assert.match(list, /匹配 1 个文件夹.*仅列出前 200 个.*输入路径/s);
  const empty = render(FolderContents, {folder: {...folder, entries}, query: "200"});
  assert.match(empty, /没有匹配的文件夹.*仅筛选前 200 个.*输入路径/s);
});

test("new tasks keep manual paths and open a separate picker without submitting the task", () => {
  const html = render(PathFields, {workspace: "/work", path: "/work", create: false, setPath() {}, setCreate() {}});
  assert.match(html, /spellCheck="false".*value="\/work"/i);
  assert.match(html, /type="button"[^>]+aria-haspopup="dialog"[^>]+aria-label="浏览本地目录"/);
  assert.doesNotMatch(html, /<dialog|checkbox/);
  const planned = render(PathFields, {workspace: "/work", path: "/work/新建", create: true, setPath() {}, setCreate() {}});
  assert.match(planned, /checkbox" checked="".*启动任务时创建/s);
});

test("directory reads preserve special characters, bypass caches and forward cancellations", async t => {
  const calls = [];
  const controller = new AbortController();
  t.mock.method(globalThis, "fetch", async (url, init) => {
    calls.push([url, init.method ?? "GET", init.cache]);
    if (calls.length === 1) return Response.json(folder);
    return new Promise((_, reject) => init.signal.addEventListener("abort", () => reject(init.signal.reason)));
  });
  assert.deepEqual(await browseWorkspaces(), folder);
  const path = "/work/项目 #1 + ?%";
  const reading = browseWorkspaces(path, controller.signal);
  controller.abort();
  await assert.rejects(reading, {name: "AbortError"});
  assert.deepEqual(calls, [["/api/workspaces/browse", "GET", "no-store"],
    ["/api/workspaces/browse?path=" + encodeURIComponent(path), "GET", "no-store"]]);
});
