import type { WorkspaceBrowseEntry, WorkspaceEntry } from "../types/api";

// Paths come from the server, which may be running a different OS from the browser.
function pathRoot(path: string) {
  return path.match(/^(?:\/|[a-z]:[\\/]|\\\\[^\\]+\\[^\\]+\\?)/i)?.[0] ?? "";
}

export function folderCrumbs(path: string) {
  const root = pathRoot(path);
  const crumbs = root ? [{path: root, name: root}] : [];
  const parts = path.slice(root.length);
  for (const match of parts.matchAll(root === "/" ? /[^/]+/g : /[^\\/]+/g)) {
    crumbs.push({name: match[0], path: path.slice(0, root.length + match.index + match[0].length)});
  }
  return crumbs;
}

export function splitFolder(path: string) {
  const parts = folderCrumbs(path);
  return {parent: parts.at(-2)?.path ?? ".", name: parts.at(-1)?.name ?? ""};
}

export function childPath(parent: string, name: string) {
  const separator = parent.startsWith("/") || !parent.includes("\\") ? "/" : "\\";
  return parent + (parent.endsWith(separator) ? "" : separator) + name;
}

export function folderNameError(name: string, entries: WorkspaceBrowseEntry[]) {
  if (!name.trim()) return "请输入文件夹名称";
  if (name === "." || name === ".." || /[\\/\x00-\x1f\x7f-\x9f]/.test(name)) return "请输入单个文件夹名称，不要包含路径";
  if (name === ".git" || name === ".pm-agent") return "不能使用工作区内部目录名";
  if (entries.some(item => item.name === name)) return "这里已有同名文件夹";
  return "";
}

export function filterFolders(entries: WorkspaceBrowseEntry[], query: string) {
  const needle = query.trim().toLowerCase();
  return needle ? entries.filter(item => item.name.toLowerCase().includes(needle)) : entries;
}

export function folderShortcuts(workspaces: WorkspaceEntry[], recent: string[]) {
  const known = new Set(workspaces.map(item => item.path));
  const other = Array.from(new Set(recent)).filter(path => !known.has(path));
  return [
    {title: "所有工作区", items: workspaces.map(({path, session_count}) => ({path, count: session_count}))},
    {title: "最近目录", items: other.map(path => ({path, count: undefined}))},
  ].filter(group => group.items.length);
}
