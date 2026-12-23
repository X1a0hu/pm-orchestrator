import { Fragment, useLayoutEffect, useRef, type ReactNode } from "react";
import { ArrowUp, ChevronDown, ChevronRight, Folder, FolderOpen, GitBranch, HardDrive, SearchX } from "lucide-react";
import type { WorkspaceBrowseResponse, WorkspaceEntry } from "../types/api";
import { filterFolders, folderCrumbs, folderShortcuts, splitFolder } from "../utils/folders";

export function FolderShortcuts({workspace, current, workspaces, recent, loading, error, onOpen}: {
  workspace: string;
  current: string;
  workspaces: WorkspaceEntry[];
  recent: string[];
  loading: boolean;
  error: string;
  onOpen: (path: string) => void;
}) {
  const groups = folderShortcuts(workspaces, recent);
  const names = new Map<string, number>();
  for (const {items} of groups) for (const {path} of items) {
    const {name} = splitFolder(path);
    names.set(name, (names.get(name) ?? 0) + 1);
  }
  return <>
    <nav className="folder-shortcuts" aria-label="快速访问" aria-busy={loading}>
      {groups.map(({title, items}) => <section key={title} aria-label={title}>
        <h3>{title}<span>{items.length}</span></h3>
        {items.map(({path, count}) => {
          const {name, parent} = splitFolder(path);
          const active = workspace === path;
          const Icon = current === path ? FolderOpen : Folder;
          return <button key={path} type="button" title={path} disabled={count === null}
            aria-current={current === path ? "location" : undefined} onClick={() => onOpen(path)}>
            <Icon size={17} aria-hidden/>
            <span className="folder-place">
              <strong>{name}</strong>
              {names.get(name)! > 1 && <small dir="rtl"><bdi>{parent}</bdi></small>}
              {count !== undefined && <small>{count === null ? "暂不可用" : count + " 个会话"}</small>}
            </span>
            {active && <span className="folder-current">当前</span>}
          </button>;
        })}
      </section>)}
      {loading && !groups.length && <span className="field-helper">正在读取工作区…</span>}
      {error && <span className="field-helper field-helper--error" role="status">{error}</span>}
    </nav>
    <select className="select folder-select" aria-label="快速访问工作区" value="" disabled={!groups.length}
      onChange={event => onOpen(event.target.value)}>
      <option value="" disabled>{loading ? "正在读取工作区…" : error ? "工作区读取失败，请刷新" : "工作区和最近目录"}</option>
      {groups.map(({title, items}) => <optgroup key={title} label={title}>
        {items.map(({path, count}) => <option key={path} value={path} disabled={count === null}>
          {path}{count === null ? " · 暂不可用" : workspace === path ? " · 当前" : ""}
        </option>)}
      </optgroup>)}
    </select>
  </>;
}

export function FolderBreadcrumbs({path, hasParent, onOpen}: {
  path: string; hasParent: boolean; onOpen: (path: string) => void;
}) {
  const ref = useRef<HTMLDivElement>(null);
  const crumbs = folderCrumbs(path);
  useLayoutEffect(() => {
    const node = ref.current!;
    const showCurrent = () => { node.scrollLeft = node.scrollWidth; };
    showCurrent();
    const observer = new ResizeObserver(showCurrent);
    observer.observe(node);
    return () => observer.disconnect();
  }, [path]);
  return <nav className="folder-location" aria-label="当前位置">
    <div className="folder-crumbs" ref={ref}>{crumbs.map(({name, path: target}, index) => {
      const current = index === crumbs.length - 1;
      const label = name === "/" ? "根目录" : name;
      return <Fragment key={target}>
        {index > 0 && <ChevronRight size={14} aria-hidden/>}
        {current ? <span title={target} aria-current="location">{label}</span>
          : <button type="button" title={target} aria-label={label} disabled={!hasParent} onClick={() => onOpen(target)}>
            {index === 0 ? <HardDrive size={17} aria-hidden/> : label}
          </button>}
      </Fragment>;
    })}</div>
    <div className="folder-jump">
      <strong>{crumbs.at(-1)?.name || "根目录"}</strong>
      {hasParent && <>
        <ChevronDown size={15} aria-hidden/>
        <select aria-label="跳转到上级目录" value={path} onChange={event => onOpen(event.target.value)}>
          {crumbs.map(item => <option key={item.path} value={item.path}>{item.path}</option>)}
        </select>
      </>}
    </div>
  </nav>;
}

export function FolderContents({folder, query, workspace, onOpen, onReset, newFolder}: {
  folder: WorkspaceBrowseResponse;
  query: string;
  workspace: string;
  onOpen: (path: string) => void;
  onReset: () => void;
  newFolder: ReactNode;
}) {
  const rows = filterFolders(folder.entries, query);
  const parent = folder.parent_path;
  const active = folder.current_path === workspace;
  const limited = folder.entries.length >= 200;
  if (!rows.length) return <div className="folder-message" role="status">
    {query.trim() ? <>
      <SearchX size={34} aria-hidden/>
      <strong>没有匹配的文件夹</strong>
      {limited && <p>仅筛选前 200 个文件夹，也可以直接输入路径。</p>}
      <button type="button" className="folder-link" onClick={onReset}>清除筛选</button>
    </> : <>
      <span className="folder-illustration" aria-hidden><span/></span>
      <strong>没有可见的子文件夹</strong>
      <p>{active ? "你正在使用这个工作区。" : "可以直接选择此文件夹，也可以在这里新建。"}</p>
      <div className="folder-recovery">
        {active && parent && <button type="button" className="btn" onClick={() => onOpen(parent)}>
          <ArrowUp size={16} aria-hidden/>查看同级文件夹
        </button>}
        {newFolder}
      </div>
    </>}
  </div>;
  return <div className="folder-rows" role="group" aria-label="子文件夹" onKeyDown={event => {
    if (!(event.target instanceof HTMLButtonElement) || event.altKey || event.metaKey || event.ctrlKey) return;
    const row = event.target;
    const next = event.key === "ArrowDown" ? row.nextElementSibling : event.key === "ArrowUp" ? row.previousElementSibling
      : event.key === "Home" ? event.currentTarget.querySelector("button") : event.key === "End" ? event.currentTarget.lastElementChild : null;
    if (next instanceof HTMLButtonElement) { event.preventDefault(); next.focus(); }
  }}>
    <div className="folder-count" role="status">
      {query.trim() ? "匹配 " + rows.length + " 个文件夹" : rows.length + " 个文件夹"}
      {limited && <span>仅列出前 200 个，可直接输入路径</span>}
    </div>
    {rows.map(item => <button type="button" key={item.name} title={item.path} onClick={() => onOpen(item.path)}>
      <Folder size={20} aria-hidden/>
      <span className="folder-name">{item.name}</span>
      {item.is_git_repo && <span className="folder-git"><GitBranch size={13} aria-hidden/>Git</span>}
      {item.has_pm_state && <span className="folder-state">{item.path === workspace ? "当前" : "已有记录"}</span>}
      <ChevronRight size={16} aria-hidden/>
    </button>)}
  </div>;
}
