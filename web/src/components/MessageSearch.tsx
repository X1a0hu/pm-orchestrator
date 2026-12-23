import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { ArrowRight, ChevronDown, Search, X } from "lucide-react";
import { listWorkspaces, searchMessages, type MessageHit, type MessageSearchPage } from "../api/client";
import type { ProjectSummary } from "../types/api";
import { previewedSession } from "../utils/workspaces";

type Props = {
  initial: string;
  workspace: string;
  projects: ProjectSummary[];
  onSelect: (hit: MessageHit) => void;
  onClose: () => void;
};

const speaker = (role: MessageHit["role"]) => role === "pm" ? "PM" : "我";

export function MessageContext({hit}: {hit: MessageHit}) {
  return <>
    {hit.previous && <p><b>{speaker(hit.previous.role)}</b> {hit.previous.text}</p>}
    <p className="message-hit-focus"><b>{speaker(hit.role)}</b> {hit.before}<mark>{hit.match}</mark>{hit.after}</p>
    {hit.next && <p><b>{speaker(hit.next.role)}</b> {hit.next.text}</p>}
  </>;
}

function sentAt(value: string) {
  const date = new Date(value);
  return Number.isNaN(date.valueOf()) ? "" : date.toLocaleString("zh-CN", {
    year: "numeric", month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit", hour12: false,
  });
}

// The server splits the redacted match. Don't run user input as a pattern or
// interpret Python code-point offsets as UTF-16 offsets in JavaScript.
export function SearchResult({hit, onOpen, opening}: {
  hit: MessageHit; onOpen: () => void; opening: boolean;
}) {
  const start = Array.from(hit.before);
  const end = Array.from(hit.after);
  const title = hit.title || "未命名会话";
  return <details className="message-hit">
    <summary>
      <span className="message-hit-title">
        <strong title={title}>{title}</strong><time dateTime={hit.sent_at}>{sentAt(hit.sent_at)}</time>
        <ChevronDown size={15} aria-hidden/>
      </span>
      <span className="message-hit-snippet" dir="auto">
        <b>{speaker(hit.role)}</b> {start.length > 25 && "…"}{start.slice(-25).join("")}
        <mark>{hit.match}</mark>{end.slice(0, 45).join("")}{end.length > 45 && "…"}
      </span>
    </summary>
    <div className="message-hit-context">
      <MessageContext hit={hit}/>
      <button type="button" className="btn" disabled={opening} onClick={onOpen}>
        打开会话<ArrowRight size={14} aria-hidden/>
      </button>
    </div>
  </details>;
}

