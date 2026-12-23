import { useEffect, useMemo, useRef, useState } from "react";
import {
  ArrowLeft, ArrowRight, ArrowRightLeft, ChevronDown, ChevronRight, CircleAlert,
  GitPullRequestArrow, ListChecks, MessagesSquare, Network, Radio, Search, UsersRound,
} from "lucide-react";
import type { FeatureSettings, ProjectDetailResponse, ProjectSummary } from "../types/api";
import { collaboration, groups, type BoardData, type Exchange } from "../utils/collaboration";
import { activityAction, formatTime, shortHash, statusLabel } from "../utils/format";
import { deliveryInfo } from "../utils/delivery";
import { ticketContext } from "../utils/workOrders";
import { BotAvatar } from "./BotAvatar";
import { MenuIcon } from "./Icons";
import { ReworkCard, type GrantRework } from "./ReworkCard";

interface BoardProps {
  onGrant: GrantRework;
  features?: FeatureSettings;
  detail: ProjectDetailResponse | null;
  projects: ProjectSummary[];
  connected: boolean;
  onSelect: (id: string) => void;
  onMenu: () => void;
  onNew: () => void;
  onChat: () => void;
  onOrders: () => void;
  onApproval: () => void;
}

const helpStatus = {routed: "已转交", received: "已收到", replied: "已回复", resolved: "已解决", blocked: "未解决"};

function HelpInbox({data, member}: {data: BoardData; member: string}) {
  const items = data.help.filter(x => !member || member === x.request.from_instance_id || member === x.target_instance_id);
  if (!items.length) return null;
  return <section aria-label="本轮求助" className="board-inbox">
    <div className="board-heading"><h2>本轮求助 <small>{items.length} 条</small></h2></div>
    {items.map(x => {
      const {request: req} = x;
      return <details className="exchange" key={JSON.stringify([req.work_order_id, req.request_id])}>
        <summary>
          <div className="exchange-route">
            <span className={x.status === "blocked" ? "chip chip--warn" : x.status === "resolved" ? "chip chip--ok" : "chip"}>
              {helpStatus[x.status]}
            </span>
            <strong>{data.name(req.from_instance_id)}</strong><ArrowRight size={14} aria-label="求助于" />
            <strong>{x.target_instance_id ? data.name(x.target_instance_id) : "未分配"}</strong>
            <ChevronDown className="exchange-toggle" size={15} />
          </div>
          <p>{req.discovered_dependency}</p>
          <small>{req.blocks_current_order ? "阻塞项" : "非阻塞项"} · {req.request_id}</small>
        </summary>
        {x.answer && <p><strong>答复</strong> {x.answer}</p>}
        {x.verification && x.status === "replied" && <p>仍缺少覆盖对应验收项的通过证据。</p>}
        {x.reason && <p><strong>未决事项</strong> {x.reason}</p>}
        {x.evidence_ids.length > 0 && <p>证据 · {x.evidence_ids.join("、")}</p>}
        <div className="exchange-meta">
          {req.work_order_id}{x.target_order_id && " → " + x.target_order_id}
          {x.answer_order_id && " · 只读答疑单 " + x.answer_order_id}
          {x.snapshot_hash && " · 快照 " + shortHash(x.snapshot_hash)}
          {x.snapshot_hash && data.currentSnapshot && x.snapshot_hash !== data.currentSnapshot && "（答复后候选已变更）"}
        </div>
      </details>;
    })}
  </section>;
}

