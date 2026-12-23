import { useLayoutEffect, useRef, useState } from "react";
import { ArrowRight, ChevronDown, ClipboardList, Folder, History, ListChecks, LockKeyhole, Search, SlidersHorizontal, X } from "lucide-react";
import type { FeatureSettings, ProjectDetailResponse, WorkOrder } from "../types/api";
import { memberLabel, shortHash, statusLabel } from "../utils/format";
import { baselineRecheck } from "../utils/progress";
import { ticketLabel, workOrderList } from "../utils/workOrders";
import { taskPreview } from "./TaskContent";
import { BotAvatar } from "./BotAvatar";
import { MenuIcon, PlusIcon } from "./Icons";
import { ReworkCard, type GrantRework } from "./ReworkCard";
import { ReviewText } from "./ReviewPage";
import { OrderState, WorkOrderDetail } from "./WorkOrderDetail";

interface WorkOrdersViewProps {
  detail: ProjectDetailResponse | null;
  features?: FeatureSettings;
  onOpenMobileSidebar: () => void;
  onOpenNewDialog: () => void;
  onInspectBot: (instanceId: string) => void;
  onOpenPm: () => void;
  onGrant: GrantRework;
}

function Progress({detail, orders, next, onOpenPm}: {
  detail: ProjectDetailResponse; orders: WorkOrder[]; next: string; onOpenPm: () => void;
}) {
  const {view} = detail;
  const accepted = orders.filter(o => o.status === "accepted").length;
  const submitted = accepted + orders.filter(o => o.status === "awaiting_review").length;
  const running = orders.filter(o => o.status === "in_progress");
  const changedBlock = detail.candidate_changed && view.status === "blocked";
  const comparing = baselineRecheck(detail);
  const stage = comparing ? "基线复测中" : next ? "待处理" : changedBlock ? "已阻断 · 文件已变更" : detail.candidate_changed ? "需重新核验" :
    view.status === "execution" && running.length && running.every(o => o.phase === "verification")
      ? "独立验收中" : statusLabel(view.status);
  const summary = detail.brief?.summary || view.user_request;
  return <section className="orders-overview" aria-label="本轮进度">
    <div className="orders-overview-main">
      <div className="orders-overview-title">
        <h1>本轮进度</h1>
        {!!view.current_spec_version && <span className="orders-version">规格 v{view.current_spec_version}</span>}
        <span className="orders-phase" data-state={comparing ? "execution" :
          next || (detail.candidate_changed && !changedBlock) ? "waiting" : view.status}>{stage}</span>
        {next && <button type="button" className="orders-link" onClick={onOpenPm}>去对话{next}<ArrowRight size={14} aria-hidden/></button>}
      </div>
      {summary && <ReviewText lines={2} key={view.current_spec_version} label="分工摘要" text={summary} className="orders-brief"/>}
    </div>
    {orders.length > 0 && <div className="orders-meter" role="status" aria-atomic="true">
      <div>
        <span>已提交 <b>{submitted}</b> / {orders.length}</span>
        <progress aria-label="本轮工单提交进度" value={submitted} max={orders.length}/>
      </div>
      <div>
        <span>{detail.candidate_changed && accepted > 0 ? "上次验收" : "已验收"} <b>{accepted}</b> / {orders.length}</span>
        <progress aria-label="本轮工单验收进度" value={accepted} max={orders.length}/>
      </div>
    </div>}
  </section>;
}

function SearchMatch({match, query}: {match: {label: string; text: string}; query: string}) {
  const {label, text} = match;
  const at = text.toLowerCase().indexOf(query.toLowerCase());
  const end = at + query.length;
  return <span className="ticket-summary ticket-match" title={text}>
    <strong>{label}</strong>{at > 9 ? "…" : ""}{text.slice(Math.max(0, at - 9), at)}
    <mark>{text.slice(at, end)}</mark>{text.slice(end, end + 80)}
  </span>;
}

