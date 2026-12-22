import { useEffect, useRef, useState } from "react";
import { browseWorkspaces } from "../api/client";
import { useWorkspaces } from "../utils/workspaces";
import type { WorkspaceBrowseResponse, WorkspaceEntry } from "../types/api";
import { CloseIcon } from "./Icons";

interface PathFieldsProps {
  path: string;
  setPath: (path: string) => void;
  create: boolean;
  setCreate: (create: boolean) => void;
  expanded?: boolean;
  workspaces?: WorkspaceEntry[];
}

export function PathFields({ path, setPath, create, setCreate, expanded = false, workspaces = [] }: PathFieldsProps) {
  const [open, setOpen] = useState(expanded);
  const [folder, setFolder] = useState<WorkspaceBrowseResponse>();
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(false);
  const known = new Set(workspaces.map(item => item.path));
  const recent = folder?.recent_workspaces.filter(item => !known.has(item)) ?? [];
  const picker = workspaces.length ? "所有工作区" : "最近工作区";

  useEffect(() => {
    if (!open) return;
    let cancelled = false;
    setLoading(true);
    setError("");
    const timer = window.setTimeout(async () => {
      try {
        const result = await browseWorkspaces(path || undefined);
        if (!cancelled) setFolder(result);
      } catch (err) {
        if (!cancelled) setError(err instanceof Error ? err.message : "无法读取目录");
      } finally {
        if (!cancelled) setLoading(false);
      }
    }, 180);
    return () => {
      cancelled = true;
      window.clearTimeout(timer);
    };
  }, [path, open]);

  return (
    <div className="field">
      <label className="field-label">
        目标本地路径
        <input className="input mono" required value={path} onChange={e => setPath(e.target.value)} />
      </label>
      <div className="path-row">
        <button type="button" className="btn" aria-expanded={open} onClick={() => setOpen(!open)}>
          {open ? "收起目录" : "浏览本地目录"}
        </button>
        <label className="checkbox-row">
          <input type="checkbox" checked={create} onChange={e => setCreate(e.target.checked)} />
          目录不存在时自动新建
        </label>
      </div>
      {open && <>
        {(folder || workspaces.length > 0) && <select className="select" aria-label={picker} value=""
          onChange={e => setPath(e.target.value)}>
          <option value="" disabled>{picker}</option>
          {workspaces.map(item => <option key={item.path} value={item.path} disabled={item.session_count === null}>
            {item.path}{item.session_count === null ? " · 暂不可用" : ""}
          </option>)}
          {recent.length > 0 && <optgroup label="最近目录">
            {recent.map(item => <option key={item}>{item}</option>)}
          </optgroup>}
        </select>}
        <div className="folder-list" aria-busy={loading}>
          {loading ? "正在读取…" : error ? <span role="status">{error}</span> : folder && <>
            <button type="button" disabled={!folder.parent_path}
              onClick={() => setPath(folder.parent_path!)}>上级目录</button>
            {folder.entries.map(item => (
              <button type="button" key={item.name} onClick={() => setPath(item.path)}>
                <span className="roster-name">{item.name}</span>
                {item.is_git_repo && <span className="chip">Git</span>}
                {item.has_pm_state && <span className="chip chip--ok">已有记录</span>}
              </button>
            ))}
            {!folder.entries.length && <span className="field-helper">没有可见子目录</span>}
          </>}
        </div>
      </>}
    </div>
  );
}

interface WorkspaceDialogProps {
  workspace: string;
  onSwitch: (path: string, create: boolean, existing: boolean) => Promise<void>;
  onClose: () => void;
}

export function WorkspaceDialog({ workspace, onSwitch, onClose }: WorkspaceDialogProps) {
  const ref = useRef<HTMLDialogElement>(null);
  const [path, setPath] = useState(workspace);
  const [create, setCreate] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const {entries: workspaces} = useWorkspaces(workspace);
  useEffect(() => {
    const dialog = ref.current!;
    dialog.showModal();
    return () => dialog.close();
  }, []);

  return (
    <dialog ref={ref} className="app-dialog" aria-label="切换本地工作区"
      onCancel={e => { e.preventDefault(); if (!busy) onClose(); }}>
      <form onSubmit={async e => {
        e.preventDefault();
        setBusy(true);
        try {
          await onSwitch(path, create, !create && workspaces.some(item => item.path === path));
          onClose();
        } catch (err) {
          setError(err instanceof Error ? err.message : "切换失败");
          setBusy(false);
        }
      }}>
        <div className="dialog-head">
          <h2 className="ask-card-title">切换本地工作区</h2>
          <button type="button" disabled={busy} className="icon-btn" aria-label="关闭" onClick={onClose}>
            <CloseIcon size={15} />
          </button>
        </div>
        <div className="dialog-body">
          <span className="field-helper">工作台重启后会自动打开所选目录。历史会话保留在各自的工作区里。</span>
          <PathFields {...{ path, setPath, create, setCreate, workspaces }} expanded />
          {error && <span role="alert" className="field-helper field-helper--error">{error}</span>}
        </div>
        <div className="dialog-foot">
          <button type="button" className="btn" disabled={busy} onClick={onClose}>取消</button>
          <button className="btn btn--primary" disabled={busy || !path.trim()}>
            {busy ? "切换中…" : "切换工作区"}
          </button>
        </div>
      </form>
    </dialog>
  );
}