function FlowMap({data, member, workOrdersEnabled, onFocus}: {
  data: BoardData;
  member: string;
  workOrdersEnabled: boolean;
  onFocus: (id: string, target?: string) => void;
}) {
  const {interactions, name, roles, state} = data;
  const center = member || "pm";
  const peers = new Map<string, {sent: number; received: number}>();
  const relays = new Map<string, {from: string; to: string; count: number}>();
  for (const {from, to, group, action} of interactions) {
    if (!to) continue;
    if (!member && group === "求助" && action.startsWith("转交") && from !== "pm" && to !== "pm") {
      const key = JSON.stringify([from, to]);
      relays.set(key, {from, to, count: (relays.get(key)?.count ?? 0) + 1});
    }
    if (from !== center && to !== center) continue;
    const id = from === center ? to : from;
    const counts = peers.get(id) ?? {sent: 0, received: 0};
    if (from === center) counts.sent++;
    else counts.received++;
    peers.set(id, counts);
  }
  const ids = [...roles.keys()].filter(id => peers.has(id));
  return (
    <section className="board-panel">
      <div className="board-heading">
        <h2><Network size={17} />协作关系</h2>
        <select className="select" aria-label="筛选成员" value={member} onChange={e => onFocus(e.target.value)}>
          <option value="">全部成员</option>
          {[...roles.keys()].map(id => <option key={id} value={id}>{name(id)}</option>)}
        </select>
      </div>
      {ids.length > 0 ? <>
        <div className="flow-canvas" key={center}>
          <div className="flow-tree">
            <button className="flow-center" title={center} aria-pressed={!!member}
              onClick={() => onFocus(member ? "" : center)}>
              <BotAvatar roleId={roles.get(center) ?? center} instanceId={center} size={40} />
              <strong>{name(center)}</strong>
              <small>{member ? "查看全部" : "项目经理"}</small>
            </button>
            <svg className="flow-links" style={{height: `calc(${ids.length} * var(--flow-row-size))`}}
              viewBox={`0 0 100 ${ids.length * 64}`} preserveAspectRatio="none" aria-hidden="true">
              {ids.map((id, i) => {
                const y = 32 + 64 * i;
                const mid = ids.length * 32;
                return <path key={id} vectorEffect="non-scaling-stroke"
                  d={`M0 ${mid} C48 ${mid} 44 ${y} 100 ${y}`} />;
              })}
            </svg>
            <div>
              {ids.map(id => {
                const {sent, received} = peers.get(id)!;
                return <div className="flow-row" key={id}>
                  <button className="flow-peer" onClick={() => onFocus(id)} title={id}
                    aria-label={`查看${name(id)}，${name(center)}发出 ${sent} 次，收到 ${received} 次`}>
                    <BotAvatar roleId={roles.get(id) ?? id} instanceId={id} size={26} />
                    <span className="flow-name"><strong>{name(id)}</strong><small>{state.get(id) ?? "参与协作"}</small></span>
                    <span className="flow-counts"><span><ArrowRight size={14} />{sent}</span>
                      <span><ArrowLeft size={14} />{received}</span></span>
                  </button>
                </div>;
              })}
            </div>
          </div>
        </div>
        <div className="flow-key">
          <span><ArrowRight size={14} />{name(center)} 发出</span>
          <span><ArrowLeft size={14} />{name(center)} 收到</span>
        </div>
      </> : <p className="board-empty">{member ? "该成员暂无交互记录。" : "PM 发起咨询或派工后，这里会显示协作关系。"}</p>}
      {relays.size > 0 && <div className="board-relays">
        <strong>经 PM 转交的支援</strong>
        {[...relays].map(([key, {from, to, count}]) => <button key={key} onClick={() => onFocus(from, to)}>
          {name(from)} <ArrowRight size={14} /> {name(to)} <small>{count} 次</small>
        </button>)}
      </div>}
      {workOrdersEnabled && data.dependencies.length > 0 && <details className="board-dependencies">
        <summary>本轮工单依赖</summary>
        {data.dependencies.map(({order, upstream}) => <p key={order.order_id}>
          <strong>{name(order.instance_id)}</strong> 依赖 {upstream.map(u =>
            name(u.id) + (u.awaitingReply ? "（等待答复）" : u.submitted ? "（已提交）" : "（未提交）")).join("、")}
        </p>)}
      </details>}
      {workOrdersEnabled && <HelpInbox data={data} member={member} />}
    </section>
  );
}

function ExchangeRow({item, name}: {item: Exchange; name: BoardData["name"]}) {
  return (
    <details className="exchange">
      <summary>
        <div className="exchange-route">
          <span className={item.issue ? "chip chip--warn" : "chip"}>{item.action}</span>
          <strong title={item.from}>{name(item.from)}</strong>
          {item.to && <><ArrowRight size={14} aria-label="发给" /><strong title={item.to}>{name(item.to)}</strong></>}
          <ChevronDown className="exchange-toggle" size={15} />
        </div>
        <p>{item.body || "未记录更多内容。"}</p>
        <small>{item.time ? <time dateTime={item.time}>{formatTime(item.time)}</time> : "存档 · 未记录时间"}</small>
      </summary>
      <div className="exchange-meta">
        {item.from}{item.to ? " → " + item.to : ""}{item.reference && " · " + item.reference}
        {item.time && " · #" + item.key}
      </div>
    </details>
  );
}

