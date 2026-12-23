import { useLayoutEffect, useRef, useState, type KeyboardEvent } from "react";
import { createPortal } from "react-dom";
import {
  ArrowLeft, ArrowRight, ArrowUp, FolderOpen, FolderPlus, FolderX, LoaderCircle, PencilLine, RefreshCw, Search, X,
} from "lucide-react";
import { useWorkspaces } from "../utils/workspaces";
import { childPath, folderNameError } from "../utils/folders";
import { useFolderBrowser } from "../utils/useFolderBrowser";
import { FolderBreadcrumbs, FolderContents, FolderShortcuts } from "./FolderBrowser";

interface PathFieldsProps {
  workspace: string;
  path: string;
  setPath: (path: string) => void;
  create: boolean;
  setCreate: (create: boolean) => void;
}

const pathInput = {spellCheck: false, autoCapitalize: "none", autoComplete: "off", autoCorrect: "off"};

export function PathFields({workspace, path, setPath, create, setCreate}: PathFieldsProps) {
  const [open, setOpen] = useState(false);
  const input = useRef<HTMLInputElement>(null);
  useLayoutEffect(() => {
    const node = input.current;
    if (node && document.activeElement !== node) node.scrollLeft = node.scrollWidth;
  }, [path, open]);
  function select(target: string, make: boolean) {
    setPath(target);
    setCreate(make);
    setOpen(false);
  }
  return <div className="field">
    <label className="field-label" htmlFor="task-folder">目标本地路径</label>
    <div className="task-folder-row">
      <input id="task-folder" ref={input} className="input mono" {...pathInput} required value={path} title={path}
        onKeyDown={event => { if (event.key === "Enter" && !event.nativeEvent.isComposing) event.preventDefault(); }}
        onChange={event => { setPath(event.target.value); setCreate(false); }}/>
      <button type="button" className="btn" aria-haspopup="dialog" aria-label="浏览本地目录" onClick={() => setOpen(true)}>
        <FolderOpen size={16} aria-hidden/>浏览
      </button>
    </div>
    {(create || (path && path !== workspace)) && <label className="checkbox-row">
      <input type="checkbox" checked={create} onChange={event => setCreate(event.target.checked)}/>
      如果文件夹不存在，启动任务时创建
    </label>}
    {open && createPortal(<WorkspaceDialog workspace={workspace} initialPath={path || workspace} initialCreate={create}
      forTask onConfirm={select} onClose={() => setOpen(false)}/>, document.body)}
  </div>;
}

interface WorkspaceDialogProps {
  workspace: string;
  initialPath?: string;
  initialCreate?: boolean;
  forTask?: boolean;
  allowReselect?: boolean;
  onConfirm: (path: string, create: boolean, existing: boolean) => Promise<void> | void;
  onClose: () => void;
}

