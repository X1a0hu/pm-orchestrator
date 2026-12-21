import { useEffect, useMemo, useState } from "react";
import { Activity, ChevronDown } from "lucide-react";
import type { ProjectDetailResponse } from "../types/api";
import { currentOrders, duration, executionProgress } from "../utils/progress";
import { activityLog } from "../utils/activity";
import { memberLabel, statusLabel } from "../utils/format";
import { BotAvatar } from "./BotAvatar";
import { taskPreview } from "./TaskContent";
import { ChevronDownIcon, SparkIcon } from "./Icons";

function useClock(running: boolean) {
  const [now, setNow] = useState(Date.now);
  useEffect(() => {
    if (!running) return;
    setNow(Date.now());
    const timer = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, [running]);
  return now;
}

export function ExecutionProgress({ detail, lightweight = false }: {
  detail: ProjectDetailResponse;
  lightweight?: boolean;
}) {
  const now = useClock(true);
  const run = useMemo(() => executionProgress(detail), [detail]);
  const elapsed = run.start && duration(now - Date.parse(run.start.created_at));
  const idle = run.last && now - Date.parse(run.last.created_at);
  return <div className="execution-progress" aria-label="实时施工进度">
    <div className="execution-progress-head">
      <Activity size={14} aria-hidden />
      <strong>{run.stage}</strong>
      {elapsed && <span>已用 {elapsed}</span>}
      {run.total > 0 && <span>{lightweight ? `已完成 ${run.submitted}/${run.total}` : `已提交 ${run.submitted}/${run.total} 单`}</span>}
      {run.blocked > 0 && <span className="execution-blocked">{lightweight ? `${run.blocked} 项异常` : `${run.blocked} 单阻塞`}</span>}
    </div>
    {run.active.length > 0 && <div>
      {run.active.length > 1 ? `${run.active.length} 人并行` : "执行中"} · {run.active.join("、")}
    </div>}
    {idle !== undefined && <div>
      最近活动 {idle < 1000 ? "刚刚" : duration(idle) + " 前"}{run.latest && " · " + run.latest}
    </div>}
  </div>;
}

export function TurnActivity({ detail, member, connected, onExpand }: {
  detail: ProjectDetailResponse; member?: string; connected: boolean; onExpand?: () => void;
}) {
  const [expanded, setExpanded] = useState(false);
  const running = detail.running && (!member || currentOrders(detail).some(
    o => o.instance_id === member && o.status === "in_progress"));
  const now = useClock(running);
  const {records, start, last, toolCalls, edits, reads} = useMemo(() => activityLog(detail, member), [detail, member]);
  if (!running && !records.length) return null;
  const end = running ? now : Date.parse(last?.created_at ?? "");
  const elapsed = start && duration(end - Date.parse(start.created_at));
  const quiet = running && last && now - Date.parse(last.created_at) >= 30_000;
  const latest = records.at(-1);
  const processing = last?.event_type === "harness.activity" && last.payload.summary === "turn.progress";
  const visible = expanded ? records : running ? records.slice(-3) : [];
  const stats = [
    reads ? `读取 ${reads} 次` : "",
    toolCalls ? `工具调用 ${toolCalls} 次` : "",
    edits ? `编辑 ${edits} 次` : "",
  ].filter(Boolean);
  return <section className={`progress-feed${running ? " is-running" : ""}`} aria-label={member ? "成员进度" : "PM 进度"}>
    <button type="button" className="progress-feed-toggle" aria-expanded={expanded}
      onClick={() => { if (!expanded) onExpand?.(); setExpanded(!expanded); }} disabled={running && records.length <= 3}>
      <Activity size={15} aria-hidden/>
      <strong>{running ? (member ? "工作进度" : "PM 实时进度") : "本轮进度"}</strong>
      {elapsed && <span>{elapsed}</span>}
      <span className="progress-feed-more">{running && records.length <= 3 ? null :
        <>{expanded ? "收起" : `查看全部 ${records.length} 条`}<ChevronDown size={14}/></>}</span>
    </button>
    {visible.length > 0 && <ol>
      {visible.map((entry, i) => <li key={i} className={running && entry === latest ? "is-latest" : ""}>
        <time dateTime={entry.at}>{entry.at && new Date(entry.at).toLocaleTimeString("zh-CN", {hour12: false})}</time>
        <span>{entry.text}{entry.count > 1 && ` · ${entry.count} 次`}</span>
      </li>)}
    </ol>}
    {running && <div className="progress-feed-foot">
      <span className="visually-hidden" role="status" aria-atomic="true">{latest?.text || "PM 正在准备"}</span>
      <span>{!connected ? "正在恢复实时连接" : quiet ? "等待新的工作记录" : processing ? "正在处理" : last ?
        `最近活动 ${duration(now - Date.parse(last.created_at))} 前` : "等待首次更新"}</span>
      {stats.length > 0 && <span>{stats.join(" · ")}</span>}
    </div>}
  </section>;
}

export function ActivitySummaryCard({
  detail,
  lightweight = false,
  onSelectBot,
}: {
  detail: ProjectDetailResponse;
  lightweight?: boolean;
  onSelectBot: (instanceId: string) => void;
}) {
  const [expanded, setExpanded] = useState(false);
  const orders = currentOrders(detail);
  if (orders.length === 0) return null;

  const acceptedCount = orders.filter((o) => o.status === "accepted").length;
  const freshEvidence = detail.evidence.filter(
    (e) => !detail.candidate_changed && !e.stale && e.snapshot_hash === detail.view.current_snapshot
  );

  return (
    <div className="activity-run">
      <button
        type="button"
        className="activity-run-toggle"
        aria-expanded={expanded}
        onClick={() => setExpanded((prev) => !prev)}
      >
        <span className="activity-run-left">
          <SparkIcon size={14} />
          <span>
            {lightweight
              ? `本轮直接执行已完成 ${acceptedCount}/${orders.length}`
              : `本轮已验收 ${acceptedCount}/${orders.length} · ${freshEvidence.length} 条验证记录`}
          </span>
        </span>
        <ChevronDownIcon size={14} />
      </button>

      {expanded ? (
        <div className="activity-run-body">
          {orders.map((order) => (
            <div key={order.order_id} className="activity-order-row">
              <div className="activity-order-main">
                <BotAvatar
                  roleId={order.role_id}
                  instanceId={order.instance_id}
                  size={20}
                />
                <button
                  type="button"
                  className="header-pill"
                  onClick={() => onSelectBot(order.instance_id)}
                >
                  {memberLabel(order.role_id, order.instance_id)}
                </button>
                <span className="roster-preview">{taskPreview(detail, order)}</span>
              </div>
              <span
                className={
                  order.status === "accepted"
                    ? "chip chip--ok"
                    : order.status === "blocked"
                    ? "chip chip--bad"
                    : "chip chip--accent"
                }
              >
                {statusLabel(order.status)}
              </span>
            </div>
          ))}
        </div>
      ) : null}
    </div>
  );
}
