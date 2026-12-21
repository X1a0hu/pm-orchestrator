import { useEffect, useMemo, useRef, useState } from "react";
import { BookOpen, ChevronRight, Plus } from "lucide-react";
import { forgetMemory, searchMemory, updateMemory } from "../api/client";
import type {
  MemoryEdit, MemoryEntry, MemoryHeader, MemoryPage, MemorySession, MemorySource, MemoryView, ProjectDetailResponse,
} from "../types/api";
import { formatTime, memberLabel, shortHash } from "../utils/format";
import { CloseIcon } from "./Icons";

const labels: Record<MemoryView, string> = {
  todo: "待办", decision: "团队决策", history: "变更记录", sources: "消息来源", members: "成员记忆",
};
const statuses: Record<MemoryEntry["status"], string> = {
  open: "待处理", in_progress: "进行中", done: "已完成", cancelled: "已撤销",
  proposed: "待确认", confirmed: "已确认", withdrawn: "已撤回",
};
const actions: Record<MemoryEdit["action"], string> = {
  add: "新增", update: "编辑", start: "开始", complete: "完成", cancel: "撤销待办", reopen: "重新打开",
  confirm: "确认决策", withdraw: "撤回决策",
};
const transitions: Record<MemoryEntry["status"], MemoryEdit["action"][]> = {
  open: ["start", "complete", "update", "cancel"], in_progress: ["complete", "update", "cancel"],
  cancelled: ["reopen"], done: ["reopen"], proposed: ["confirm", "update", "withdraw"],
  confirmed: ["update", "withdraw"], withdrawn: [],
};
const guidance: Record<MemoryView, string> = {
  todo: "待办供后续规划参考。开始和完成只更新清单，不会派工或触发验收。",
  decision: "仅已确认的版本会随下次确认的计划交给成员。编辑后需重新确认，撤回后停止下发。",
  history: "这里保留每次变更的版本，可按记录 ID 检索。",
  sources: "可查找本项目对话和顾问回复。附件、审批和成员私有笔记不参与检索。",
  members: "私有摘要只交给对应成员。工作区或规格变化时，旧结论需要重新核实。",
};

function actorLabel(actor: string) {
  if (actor === "user") return "你";
  if (actor === "pm") return "PM";
  if (actor.startsWith("consult:")) return memberLabel(actor.slice(8)) + " · 顾问";
  if (!actor.startsWith("worker:") && !actor.startsWith("answer:")) return actor;
  const [channel, role, instance] = actor.split(":");
  return memberLabel(decodeURIComponent(role), decodeURIComponent(instance)) + " · " + decodeURIComponent(instance)
    + (channel === "answer" ? " · 只读答疑" : "");
}

export function ProjectMemory({detail, workspace, createdAt, onChange}: {
  detail: ProjectDetailResponse; workspace: string; createdAt: string; onChange: () => void;
}) {
  const [open, setOpen] = useState(false);
  const projectId = detail.view.project_id;
  const session = useMemo(() => ({projectId, workspace, created_at: createdAt}), [projectId, workspace, createdAt]);
  const counts = detail.memory_counts ?? {};
  return <>
    <button type="button" className="memory-trigger" onClick={() => setOpen(true)}>
      <BookOpen size={16} aria-hidden />记忆与待办
      <span>{(counts.open ?? 0) + (counts.in_progress ?? 0)} 未完成 · {counts.proposed ?? 0} 待确认</span>
      <ChevronRight size={15} aria-hidden />
    </button>
    {open && <MemoryDialog session={session} detail={detail} onChange={onChange} onClose={() => setOpen(false)} />}
  </>;
}