export function MessageSearch({initial, workspace, projects, onSelect, onClose}: Props) {
  const dialog = useRef<HTMLDialogElement>(null);
  const input = useRef<HTMLInputElement>(null);
  const controller = useRef<AbortController | null>(null);
  const latestProjects = useRef(projects);
  useLayoutEffect(() => { latestProjects.current = projects; }, [projects]);
  const [query, setQuery] = useState(initial);
  const [cursors, setCursors] = useState<number[]>([]);
  const [page, setPage] = useState<MessageSearchPage>();
  const [phase, setPhase] = useState<"search" | "open" | null>(null);
  const [error, setError] = useState("");
  const tooLong = Array.from(query.trim()).length > 128;

  function reset() {
    controller.current?.abort();
    setError("");
    setPhase(null);
    setPage(undefined);
  }

  async function find(previous: number[]) {
    reset();
    if (!query.trim() || tooLong) return;
    const next = new AbortController();
    controller.current = next;
    setCursors(previous);
    setPhase("search");
    try {
      const result = await searchMessages(workspace, query.trim(), previous.at(-1), next.signal);
      if (!next.signal.aborted) {
        setPage(result);
        dialog.current?.scrollTo(0, 0);
      }
    } catch (err) {
      if (!next.signal.aborted) setError(err instanceof Error ? err.message : "消息搜索失败");
    } finally {
      if (!next.signal.aborted) setPhase(null);
    }
  }

  useEffect(() => {
    const element = dialog.current!;
    element.showModal();
    input.current?.select();
    void find([]);
    return () => { controller.current?.abort(); element.close(); };
  }, [workspace]);

  async function open(hit: MessageHit) {
    if (phase || !previewedSession(projects, hit)) return;
    const next = new AbortController();
    controller.current = next;
    setError("");
    setPhase("open");
    try {
      // A different tab can switch workspaces, archive a session or reuse its
      // ID while the dialog is open. Never navigate using the ID alone.
      const current = await listWorkspaces({workspace, sessions: true, signal: next.signal});
      if (next.signal.aborted) return;
      const sessions = current.workspaces.find(entry => entry.path === workspace)?.sessions;
      if (current.workspace !== workspace || !previewedSession(latestProjects.current, hit) || !sessions?.some(session =>
        session.project_id === hit.project_id && session.created_at === hit.created_at)) {
        setPage(undefined);
        throw new Error("工作区或会话已变化，请刷新页面后重试。");
      }
      dialog.current?.close();
      onSelect(hit);
    } catch (err) {
      if (!next.signal.aborted) {
        setError(err instanceof Error ? err.message : "无法打开会话");
        dialog.current?.scrollTo(0, 0);
      }
    } finally {
      if (!next.signal.aborted) setPhase(null);
    }
  }

  function close() {
    controller.current?.abort();
    dialog.current?.close();
    onClose();
  }

  const hits = page?.hits.filter(hit => previewedSession(projects, hit)) ?? [];
  const nextBefore = page?.next_before;
  return <dialog className="app-dialog message-search" ref={dialog} aria-label="搜索消息"
    onCancel={event => { event.preventDefault(); close(); }}>
    <div className="dialog-head">
      <strong>搜索消息</strong>
      <span title={workspace}>{workspace.split(/[\\/]/).pop() || workspace}</span>
      <button type="button" className="icon-btn" aria-label="关闭消息搜索" onClick={close}><X size={17}/></button>
    </div>
    <div className="dialog-body">
      <form onSubmit={event => { event.preventDefault(); void find([]); }}>
        <input ref={input} type="search" className="input" aria-label="消息关键词" placeholder="输入消息中的文字"
          required autoComplete="off" value={query} onChange={event => { reset(); setQuery(event.target.value); }}/>
        <button type="submit" className="btn btn--primary" disabled={!query.trim() || tooLong || !!phase}>
          <Search size={15} aria-hidden/>搜索
        </button>
      </form>
      <p className="field-helper">只搜索当前工作区中你和 PM 的对话，跳过含附件的轮次。展开结果可查看上下文。</p>
      {tooLong && <p role="alert">请输入不超过 128 个字符的关键词。</p>}
      {error && <p role="alert">{error}</p>}
      <p role="status" aria-atomic="true">
        {phase === "search" ? "正在搜索消息…" : phase === "open" ? "正在核对会话…" : page && (
          hits.length ? "本页找到 " + hits.length + " 条消息" : page.next_before || cursors.length
            ? "本页没有匹配的消息" : "没有找到匹配的消息"
        )}
      </p>
      {page && hits.length !== page.hits.length && <p className="field-helper">部分会话已变化，请刷新页面核对。</p>}
      {hits.length > 0 && <div className="message-hits">{hits.map(hit =>
        <SearchResult key={JSON.stringify([hit.project_id, hit.created_at, hit.seq])} hit={hit}
          onOpen={() => void open(hit)} opening={phase === "open"}/>
      )}</div>}
    </div>
    {page && (nextBefore || cursors.length > 0) && <div className="dialog-foot">
      {cursors.length > 0 && <button type="button" className="btn" disabled={!!phase}
        onClick={() => void find(cursors.slice(0, -1))}>上一页</button>}
      {nextBefore && <button type="button" className="btn" disabled={!!phase}
        onClick={() => void find([...cursors, nextBefore])}>查找更早的消息</button>}
    </div>}
  </dialog>;
}
