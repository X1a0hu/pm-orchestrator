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
  selectedHasPlan?: boolean;
  selectedRecovery?: "redispatch" | "verification";
  needle: string;
  onSelect: (id: string) => void;
  onNew: (path?: string, demo?: boolean) => void;
  onChange: SessionChange;
}

const demoGroup = "离线演示";
// Only a cue to open the conversation. A list summary cannot authorize a turn.
function attentionLabel(p: ProjectSummary, hasPlan = p.has_plan ?? true, recovery?: Props["selectedRecovery"]) {
  if (p.pending_approval_count || p.status === "waiting_approval") return "待审批";
  if (p.status === "reconciling_operation") return "待核对";
  if (p.running) return "";
  if (p.status === "blocked" && recovery === "verification") return "待验收";
  if ((p.status === "plan" && hasPlan) || (p.status === "blocked" && recovery === "redispatch")) return "待确认";
  if (["waiting_user", "clarifying"].includes(p.status)) return "待回复";
  return "";
}

function activityLabel(p: ProjectSummary) {
  if (p.discussing) return p.executing ? "执行与讨论" : "讨论中";
  return p.executing ? "执行中" : "进行中";
}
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
        requestAnimationFrame(() => {
          const panel = menu.current;
          if (!panel?.offsetHeight) return;
          const below = window.innerHeight - box.bottom;
          const above = below < panel.offsetHeight + 11 && box.top > below;
          const top = above ? box.top - panel.offsetHeight - 3 : box.bottom + 3;
          panel.style.left = Math.max(8, box.right - panel.offsetWidth) + "px";
          panel.style.top = Math.max(8, Math.min(top, window.innerHeight - panel.offsetHeight - 8)) + "px";
        });
      }}>
      <Ellipsis size={16} />
    </button>
    <div id={id} popover="auto" className="session-menu" ref={menu}
      onToggle={event => {
        if (event.newState === "open") event.currentTarget.querySelector<HTMLButtonElement>("button:enabled")?.focus({preventScroll: true});
      }}
      onKeyDown={event => {
        if (!["ArrowUp", "ArrowDown", "Home", "End"].includes(event.key)) return;
        event.preventDefault();
        const buttons = Array.from(event.currentTarget.querySelectorAll<HTMLButtonElement>("button:enabled"));
        const delta = event.key === "ArrowUp" ? -1 : 1;
        const index = event.key === "Home" ? 0 : event.key === "End" ? buttons.length - 1
          : (buttons.indexOf(document.activeElement as HTMLButtonElement) + delta + buttons.length) % buttons.length;
        buttons[index]?.focus();
      }}
      onClick={() => menu.current?.hidePopover()}>
      {children}
    </div>
  </>;
}

type Prompt = { project: ProjectSummary; action: "rename" | "archive" | "trash" | "purge" };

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
    if (action === "rename") ref.current?.querySelector("input")?.select();
    else ref.current?.querySelector<HTMLButtonElement>(".dialog-foot button")?.focus();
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
              <p>{action === "archive" ? "可从「已归档会话」恢复。未发送的输入不会保留。" : action === "trash"
                ? "会话可从回收站恢复，项目文件不受影响。"
                : "会话、工单、审批和执行记录将永久删除，无法恢复。不会删除项目文件。"}</p>
              {project.is_primary && <p>此操作会解除主会话绑定。</p>}
            </>}
        {error && <span role="alert">{error}</span>}
      </div>
      <div className="dialog-foot">
        <button type="button" className="btn" disabled={busy} onClick={onClose}>取消</button>
        <button type="submit" className={action === "rename" || action === "archive" ? "btn btn--primary" : "btn btn--danger"}
          disabled={busy || (action === "rename" && !title.trim())}>
          {action === "rename" ? "保存" : labels[action]}
        </button>
      </div>
    </form>
  </dialog>;
}