export function WorkOrdersView({detail, features, onOpenMobileSidebar,
  onOpenNewDialog, onInspectBot, onOpenPm, onGrant}: WorkOrdersViewProps) {
  const [query, setQuery] = useState("");
  const [showHistory, setShowHistory] = useState(false);
  const [statusFilter, setStatusFilter] = useState("all");
  const [selectedId, setSelectedId] = useState("");
  const list = useRef<HTMLDivElement>(null);
  const panel = useRef<HTMLElement>(null);
  const search = useRef<HTMLInputElement>(null);
  const {current, history, historical, scope, results, visible, active, options, next} = workOrderList(detail, {
    showHistory, statusFilter, query, selectedId, features,
  });
  const folder = detail?.workspace_path?.split(/[\\/]/).filter(Boolean).at(-1);
  const subtitle = [folder, detail?.title].filter(Boolean).join(" · ");

  // An active ticket can be far down a long batch. Scroll only the desktop list,
  // leaving the page and the keyboard focus where the user put them.
  useLayoutEffect(() => {
    const rows = list.current?.querySelector<HTMLElement>(".orders-rows");
    if (!rows || rows.scrollHeight <= rows.clientHeight) return;
    const selected = rows.querySelector('[aria-pressed="true"]');
    if (!selected) return;
    const {top, bottom} = rows.getBoundingClientRect();
    const rect = selected.getBoundingClientRect();
    if (rect.top < top || rect.bottom > bottom) rows.scrollTop += rect.top - top - (rows.clientHeight - rect.height) / 2;
  }, [active?.order.order_id, statusFilter, query]);

  function resetFilters() {
    setQuery("");
    setStatusFilter("all");
  }
  function switchScope(past: boolean) {
    setShowHistory(past);
    setSelectedId("");
    resetFilters();
  }
  function inspect(id: string) {
    setSelectedId(id);
    requestAnimationFrame(() => {
      const target = panel.current;
      if (!target) return;
      const rect = target.getBoundingClientRect();
      const listRect = list.current?.getBoundingClientRect();
      const stacked = rect.left === listRect?.left;
      if (stacked || rect.top < (listRect?.top ?? 0)) {
        target.scrollIntoView({block: "start"});
        if (stacked) target.focus({preventScroll: true});
      }
    });
  }
  function backToList() {
    const button = list.current?.querySelector<HTMLButtonElement>('.order-ticket[aria-pressed="true"]');
    button?.scrollIntoView({block: "center"});
    button?.focus({preventScroll: true});
  }

  return <section className="main-stage review-page orders-page" aria-label="工单与进度总览">
    <header className="stage-header">
      <div className="stage-header-left">
        <button type="button" className="icon-btn mobile-menu-btn" aria-label="打开侧栏" onClick={onOpenMobileSidebar}>
          <MenuIcon size={16}/>
        </button>
        <div className="stage-title-stack">
          <span className="stage-title">工单与进度</span>
          <span className="stage-subtitle" title={detail?.view.project_id}>{subtitle || (detail ? "当前会话" : "选择会话查看工单")}</span>
        </div>
      </div>
      <button type="button" className="btn btn--primary" onClick={onOpenNewDialog}><PlusIcon size={14}/>新建任务</button>
    </header>
    <div className="page-scroll"><div className="page-inner">
      {detail && <Progress detail={detail} orders={current} next={next} onOpenPm={onOpenPm}/>}
      {detail && !historical && <ReworkCard detail={detail} onGrant={onGrant}/>}
      {!detail?.view.work_orders.length ? <div className="orders-empty panel-card">
        <ClipboardList aria-hidden size={28}/>
        <h2>{detail ? "尚未生成工单" : "选择一个项目会话"}</h2>
        <p>{detail ? "确认方案并完成分工后，可在这里查看负责人和执行进度。" : "从侧栏选择会话，或新建任务开始分工。"}</p>
        <button className="btn" type="button" onClick={detail ? onOpenPm : onOpenNewDialog}>{detail ? "回到对话" : "新建任务"}</button>
      </div> : <div className="orders-layout">
        <div className="orders-list panel-card" ref={list} role="region" aria-label="工单列表">
          <div className="orders-filters">
            <div className="orders-switch" role="group" aria-label="工单批次">
              <button type="button" aria-pressed={!historical} onClick={() => { if (historical) switchScope(false); }}>
                <ListChecks size={16} aria-hidden/>本轮 <span>{current.length}</span>
              </button>
              {history.length > 0 && <button type="button" aria-pressed={historical} onClick={() => { if (!historical) switchScope(true); }}>
                <History size={15} aria-hidden/>历史 <span>{history.length}</span>
              </button>}
            </div>
            <div className="orders-tools">
              <div className="orders-search">
                <Search size={15} aria-hidden/>
                <input ref={search} type="search" placeholder="成员、编号、路径、验收" aria-label="搜索工单" value={query}
                  onChange={e => setQuery(e.target.value)}/>
                {query && <button type="button" className="orders-clear" aria-label="清空搜索" onClick={() => {
                  setQuery(""); search.current?.focus();
                }}><X size={15} aria-hidden/></button>}
              </div>
              <label className="orders-select" data-filtered={statusFilter !== "all"}>
                <SlidersHorizontal size={15} aria-hidden/>
                <span>{statusFilter === "all" ? "全部状态" : ticketLabel(statusFilter)}</span>
                <ChevronDown size={14} aria-hidden/>
                <select aria-label="按状态筛选" value={statusFilter} onChange={e => setStatusFilter(e.target.value)}>
                  <option value="all">全部状态（{results.length}）</option>
                  {options.map(({status, count}) => <option key={status} value={status}>
                    {ticketLabel(status)}（{count}）
                  </option>)}
                </select>
              </label>
            </div>
            <span className={query.trim() || statusFilter !== "all" ? "orders-match" : "visually-hidden"} role="status">
              {historical ? "历史" : "本轮"}匹配 {visible.length} / {scope.length} 张工单
            </span>
          </div>
          {visible.length > 0 && <div className="orders-rows" key={historical ? "history" : "current"}>{visible.map(({order, status, match}) => {
            const selected = order === active?.order;
            const label = memberLabel(order.role_id, order.instance_id);
            return <button type="button" key={order.order_id} className="order-ticket" title={order.order_id}
              aria-controls="order-detail" aria-pressed={selected} onClick={() => inspect(order.order_id)}>
              <span className="ticket-top">
                <BotAvatar roleId={order.role_id} instanceId={order.instance_id} size={34}/>
                <span className="ticket-name"><strong>{label}</strong><small>{shortHash(order.order_id)} · v{order.spec_version}</small></span>
                <OrderState status={status}/>
              </span>
              {match ? <SearchMatch match={match} query={query.trim()}/> :
                <span className="ticket-summary">{taskPreview(detail, order, historical) || order.title}</span>}
              <span className="ticket-meta">
                <span data-label="验收项"><ListChecks aria-hidden size={14}/>{order.criteria_ids.length} 项验收</span>
                <span data-label="写入范围">{order.write_scope.length ? <><Folder aria-hidden size={14}/>{order.write_scope.length} 个路径</>
                  : <><LockKeyhole aria-hidden size={13}/>只读</>}</span>
                {!!order.max_reworks && <span data-label="返工">返工 {order.rework_count}/{order.max_reworks}</span>}
              </span>
            </button>;
          })}</div>}
        </div>
        {!active ? <div className="orders-empty panel-card">
          {scope.length ? <Search size={23} aria-hidden/> : <ClipboardList size={23} aria-hidden/>}
          <h2>{scope.length ? "没有匹配的工单" : "本轮尚未派工"}</h2>
          <p>{scope.length ? "试试其他关键词，或清除筛选查看这个批次的全部工单。" : "上轮记录已保留，新工单会在派工后显示。"}</p>
          <button className="orders-link" type="button" onClick={() => {
            if (!scope.length) {
              switchScope(true);
              requestAnimationFrame(backToList);
            } else {
              resetFilters();
              search.current?.focus();
            }
          }}>{scope.length ? "清除筛选" : "查看历史工单"}</button>
        </div> : <section id="order-detail" ref={panel} className="orders-detail panel-card" tabIndex={-1} aria-label="工单详情">
          <WorkOrderDetail key={active.order.order_id} detail={detail} order={active.order} historical={historical}
            status={active.status} onInspectBot={onInspectBot} onBack={backToList}/>
        </section>}
      </div>}
    </div></div>
  </section>;
}