function ActivityFeed({data, member, target, workOrdersEnabled, onReset}: {
  data: BoardData; member: string; target?: string; workOrdersEnabled: boolean; onReset: () => void;
}) {
  const [group, setGroup] = useState("");
  const [query, setQuery] = useState("");
  const [limit, setLimit] = useState(30);
  const feed = useRef<HTMLElement>(null);
  useEffect(() => {
    const top = feed.current?.getBoundingClientRect().top;
    if (member && top !== undefined && (top < 0 || top > window.innerHeight - 240)) {
      feed.current?.scrollIntoView({block: "start"});
    }
  }, [member, target]);
  const needle = query.trim().toLowerCase();
  const filtered = data.records.filter(r => {
    if (member && r.from !== member && r.to !== member) return false;
    if (target && !((r.from === member && r.to === target) || (r.from === target && r.to === member))) return false;
    if (group === "issues" ? !r.issue : group && r.group !== group) return false;
    return !needle || [r.body, r.action, r.reference, r.from, data.name(r.from), r.to, r.to && data.name(r.to)]
      .join(" ").toLowerCase().includes(needle);
  });
  return <section ref={feed} className="board-panel board-feed">
    <div className="board-heading">
      <h2><MessagesSquare size={17} />交互记录 <small aria-live="polite">{filtered.length} 条</small></h2>
      {(member || group || query) && <button className="board-link" onClick={() => {
        setGroup(""); setQuery(""); setLimit(30); onReset();
      }}>清除筛选</button>}
    </div>
    <div className="feed-filters">
      <label><Search size={15} /><input type="search" className="input"
        placeholder={workOrdersEnabled ? "搜索成员、内容、工单" : "搜索成员、内容"}
        aria-label="搜索交互记录" value={query} onChange={e => {setQuery(e.target.value); setLimit(30);}} /></label>
      <select className="select" aria-label="筛选交互类型" value={group}
        onChange={e => {setGroup(e.target.value); setLimit(30);}}>
        <option value="">全部类型</option>
        <option value="issues">仅看异常</option>
        {groups.map(g => <option key={g}>{g}</option>)}
      </select>
    </div>
    {member && <div className="feed-member">正在查看 {data.name(member)}
      {target ? " 与 " + data.name(target) + " 的往来" : " 的往来"}</div>}
    {!filtered.length && <p className="board-empty">{data.records.length ? "没有符合筛选条件的记录。" : "当前会话还没有协作记录。"}</p>}
    {filtered.slice(0, limit).map(item => <ExchangeRow key={item.key} item={item} name={data.name} />)}
    {filtered.length > limit && <button className="board-link feed-more" onClick={() => setLimit(limit + 30)}>
      加载更多 · 剩余 {filtered.length - limit} 条
    </button>}
  </section>;
}

function BoardContent({detail, tickets, workOrdersEnabled, onOrders, onApproval}: {
  detail: ProjectDetailResponse;
  tickets: ReturnType<typeof ticketContext>;
  workOrdersEnabled: boolean;
  onOrders: () => void;
  onApproval: () => void;
}) {
  const data = useMemo(() => collaboration(detail, tickets), [detail, tickets]);
  const [{member, target}, setFocus] = useState<{member: string; target?: string}>({member: ""});
  const {active, blocked, waiting, done, name} = data;
  const pending = detail.view.pending_approvals;
  const paused = workOrdersEnabled ? active.filter(o => detail.extra_rework_order_ids?.includes(o.order_id)) : [];
  const needsAttention = new Set([...paused, ...blocked].map(o => o.order_id)).size;
  const working = active.filter(o => o.status === "in_progress");
  const latest = detail.events.at(-1);
  const delivery = deliveryInfo(detail);
  const showChat = !!delivery || !workOrdersEnabled || pending.length || detail.awaiting_input || !active.length ||
    tickets.ready || tickets.retry || (detail.view.status === "blocked" && !needsAttention);
  const insight = pending.length ? `有 ${pending.length} 项操作等待你审批` :
    paused.length ? `${paused.map(o => name(o.instance_id)).join("、")} 已暂停返工，可在上方追加次数并复验` :
    blocked.length ? `${blocked.map(o => name(o.instance_id)).join("、")} ${workOrdersEnabled ? "的工单受阻" : "执行受阻"}` :
    tickets.comparing ? "正在隔离副本中复测改动前的基线，完成后将继续独立验收" :
    tickets.ready ? "开发改动已保留，回到对话即可继续独立验收" :
    tickets.retry ? "PM 已准备好新的派工方案，请回到对话确认" :
    tickets.label ? tickets.label :
    detail.view.status === "blocked" ? "当前流程受阻，请在对话中查看原因" :
    detail.awaiting_input ? "PM 正在等待你确认需求" :
    delivery ? delivery.title :
    detail.view.status === "completed" ? "本轮交付已完成" :
    detail.executing && working.length ? `${working.map(o => name(o.instance_id)).join("、")} 正在执行` :
    detail.discussing ? "PM 正在处理讨论" : statusLabel(detail.view.status);
  return <>
    <div className="board-metrics">
      <div><UsersRound size={16} />参与成员<strong>{data.roles.size}</strong></div>
      <div><ArrowRightLeft size={16} />智能体交互<strong>{data.interactions.length}</strong></div>
      <div><ListChecks size={16} />{workOrdersEnabled ? "本轮已提交" : "本轮已完成"}<strong>{done.size}<small> / {active.length}</small></strong></div>
      <div data-alert={!!needsAttention}><CircleAlert size={16} />{workOrdersEnabled ? (paused.length ? "待处理工单" : "受阻工单") : "异常任务"}<strong>{needsAttention}</strong></div>
    </div>
    <section className="board-insight" aria-label="当前协作状态">
      <div className="board-insight-title">
        <GitPullRequestArrow size={16} /><strong>{insight}</strong>
        <button className="board-link" onClick={showChat ? onApproval : onOrders}>
          {pending.length ? "处理审批" : tickets.ready ? "去对话继续验收" : tickets.retry ? "去对话确认派工" :
            showChat ? "查看对话" : "查看工单"}<ChevronRight size={15} />
        </button>
      </div>
      {delivery && detail.delivery?.summary && <p>{detail.delivery.summary}</p>}
      {detail.running && latest?.event_type === "harness.activity" && <p>
        最近活动 · {name(latest.actor)} · {activityAction(latest)} · {formatTime(latest.created_at)}
      </p>}
      {blocked.map(o => <details key={o.order_id}><summary>{name(o.instance_id)} · 阻塞原因</summary>
        <p>{o.blocked_reason || "未记录具体原因。"}</p></details>)}
      {workOrdersEnabled && waiting.map(({order, upstream}) => <p key={order.order_id}>{name(order.instance_id)} 等待 {
        upstream.filter(u => !u.submitted || u.awaitingReply).map(u => name(u.id) +
          (u.awaitingReply ? "答复求助" : "提交工单")).join("、")}</p>)}
    </section>
    <div className="board-grid">
      <FlowMap data={data} member={member} workOrdersEnabled={workOrdersEnabled} onFocus={(member, target) => setFocus({member, target})} />
      <ActivityFeed key={JSON.stringify([member, target])} data={data} member={member} target={target}
        workOrdersEnabled={workOrdersEnabled} onReset={() => setFocus({member: ""})} />
    </div>
  </>;
}

