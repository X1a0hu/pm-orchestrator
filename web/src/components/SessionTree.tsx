import { useEffect, useId, useRef, useState, type ReactNode } from "react";
import {
  Archive, ChevronDown, Copy, Ellipsis, Folder, FolderOpen, Pencil,
  Pin, PinOff, Plus, RotateCcw, Trash2, X,
} from "lucide-react";
import type { ProjectSummary, SessionChange } from "../types/api";
import { engineLabel, statusLabel } from "../utils/format";
import { readPreference, savePreference } from "../utils/preferences";
import { canBePrimary } from "../utils/primarySession";

interface Props {
  projects: ProjectSummary[];
  workspace: string;
  selectedId: string | null;
  needle: string;
  onSelect: (id: string) => void;
  onNew: (path?: string, demo?: boolean) => void;
  onChange: SessionChange;
}

const demoGroup = "离线演示";
const labels = {
  rename: "重命名会话", archive: "归档会话", restore: "恢复会话",
  trash: "移入回收站", purge: "彻底删除",
};

function sessionTime(value: string) {
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "";
  return date.toDateString() === new Date().toDateString()
    ? date.toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit", hour12: false })
    : `${date.getMonth() + 1}/${date.getDate()}`;
}

function More({ label, children }: { label: string; children: ReactNode }) {
  const id = useId();
  const menu = useRef<HTMLDivElement>(null);
  return <>
    <button type="button" className="icon-btn session-more" title={label} aria-label={label}
      aria-controls={id} popoverTarget={id} onClick={event => {
        const box = event.currentTarget.getBoundingClientRect();
        const style = menu.current!.style;
        style.left = Math.max(8, box.right - 166) + "px";
        const above = box.bottom + 180 > window.innerHeight;
        style.top = above ? "auto" : box.bottom + 3 + "px";
        style.bottom = above ? window.innerHeight - box.top + 3 + "px" : "auto";
      }}>
      <Ellipsis size={16} />
    </button>
    <div id={id} popover="auto" className="session-menu" ref={menu}
      onClick={() => menu.current?.hidePopover()}>
      {children}
    </div>
  </>;
}

type Prompt = { project: ProjectSummary; action: "rename" | "trash" | "purge" };

function SessionDialog({ prompt, onClose, onChange }: {
  prompt: Prompt; onClose: () => void; onChange: SessionChange;
}) {
  const { project, action } = prompt;
  const name = project.title || project.user_request;
  const [title, setTitle] = useState(name.slice(0, 120));
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const ref = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    ref.current?.showModal();
    ref.current?.querySelector("input")?.select();
  }, []);
  return <dialog className="app-dialog session-dialog" ref={ref} aria-label={labels[action]}
    onCancel={event => { event.preventDefault(); if (!busy) onClose(); }}>
    <form onSubmit={async event => {
      event.preventDefault();
      if (busy) return;
      setBusy(true);
      try {
        await onChange(project, action, action === "rename" ? title.trim() : undefined);
        onClose();
      } catch (err) {
        setError(err instanceof Error ? err.message : "操作失败");
        setBusy(false);
      }
    }}>
      <div className="dialog-head">
        <strong>{labels[action]}</strong>
        <button type="button" className="icon-btn" onClick={onClose} disabled={busy} aria-label="关闭">
          <X size={16} />
        </button>
      </div>
      <div className="dialog-body">
        {action === "rename"
          ? <input className="input" aria-label="会话名称" required maxLength={120}
              value={title} onChange={event => setTitle(event.target.value)} />
          : <>
              <strong>{name}</strong>
              <p>{action === "trash"
                ? "会话可从回收站恢复，项目文件不受影响。"
                : "会话、工单、审批和执行记录将永久删除，无法恢复。不会删除项目文件。"}</p>
            </>}
        {error && <span role="alert">{error}</span>}
      </div>
      <div className="dialog-foot">
        <button type="button" className="btn" disabled={busy} onClick={onClose}>取消</button>
        <button type="submit" className={action === "rename" ? "btn btn--primary" : "btn btn--danger"}
          disabled={busy || (action === "rename" && !title.trim())}>
          {action === "rename" ? "保存" : labels[action]}
        </button>
      </div>
    </form>
  </dialog>;
}