function MemoryDialog({session, detail, onChange, onClose}: {
  session: MemorySession; detail: ProjectDetailResponse; onChange: () => void; onClose: () => void;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const [view, setView] = useState<MemoryView>("todo");
  const [search, setSearch] = useState("");
  const [filters, setFilters] = useState({query: "", source_id: "", offset: 0});
  const [page, setPage] = useState<MemoryPage>();
  const [draft, setDraft] = useState<MemoryEdit>();
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [refresh, setRefresh] = useState(0);
  const running = detail.running;
  useEffect(() => {
    const el = dialog.current!;
    el.showModal();
    return () => el.close();
  }, []);
  useEffect(() => {
    const controller = new AbortController();
    setPage(undefined);
    setError("");
    void searchMemory(session, view, filters, controller.signal).then(result => {
      if (!controller.signal.aborted) setPage(result);
    }).catch(reason => {
      if (!controller.signal.aborted) setError(reason instanceof Error ? reason.message : "读取失败");
    });
    return () => controller.abort();
  }, [session, view, filters, refresh, running]);

  function select(next: MemoryView, query = "", source_id = "") {
    setView(next);
    setSearch(query);
    setFilters({query, source_id, offset: 0});
    setDraft(undefined);
  }

  async function commit(update: MemoryEdit | MemoryHeader) {
    setBusy(true);
    setError("");
    try {
      if ("actor" in update) await forgetMemory(session, update);
      else await updateMemory(session, update);
      setDraft(undefined);
      if ("action" in update && (update.action === "add" || update.action === "update")) select(update.kind);
      setRefresh(n => n + 1);
      onChange();
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "保存失败");
    } finally {
      setBusy(false);
    }
  }

  function makeDraft(edit: MemoryEdit) {
    setDraft(edit);
    setError("");
    dialog.current?.scrollTo({top: 0});
  }

  function fromSource(source: MemorySource, kind: MemoryEntry["kind"]) {
    select(kind);
    makeDraft({kind, action: "add", source_id: source.source_id, text: source.text});
  }

  return <dialog className="app-dialog memory-dialog" ref={dialog} aria-label="记忆与待办"
    onCancel={e => { e.preventDefault(); if (!busy) onClose(); }}>
    <header className="dialog-head"><h2 className="ask-card-title">记忆与待办</h2>
      <button className="icon-btn" aria-label="关闭" type="button" disabled={busy} onClick={onClose}>
        <CloseIcon size={16} />
      </button>
    </header>
    <div className="dialog-body">
      {!draft && <div className="segment-row" role="group" aria-label="记忆分类">
        {(Object.keys(labels) as MemoryView[]).map(key => <button type="button" key={key} className="segment-btn"
          disabled={busy} aria-pressed={view === key} onClick={() => select(key)}>{labels[key]}</button>)}
      </div>}
      <p className="field-helper">{guidance[view]}</p>
      {error && <div className="memory-actions" role="alert">
        <span className="field-helper field-helper--error">{error}</span>
        <button type="button" className="btn" disabled={busy} onClick={() => { setDraft(undefined); setRefresh(n => n + 1); }}>
          刷新记录
        </button>
      </div>}
      {draft ? <MemoryEditor draft={draft} busy={busy} onSave={commit}
        onCancel={() => { setError(""); setDraft(undefined); }} /> : <>
        {view !== "members" && <form className="memory-actions" onSubmit={event => {
          event.preventDefault();
          select(view, search.trim());
        }}>
          <input type="search" className="input" maxLength={128} aria-label="搜索记录" placeholder="搜索记录"
            value={search} onChange={e => setSearch(e.target.value)} />
          <button type="submit" className="btn" disabled={busy}>搜索</button>
          {(view === "decision" || view === "todo") && <button type="button" className="btn btn--primary"
            disabled={busy} onClick={() => makeDraft({action: "add", kind: view})}>
            <Plus size={14} aria-hidden />新增{labels[view]}
          </button>}
        </form>}
        {filters.source_id && <div className="memory-actions"><code>{filters.source_id}</code>
          <button type="button" className="btn" disabled={busy} onClick={() => select(view)}>全部来源</button></div>}
        {!page && !error && <p role="status">正在读取…</p>}
        {page?.rows.length === 0 && <p role="status" className="field-helper">
          {filters.query || filters.source_id ? "找不到匹配的记录" : "还没有" + labels[view]}
        </p>}
        {page?.rows.map(row => {
          if ("item_id" in row) return <MemoryCard key={row.item_id + row.version} entry={row}
            history={view === "history"} busy={busy} onDraft={makeDraft} onCommit={commit}
            onSource={id => select("sources", "", id)} onHistory={id => select("history", id)} />;
          if ("source_id" in row) return <article key={row.source_id} className="drawer-card">
            <strong>{actorLabel(row.actor)} · {formatTime(row.created_at)}</strong>
            <small>{row.source_id}</small>
            <div className="memory-text">{row.text}</div>
            <div className="memory-actions">
              <button className="btn" type="button" onClick={() => fromSource(row, "todo")}>转为待办</button>
              <button className="btn" type="button" onClick={() => fromSource(row, "decision")}>提议决策</button>
              {row.message_id && <button className="btn" type="button" onClick={() => select("sources", "", row.message_id)}>原问题</button>}
            </div>
          </article>;
          const stale = row.snapshot !== detail.view.current_snapshot || Boolean(row.spec_version && row.spec_version !== detail.view.current_spec_version);
          return <article key={row.actor} className="drawer-card">
            <strong>{actorLabel(row.actor)}</strong>
            <small>{row.updated_at ? formatTime(row.updated_at) : "旧版记录"} · {row.versions || 1} 次记录
              {row.spec_version ? " · 规格 v" + row.spec_version : ""} · {shortHash(row.snapshot)}{stale && " · 需重新核对"}</small>
            <div className="memory-actions"><button type="button" className="btn btn--danger" disabled={busy || running}
              onClick={() => { if (window.confirm("清除此成员的全部私有摘要？公开消息、团队决策和交付记录将保留。")) void commit(row); }}>
              清除私有摘要
            </button></div>
          </article>;
        })}
        {page && (page.has_more || filters.offset > 0) && <div className="memory-actions">
          <button type="button" className="btn" disabled={busy || !filters.offset}
            onClick={() => setFilters({...filters, offset: filters.offset - 10})}>上一页</button>
          <span>第 {1 + filters.offset / 10} 页</span>
          <button type="button" className="btn" disabled={busy || !page.has_more}
            onClick={() => setFilters({...filters, offset: filters.offset + 10})}>下一页</button>
        </div>}
      </>}
    </div>
  </dialog>;
}