export function CollaborationBoard({detail, features, projects, connected, onMenu, onNew, onChat, onOrders, onApproval, onSelect, onGrant}: BoardProps) {
  const workOrdersEnabled = features?.work_orders_enabled ?? true;
  const tickets = useMemo(() => ticketContext(detail, features), [detail, features]);
  const active = projects.filter(p => p.session_state === "active");
  return <section className="main-stage collaboration-board" aria-label="智能看板">
    <header className="stage-header">
      <div className="stage-header-left">
        <button className="icon-btn mobile-menu-btn" onClick={onMenu} aria-label="打开侧栏"><MenuIcon size={16} /></button>
        <h1 className="stage-title">智能看板</h1>
        {detail && <span role="status" className={connected ? "board-online" : "board-offline"}>
          <Radio size={14} />{connected ? "实时同步" : "实时连接中…"}</span>}
      </div>
      <button type="button" className="btn" onClick={onChat}><ArrowLeft size={14} />返回对话</button>
    </header>
    <div className="page-scroll">
      <div className="page-inner">
        {(detail || active.length > 0) && <div className="board-session">
          <select className="select" aria-label="切换看板会话" value={detail?.view.project_id ?? ""} onChange={e => onSelect(e.target.value)}>
            {!detail && <option value="" disabled>选择会话</option>}
            {active.map(p =>
              <option key={p.project_id} value={p.project_id}>{p.title || p.user_request.slice(0, 72) || p.project_id} · {p.mode === "demo" ? "离线演示" : p.workspace_path.split("/").pop()}</option>)}
          </select>
          {detail && <span className="chip">{tickets.label || statusLabel(detail.view.status)}</span>}
        </div>}
        {detail ? <>
          {workOrdersEnabled && <ReworkCard detail={detail} onGrant={onGrant} />}
          <BoardContent detail={detail} tickets={tickets} workOrdersEnabled={workOrdersEnabled} onOrders={onOrders} onApproval={onApproval} />
        </> : <div className="board-empty">
          <Network size={32} /><h2>{active.length ? "选择要查看的会话" : "还没有可查看的会话"}</h2>
          <p>{active.length ? "从上方选择会话，查看成员分工和交接记录。" : "新建会话后，即可在这里追踪 PM 和各成员的协作。"}</p>
          <button className="btn btn--primary" onClick={onNew}>新建会话</button>
        </div>}
      </div>
    </div>
  </section>;
}