export function SessionTree({ projects, workspace, selectedId, needle, onSelect, onNew, onChange }: Props) {
  const key = "pm-orch-folders:" + workspace;
  const [folded, setFolded] = useState<string[]>(() => {
    try {
      const saved = JSON.parse(readPreference(key) ?? "[]");
      return Array.isArray(saved) ? saved : [];
    } catch { return []; }
  });
  const [collapsed, setCollapsed] = useState(() => readPreference("pm-orch-collapse-projects") === "1");
  const [bin, setBin] = useState<"archived" | "trashed" | null>(null);
  const [prompt, setPrompt] = useState<Prompt | null>(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const groups = new Map<string, ProjectSummary[]>();
  const inactive: Record<"archived" | "trashed", ProjectSummary[]> = { archived: [], trashed: [] };
  const folder = (p: ProjectSummary) => p.mode === "demo" ? demoGroup : p.workspace_path || workspace;
  const basename = (path: string) => path.split(/[\\/]/).pop() || path;
  for (const p of projects) {
    const path = folder(p);
    if (needle && ![p.title, p.user_request, p.project_id, path].some(text => text?.toLowerCase().includes(needle))) continue;
    if (p.session_state === "archived" || p.session_state === "trashed") {
      inactive[p.session_state].push(p);
    } else {
      if (!groups.has(path)) groups.set(path, []);
      groups.get(path)!.push(p);
    }
  }
  const paths = [...groups.keys()];
  function saveFolded(next: string[]) {
    setFolded(next);
    savePreference(key, JSON.stringify(next));
  }
  function collapse(value: boolean) {
    setCollapsed(value);
    savePreference("pm-orch-collapse-projects", value ? "1" : "0");
  }
  async function move(p: ProjectSummary, action: "archive" | "restore" | "primary" | "unprimary") {
    setBusy(true);
    setError("");
    try {
      await onChange(p, action);
      if (action === "restore") {
        collapse(false);
        saveFolded(folded.filter(path => path !== folder(p)));
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : "操作失败");
    } finally {
      setBusy(false);
    }
  }

  function row(p: ProjectSummary) {
    const title = p.title || p.user_request;
    const archived = p.session_state === "archived";
    const trashed = p.session_state === "trashed";
    const subtitle = [folder(p), statusLabel(p.status), "v" + p.current_spec_version,
      p.mode === "live" && engineLabel(p.harness_config)].filter(Boolean).join(" · ");
    return <div key={p.project_id} className={selectedId === p.project_id ? "session-row is-active" : "session-row"}>
      {archived || trashed
        ? <div className="session-info" title={title + "\n" + subtitle}>
            <span>{title}</span><small>{basename(folder(p))} · {sessionTime(p.updated_at)}</small>
          </div>
        : <button type="button" className="session-select" onClick={() => onSelect(p.project_id)}
            aria-current={p.project_id === selectedId ? "true" : undefined} title={title + "\n" + subtitle}>
            <span>{title}</span>
            {p.is_primary && <span className="session-pin" title="主会话" aria-label="主会话"><Pin size={13} aria-hidden /></span>}
            {p.pending_approval_count > 0 && <span className="unread-pill unread-pill--warn">{p.pending_approval_count}</span>}
            <time className="roster-time">{sessionTime(p.updated_at)}</time>
          </button>}
      <More label={"会话操作：" + title}>
        {canBePrimary(p) && <button disabled={busy} onClick={() => void move(p, p.is_primary ? "unprimary" : "primary")}>
          {p.is_primary ? <><PinOff size={15} />取消主会话</> : <><Pin size={15} />设为主会话</>}
        </button>}
        {!trashed && <button onClick={() => setPrompt({ project: p, action: "rename" })}>
          <Pencil size={15} />重命名
        </button>}
        {archived || trashed
          ? <button disabled={busy} onClick={() => void move(p, "restore")}><RotateCcw size={15} />恢复会话</button>
          : <button disabled={busy} onClick={() => void move(p, "archive")}><Archive size={15} />归档会话</button>}
        <button className="danger" onClick={() => setPrompt({ project: p, action: trashed ? "purge" : "trash" })}>
          <Trash2 size={15} />{trashed ? "彻底删除" : "移入回收站"}
        </button>
      </More>
    </div>;
  }

  return <div className="roster-group session-tree">
    <button className="roster-group-head roster-group-toggle" aria-expanded={!collapsed || !!needle}
      onClick={() => collapse(!collapsed)}>
      <span className="roster-group-title">
        <ChevronDown size={13} className={collapsed && !needle ? "group-chevron is-collapsed" : "group-chevron"} />
        项目
      </span>
      <span className="mono-xs">{paths.length}</span>
    </button>
    {(!collapsed || needle) && paths.map(path => {
      const demo = path === demoGroup;
      const open = !!needle || !folded.includes(path);
      const name = basename(path);
      const duplicate = paths.some(other => other !== path && basename(other) === name);
      const FolderIcon = open ? FolderOpen : Folder;
      return <div key={path}>
        <div className="session-folder">
          <button className="folder-toggle" title={path} aria-expanded={open}
            onClick={() => saveFolded(open ? [...folded, path] : folded.filter(p => p !== path))}>
            <FolderIcon size={16} />
            <span>{name}</span>
            {duplicate && <small dir="rtl">{path.slice(0, -name.length)}</small>}
          </button>
          <button type="button" className="icon-btn" aria-label={name + " 新建会话"} title="新建会话"
            onClick={() => onNew(demo ? undefined : path, demo)}><Plus size={16} /></button>
          {!demo && <More label={"项目操作：" + name}>
            <button onClick={async () => {
              try { await navigator.clipboard.writeText(path); }
              catch { setError("无法复制路径：" + path); }
            }}><Copy size={15} />复制项目路径</button>
          </More>}
        </div>
        {open && groups.get(path)!.map(row)}
      </div>;
    })}
    {!paths.length && !collapsed && <span className="session-empty">{needle ? "没有匹配的会话" : "暂无会话"}</span>}
    {(["archived", "trashed"] as const).map(state => {
      const Icon = state === "archived" ? Archive : Trash2;
      const expanded = needle ? inactive[state].length > 0 : bin === state;
      return <div key={state}>
        <button className="session-bin" aria-expanded={expanded} onClick={() => setBin(expanded ? null : state)}>
          <Icon size={15} />{state === "archived" ? "已归档会话" : "回收站"}
          <span className="mono-xs">{inactive[state].length}</span>
          <ChevronDown size={13} className={expanded ? "group-chevron" : "group-chevron is-collapsed"} />
        </button>
        {expanded && (inactive[state].length ? inactive[state].map(row) : <span className="session-empty">暂无会话</span>)}
      </div>;
    })}
    {error && <div className="session-error" role="alert">{error}
      <button className="icon-btn" aria-label="关闭" onClick={() => setError("")}><X size={14} /></button>
    </div>}
    {prompt && <SessionDialog prompt={prompt} onChange={onChange} onClose={() => setPrompt(null)} />}
  </div>;
}