export function WorkspaceDialog({workspace, initialPath = workspace, initialCreate = false, forTask = false,
  allowReselect = false, onConfirm, onClose}: WorkspaceDialogProps) {
  const dialog = useRef<HTMLDialogElement>(null);
  const editButton = useRef<HTMLButtonElement>(null);
  const newButton = useRef<HTMLButtonElement>(null);
  const selectButton = useRef<HTMLButtonElement>(null);
  const search = useRef<HTMLInputElement>(null);
  const contents = useRef<HTMLDivElement>(null);
  const returnTo = useRef<"edit" | "new" | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [revision, setRevision] = useState(0);
  const {entries, loading, error: listError} = useWorkspaces(workspace, {revision});
  const {folder, pending, problem, query, setQuery, address, setAddress, newName, setNewName,
    open, openSaved, edit, back, retry, propose} = useFolderBrowser(initialPath, initialCreate);
  const current = folder?.current_path ?? "";
  const parent = folder?.parent_path;
  const creating = newName !== null;
  const editing = address !== null;
  const nameError = creating ? folderNameError(newName, folder?.entries ?? []) : "";
  const target = creating && !nameError ? childPath(current, newName) : current;
  const known = entries.find(item => item.path === target);
  const same = !forTask && workspace === target && !allowReselect;
  const unavailable = known?.session_count === null;
  const blocked = busy || !!pending || !!problem || !current || editing || !!nameError || unavailable || same || (!forTask && loading);
  const title = forTask ? "选择任务文件夹" : "切换本地工作区";

  useLayoutEffect(() => {
    const node = dialog.current!;
    node.showModal();
    return () => node.close();
  }, []);
  useLayoutEffect(() => { setError(""); }, [pending, address, newName]);
  useLayoutEffect(() => {
    if (contents.current) contents.current.scrollTop = 0;
    if (returnTo.current) {
      (returnTo.current === "edit" ? editButton : newButton).current?.focus();
      returnTo.current = null;
    }
    // Keep keyboard users inside the browser when the row they activated disappears.
    if (!pending && document.activeElement === document.body) contents.current?.focus({preventScroll: true});
  }, [folder, pending, query, editing, creating]);

  function cancelEditor() {
    if (editing) {
      returnTo.current = "edit";
      setAddress(null);
      if (!folder) open(workspace);
    } else if (creating) {
      returnTo.current = "new";
      setNewName(null);
    } else if (query) {
      setQuery("");
      search.current?.focus();
    } else onClose();
  }

  function handleKey(event: KeyboardEvent<HTMLDialogElement>) {
    // This picker can also sit above the new-session form.
    event.stopPropagation();
    if (busy || event.nativeEvent.isComposing || event.keyCode === 229) return;
    if (event.altKey && event.key === "ArrowUp" && parent) {
      event.preventDefault();
      open(parent);
    } else if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "l") {
      event.preventDefault();
      edit();
    } else if (event.key === "Escape") {
      event.preventDefault();
      cancelEditor();
    } else if ((event.target === search.current || event.target === contents.current) &&
        (event.key === "ArrowDown" || event.key === "Enter" || event.key === "ArrowUp")) {
      event.preventDefault();
      const selector = event.key === "ArrowUp" ? ".folder-rows button:last-child" : ".folder-rows button";
      contents.current?.querySelector<HTMLButtonElement>(selector)?.focus();
    } else if (event.target instanceof HTMLInputElement && event.key === "Enter") {
      event.preventDefault();
      if (address?.trim()) open(address);
      else if (creating) selectButton.current?.focus();
    }
  }

  async function confirm() {
    if (blocked) return;
    setBusy(true);
    setError("");
    try {
      await onConfirm(target, creating, !creating && (!!known || !!folder?.has_pm_state));
    } catch (err) {
      setError(err instanceof Error ? err.message : "无法打开工作区");
    } finally {
      setBusy(false);
    }
  }

  const newFolder = <button type="button" className="btn" ref={newButton} disabled={!folder || !!pending || editing}
    onClick={() => { setQuery(""); setNewName(""); }}>
    <FolderPlus size={17} aria-hidden/>新建文件夹
  </button>;

  return <dialog className="app-dialog folder-dialog" ref={dialog} aria-label={title} onKeyDown={handleKey}
    onCancel={event => { event.preventDefault(); event.stopPropagation(); if (!busy) cancelEditor(); }}
    onClick={event => { if (!busy && event.target === event.currentTarget) onClose(); }}>
    <div className="folder-frame" aria-busy={busy}>
      <div className="dialog-head">
        <FolderOpen size={24} aria-hidden/>
        <div>
          <h2 className="ask-card-title">{title}</h2>
          <p>{forTask ? "仅用于本次任务，不会切换当前工作区。" : "会话保留在各自的工作区，重启后会打开所选文件夹。"}</p>
        </div>
        <button type="button" className="icon-btn" disabled={busy} aria-label="关闭" onClick={onClose}><X size={18} aria-hidden/></button>
      </div>
      <div className="folder-toolbar" inert={busy}>
        {editing ? <>
          <input className="input mono" aria-label="目标本地路径" placeholder="输入或粘贴路径" {...pathInput}
            autoFocus onFocus={event => event.currentTarget.select()} value={address} onChange={event => setAddress(event.target.value)}/>
          <button type="button" className="btn" disabled={!address.trim()} onClick={() => open(address)}>前往<ArrowRight size={15} aria-hidden/></button>
          <button type="button" className="icon-btn" aria-label="取消编辑路径" onClick={cancelEditor}><X size={17} aria-hidden/></button>
        </> : <>
          <button type="button" className="icon-btn folder-back" disabled={!back} title="后退" aria-label="后退" onClick={back}>
            <ArrowLeft size={18} aria-hidden/>
          </button>
          <button type="button" className="folder-up" disabled={!parent} onClick={() => parent && open(parent)}
            title="返回上一级 (Alt + ↑)" aria-label="返回上一级">
            <ArrowUp size={17} aria-hidden/><span>上一级</span>
          </button>
          <div className="folder-address">
            <FolderBreadcrumbs path={current || initialPath} hasParent={!!parent} onOpen={open}/>
            <button type="button" className="icon-btn" aria-label="输入路径" title="输入路径" ref={editButton} onClick={edit}>
              <PencilLine size={15} aria-hidden/><span>输入路径</span>
            </button>
          </div>
          <button type="button" disabled={!!pending} className="icon-btn" aria-label="刷新目录" title="刷新目录"
            onClick={() => { setRevision(revision + 1); if (problem) retry(); else open(current || workspace); }}>
            <RefreshCw size={16} aria-hidden/>
          </button>
        </>}
      </div>
      <div className="folder-browser" inert={busy}>
        <FolderShortcuts workspace={workspace} current={current} workspaces={entries} recent={folder?.recent_workspaces ?? []}
          loading={loading} error={listError} onOpen={openSaved}/>
        <div className="folder-main">
          {!creating && !problem && !pending && !!folder?.entries.length && <div className="folder-tools">
            <div className="folder-search">
              <Search size={16} aria-hidden/>
              <input aria-label="筛选子文件夹" placeholder="筛选子文件夹" value={query} {...pathInput}
                disabled={editing} ref={search} onChange={event => setQuery(event.target.value)}/>
              {query && <button type="button" className="icon-btn" aria-label="清除筛选" onClick={() => { setQuery(""); search.current?.focus(); }}>
                <X size={15} aria-hidden/>
              </button>}
            </div>
            {newFolder}
          </div>}
          <div className="folder-contents" ref={contents} aria-busy={!!pending} tabIndex={-1}>
            {pending ? <div className="folder-message" role="status"><LoaderCircle className="model-refreshing" size={24} aria-hidden/>正在读取文件夹…</div>
              : problem ? <div className="folder-message">
                <FolderX size={33} aria-hidden/>
                <strong role="alert">{problem.message}</strong>
                <p className="mono">{problem.visit.path}</p>
                <div className="folder-recovery">
                  <button type="button" className="folder-link" onClick={back ?? (() => open(workspace))}>返回</button>
                  <button type="button" className="folder-link" onClick={retry}>重试</button>
                  {problem.missing && <button type="button" className="btn" onClick={propose}><FolderPlus size={16} aria-hidden/>新建此文件夹</button>}
                </div>
              </div>
              : creating ? <div className="folder-create">
                <label htmlFor="new-folder-name"><FolderPlus size={19} aria-hidden/>新建文件夹</label>
                <input id="new-folder-name" className="input" placeholder="输入文件夹名称" autoFocus {...pathInput} value={newName}
                  aria-invalid={!!newName && !!nameError} aria-describedby="new-folder-hint" onChange={event => setNewName(event.target.value)}/>
                <p id="new-folder-hint" role="status" className={newName && nameError ? "field-helper--error" : ""}>
                  {(newName && nameError) || (forTask ? "将在启动任务时创建文件夹。" : "确认切换时才会创建文件夹。")}
                </p>
                <button type="button" className="folder-link" onClick={cancelEditor}>取消新建</button>
              </div>
              : folder && <FolderContents folder={folder} query={query} workspace={forTask || allowReselect ? "" : workspace} newFolder={newFolder}
                onOpen={open} onReset={() => { setQuery(""); search.current?.focus(); }}/>}
          </div>
        </div>
      </div>
      {(error || unavailable) && <div role="alert" className="folder-error">{error || "工作区暂不可用，请刷新目录后重试。"}</div>}
      <div className="dialog-foot">
        <div className="folder-selection" role="status">
          <span>{creating ? nameError ? "上级目录" : "待新建文件夹" : same ? "当前工作区" : "已选文件夹"}</span>
          <strong className="mono" dir="rtl" title={target}><bdi>{target || "—"}</bdi></strong>
        </div>
        <button type="button" className="btn" disabled={busy} onClick={onClose}>取消</button>
        <button type="button" className="btn btn--primary" ref={selectButton} disabled={blocked} onClick={confirm}>
          {busy ? "切换中…" : forTask ? "选择文件夹" : creating ? "新建并切换" : "切换工作区"}
        </button>
      </div>
    </div>
  </dialog>;
}