export function SessionTree({ projects, workspace, selectedId, selectedHasPlan, selectedRecovery, needle, onSelect, onNew, onChange }: Props) {
  const key = "pm-orch-folders:" + workspace;
  const [folded, setFolded] = useState<string[]>(() => {
    try {
      const saved = JSON.parse(readPreference(key) ?? "[]");
      return Array.isArray(saved) ? saved : [];
    } catch { return []; }
  });
  const [collapsed, setCollapsed] = useState(() => readPreference("pm-orch-collapse-projects") === "1");
  const [filter, setFilter] = useState<"running" | "pending" | null>(null);
  const attentionFor = (p: ProjectSummary) => p.project_id === selectedId
    ? attentionLabel(p, selectedHasPlan, selectedRecovery) : attentionLabel(p);
  const pending = projects.filter(p => p.session_state === "active" && attentionFor(p)).length;
  const running = projects.filter(p => p.session_state === "active" && p.running).length;
  const filtering = filter && (filter === "running" ? running : pending) > 0 ? filter : null;
  useEffect(() => { if (!filtering) setFilter(null); }, [filtering]);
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
    } else if (!filtering || (filtering === "running" ? p.running : attentionFor(p))) {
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
  async function move(p: ProjectSummary, action: "restore" | "primary" | "unprimary") {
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
    const title = p.title || p.user_request || "未命名会话";
    const attention = attentionFor(p);
    const archived = p.session_state === "archived";
    const trashed = p.session_state === "trashed";
    const status = attention === "待验收" ? "可继续验收" :
      p.status === "blocked" && attention === "待确认" ? "重新派工待确认" : statusLabel(p.status);
    const subtitle = [folder(p), p.running ? activityLabel(p) : status, "v" + p.current_spec_version,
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
            {attention ? <span className="session-attention">{p.running && <i className="session-busy-dot" role="img" aria-label={activityLabel(p)}/>}
              {attention}{p.pending_approval_count > 1 ? " " + p.pending_approval_count : ""}</span>
              : p.running ? <span className="session-running">{activityLabel(p)}</span>
              : <time className="roster-time" dateTime={p.updated_at}>{sessionTime(p.updated_at)}</time>}
          </button>}
      <More label={"会话操作：" + title}>
        {canBePrimary(p) && <button type="button" disabled={busy} onClick={() => void move(p, p.is_primary ? "unprimary" : "primary")}>
          {p.is_primary ? <><PinOff size={15} />取消主会话</> : <><Pin size={15} />设为主会话</>}
        </button>}
        {!trashed && <button type="button" onClick={() => setPrompt({ project: p, action: "rename" })}>
          <Pencil size={15} />重命名
        </button>}
        {archived || trashed
          ? <button type="button" disabled={busy} onClick={() => void move(p, "restore")}><RotateCcw size={15} />恢复会话</button>
          : <button type="button" disabled={busy} onClick={() => setPrompt({project: p, action: "archive"})}><Archive size={15} />归档会话</button>}
        <button type="button" className="danger" onClick={() => setPrompt({ project: p, action: trashed ? "purge" : "trash" })}>
          <Trash2 size={15} />{trashed ? "彻底删除" : "移入回收站"}
        </button>
      </More>
    </div>;
  }

  return <div className="roster-group session-tree">
    <div className="session-heading">
      <button type="button" className="roster-group-head roster-group-toggle" aria-expanded={!collapsed || !!needle} disabled={!!needle}
        onClick={() => collapse(!collapsed)}>
        <span className="roster-group-title">
          <ChevronDown size={14} className={collapsed && !needle ? "group-chevron is-collapsed" : "group-chevron"} />
          项目会话
        </span>
        {!pending && !running && <span className="group-count">{[...groups.values()].reduce((sum, group) => sum + group.length, 0)}</span>}
      </button>
      {running > 0 && <button type="button" className="session-filter session-filter-running" aria-pressed={filtering === "running"}
        title={filtering === "running" ? "显示全部会话" : "只看正在讨论或执行的会话"}
        onClick={() => { setFilter(filtering === "running" ? null : "running"); collapse(false); }}>
        进行中 {running}
      </button>}
      {pending > 0 && <button type="button" className="session-filter" aria-pressed={filtering === "pending"}
        title={filtering === "pending" ? "显示全部会话" : "只看待处理会话"}
        onClick={() => { setFilter(filtering === "pending" ? null : "pending"); collapse(false); }}>
        待处理 {pending}
      </button>}
    </div>
    {(!collapsed || needle) && paths.map(path => {
      const demo = path === demoGroup;
      const open = !!needle || !!filtering || !folded.includes(path);
      const name = basename(path);
      const duplicate = paths.some(other => other !== path && basename(other) === name);
      const FolderIcon = open ? FolderOpen : Folder;
      return <div key={path}>
        <div className="session-folder">
          <button type="button" className="folder-toggle" title={path} aria-expanded={open} disabled={!!needle || !!filtering}
            onClick={() => saveFolded(open ? [...folded, path] : folded.filter(p => p !== path))}>
            <FolderIcon size={16} />
            <span>{name}</span>
            {duplicate && <small dir="rtl">{path.slice(0, -name.length)}</small>}
          </button>
          <button type="button" className="icon-btn" aria-label={name + " 新建会话"} title="新建会话"
            onClick={() => onNew(demo ? undefined : path, demo)}><Plus size={16} /></button>
          {!demo && <More label={"项目操作：" + name}>
            <button type="button" onClick={async () => {
              try { await navigator.clipboard.writeText(path); }
              catch { setError("无法复制路径：" + path); }
            }}><Copy size={15} />复制项目路径</button>
          </More>}
        </div>
        {open && groups.get(path)!.map(row)}
      </div>;
    })}
    {!paths.length && (!collapsed || needle) && <span className="session-empty">{needle ? "当前工作区没有匹配的会话" : "暂无会话"}</span>}
    {!filtering && (["archived", "trashed"] as const).map(state => {
      const Icon = state === "archived" ? Archive : Trash2;
      const expanded = needle ? inactive[state].length > 0 : bin === state;
      return <div key={state}>
        <button type="button" className="session-bin" aria-expanded={expanded} disabled={!!needle} onClick={() => setBin(expanded ? null : state)}>
          <Icon size={15} />{state === "archived" ? "已归档会话" : "回收站"}
          <span className="mono-xs">{inactive[state].length}</span>
          <ChevronDown size={13} className={expanded ? "group-chevron" : "group-chevron is-collapsed"} />
        </button>
        {expanded && (inactive[state].length ? inactive[state].map(row) : <span className="session-empty">暂无会话</span>)}
      </div>;
    })}
    {error && <div className="session-error" role="alert">{error}
      <button type="button" className="icon-btn" aria-label="关闭" onClick={() => setError("")}><X size={14} /></button>
    </div>}
    {prompt && <SessionDialog prompt={prompt} onChange={onChange} onClose={() => setPrompt(null)} />}
  </div>;
}
