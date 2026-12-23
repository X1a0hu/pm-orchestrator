import { useState } from "react";
import { Check, ChevronDown, Folder, FolderOpen, MessagesSquare, Plus, RefreshCw } from "lucide-react";
import type { WorkspaceSession } from "../types/api";
import { readPreference, savePreference } from "../utils/preferences";
import { useWorkspaces } from "../utils/workspaces";

export interface WorkspaceNavigation {
  disabled: boolean;
  switching: string | null;
  browse: () => void;
  open: (path: string, session?: WorkspaceSession) => Promise<void>;
}

interface Props {
  workspace: string;
  activeCount: number;
  needle: string;
  navigation: WorkspaceNavigation;
}

const nameOf = (path: string) => path.split(/[\\/]/).pop() || path;
const foldKey = "pm-orch-collapse-workspaces";

export function WorkspaceList({ workspace, activeCount, needle, navigation }: Props) {
  const [collapsed, setCollapsed] = useState(() => readPreference(foldKey) === "1");
  const [revision, setRevision] = useState(0);
  const [expanded, setExpanded] = useState<string | null>(null);
  const searching = !!needle;
  const visible = searching || !collapsed;

  // Load counts by default. Fetch titles for a single preview, or once for
  // local filtering when entering search. Never send the user's search text.
  const {entries, loading, error, setError} = useWorkspaces(workspace, {sessions: searching, revision});

  async function open(path: string, session?: WorkspaceSession) {
    setError("");
    try { await navigation.open(path, session); }
    catch (err) { setError(err instanceof Error ? err.message : "切换工作区失败"); }
  }

  const names = new Map<string, number>();
  for (const row of entries) {
    const name = nameOf(row.path);
    names.set(name, (names.get(name) ?? 0) + 1);
  }
  const rows = entries.map(row => {
    const { path, sessions } = row;
    const current = path === workspace;
    const name = nameOf(path);
    const duplicate = names.get(name)! > 1;
    const label = duplicate ? path : name;
    const count = current ? activeCount : row.session_count;
    const pathMatch = path.toLowerCase().includes(needle);
    const matches = !searching ? [] : sessions?.filter(s =>
      [s.title, s.project_id].some(value => value.toLowerCase().includes(needle))) ?? [];
    if (searching && !pathMatch && !matches.length) return null;
    const preview = !current && (!!matches.length || expanded === path);
    const Icon = current ? FolderOpen : Folder;
    return <div key={path} className="workspace-item">
      <div className={"workspace-row" + (current ? " is-current" : "")}>
        <button type="button" className="workspace-select" title={path} aria-current={current ? "location" : undefined}
          disabled={current || count === null || navigation.disabled} onClick={() => void open(path)}>
          <Icon size={16} aria-hidden/>
          <span className="visually-hidden">{current ? "当前工作区" : "切换到工作区"}</span>
          <span className="workspace-name"><span>{name}</span>
            {duplicate && <small dir="rtl">{path.slice(0, -name.length)}</small>}
          </span>
          <span className="workspace-count">{navigation.switching === path ? "切换中…" : count ?? "暂不可用"}</span>
          {count !== null && navigation.switching !== path && <span className="visually-hidden">个会话</span>}
        </button>
        {current ? <span className="workspace-mark"><Check size={15} aria-hidden/></span> :
          count && !matches.length ? <button type="button" className="icon-btn" aria-expanded={preview}
            title="预览会话" aria-label={"预览工作区会话 " + label}
            onClick={() => setExpanded(preview ? null : path)}>
            <ChevronDown size={15} aria-hidden className={preview ? "group-chevron" : "group-chevron is-collapsed"}/>
          </button> : <span className="workspace-mark"/>}
      </div>
      {preview && <WorkspacePreview key={searching ? "search" : revision} path={path} workspace={workspace}
        matches={matches.length ? matches : sessions} disabled={navigation.disabled} open={open}/>}
    </div>;
  }).filter(Boolean);

  return <section className="roster-group workspace-list" aria-label="所有工作区">
    <div className="workspace-heading">
      <button type="button" className="roster-group-head roster-group-toggle" aria-expanded={visible}
        disabled={searching} onClick={() => {
          setCollapsed(!collapsed);
          savePreference(foldKey, collapsed ? "0" : "1");
        }}>
        <span className="roster-group-title"><ChevronDown size={14} aria-hidden
          className={visible ? "group-chevron" : "group-chevron is-collapsed"}/>所有工作区</span>
        <span className="group-count">{loading && !entries.length ? "…" : rows.length}</span>
      </button>
      <button type="button" className="icon-btn" title="刷新工作区列表" aria-label="刷新工作区列表"
        disabled={loading} onClick={() => setRevision(r => r + 1)}><RefreshCw size={14} aria-hidden/></button>
      <button type="button" className="icon-btn" title="打开其他工作区" aria-label="打开其他工作区"
        disabled={navigation.disabled} onClick={navigation.browse}><Plus size={17} aria-hidden/></button>
    </div>
    {visible && <div aria-busy={loading}>
      {rows}
      {!loading && !error && !rows.length && <span className="session-empty">{searching ? "没有匹配的工作区" : "暂无可用工作区"}</span>}
    </div>}
    {error && <div role="alert" className="session-error">{error}</div>}
  </section>;
}

function WorkspacePreview({path, workspace, matches, disabled, open}: {
  path: string; workspace: string; matches?: WorkspaceSession[];
  disabled: boolean; open: WorkspaceNavigation["open"];
}) {
  const {entries, error} = useWorkspaces(workspace, {path, sessions: true, enabled: !matches});
  const rows = matches ?? entries.find(row => row.path === path)?.sessions;
  return <div className="workspace-preview">
    {error ? <span role="alert">{error}</span> : !rows?.length
      ? <span role="status">{rows ? "暂无会话" : "正在加载会话…"}</span>
      : rows.map(session => <button type="button" key={session.project_id} disabled={disabled}
        title={session.title} onClick={() => void open(path, session)}>
        <MessagesSquare size={13} aria-hidden/><span>{session.title || "未命名会话"}</span>
      </button>)}
  </div>;
}