export function MemoryCard({entry, history, busy, onDraft, onCommit, onSource, onHistory}: {
  entry: MemoryEntry; history: boolean; busy: boolean;
  onDraft: (draft: MemoryEdit) => void; onCommit: (edit: MemoryEdit) => void;
  onSource: (id: string) => void; onHistory: (id: string) => void;
}) {
  const {kind, item_id, version, status} = entry;
  function act(action: MemoryEdit["action"]) {
    const edit = {kind, item_id, version, action};
    if (action === "complete") return onDraft({...edit, text: entry.text});
    if (action === "update") return onDraft({...edit, text: entry.text, owner: entry.owner, dependencies: entry.dependencies,
      target_revision: entry.target_revision, applies_to: entry.applies_to});
    onCommit(edit);
  }
  return <article className="drawer-card">
    <div className="memory-actions">
      <span className="chip chip--accent">{statuses[status]}</span>
      <code>{item_id} · v{version}</code>
      {entry.target_revision && <span>目标计划 v{entry.target_revision}</span>}
    </div>
    <div className="memory-text">{entry.text}</div>
    {entry.owner && <span>负责人　{entry.owner}</span>}
    {!!entry.applies_to.length && <span>适用成员　{entry.applies_to.join("、")}</span>}
    {!!entry.dependencies.length && <span>依赖　{entry.dependencies.join("、")}</span>}
    {entry.evidence && <span>完成依据　{entry.evidence}</span>}
    <small>{entry.updated_by === "legacy" ? "旧版导入" : actorLabel(entry.updated_by)} · {formatTime(entry.updated_at)}
      {entry.source_revision ? " · 来自计划 v" + entry.source_revision : ""}</small>
    <div className="memory-actions">
      {!history && transitions[status].map(action => <button type="button" className="btn" key={action}
        disabled={busy} onClick={() => act(action)}>{actions[action]}</button>)}
      {entry.source_id && <button type="button" className="btn" disabled={busy} onClick={() => onSource(entry.source_id)}>查看来源</button>}
      {!history && <button type="button" className="btn" disabled={busy} onClick={() => onHistory(entry.item_id)}>版本记录</button>}
    </div>
  </article>;
}

const ids = (text: string) => text.split(/[,，、\s]+/).filter(Boolean);

function MemoryEditor({draft, busy, onSave, onCancel}: {
  draft: MemoryEdit; busy: boolean; onSave: (edit: MemoryEdit) => void; onCancel: () => void;
}) {
  const {kind, action, version, item_id, source_id} = draft;
  const complete = action === "complete";
  const [text, setText] = useState(complete ? "" : draft.text ?? "");
  const [owner, setOwner] = useState(draft.owner ?? "");
  const [list, setList] = useState((kind === "todo" ? draft.dependencies : draft.applies_to)?.join(", ") ?? "");
  const [target, setTarget] = useState(String(draft.target_revision ?? ""));
  const limit = complete ? 1500 : 5000;
  return <form className="drawer-card" onSubmit={event => {
    event.preventDefault();
    const edit = {kind, action, version, item_id};
    if (complete) return onSave({...edit, evidence: text.trim()});
    const scope = kind === "todo" ? {owner, dependencies: ids(list)} : {applies_to: ids(list)};
    const reference = action === "add" && source_id ? {source_id} : {};
    onSave({...edit, ...reference, text: text.trim(), ...scope, target_revision: target ? Number(target) : null});
  }}>
    <strong>{actions[action]}{labels[kind]}</strong>
    {complete && <div className="memory-text">{draft.text}</div>}
    <label className="field">{complete ? "完成依据" : "正文"}
      <textarea className="textarea" required value={text} rows={4} onChange={e => setText(e.target.value)} />
      {text.length > limit && <span className="field-helper field-helper--error">请精简至 {limit} 字以内</span>}
    </label>
    {!complete && <>
      {kind === "todo" && <label className="field">负责人
        <input className="input" value={owner} maxLength={128} onChange={e => setOwner(e.target.value)} />
      </label>}
      <label className="field">{kind === "todo" ? "依赖的待办 ID，用逗号分隔" : "适用角色或成员 ID，用逗号分隔，留空代表全队"}
        <input className="input" value={list} onChange={e => setList(e.target.value)} />
      </label>
      <label className="field">目标计划版本（可选）
        <input type="number" className="input" min="1" step="1" value={target} onChange={e => setTarget(e.target.value)} />
      </label>
    </>}
    <div className="memory-actions">
      <button type="submit" className="btn btn--primary" disabled={busy || !text.trim() || text.length > limit}>
        {complete ? "确认完成" : "保存"}
      </button>
      <button type="button" className="btn" disabled={busy} onClick={onCancel}>取消</button>
    </div>
  </form>;
}
