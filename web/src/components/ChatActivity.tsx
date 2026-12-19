import { useEffect, useMemo, useState } from "react";
import { Activity } from "lucide-react";
import type { ProjectDetailResponse } from "../types/api";
import { currentOrders, duration, executionProgress, isDiscussion } from "../utils/progress";
import { deliveryStage } from "../utils/delivery";
import { activityLabel, memberLabel, roleLabel, statusLabel } from "../utils/format";
import { BotAvatar } from "./BotAvatar";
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

export function TurnActivity({ detail }: { detail: ProjectDetailResponse }) {
  const [open, setOpen] = useState(false);
  const now = useClock(detail.running && (!detail.executing || detail.discussing));
  let start = detail.events.length - 1;
  const starts = detail.executing && detail.mode === "live"
    ? ["plan.confirmed", "project.resumed", "project.started"] : ["conversation.started", "plan.confirmed", "project.resumed", "project.started"];
  while (start >= 0 && !starts.includes(detail.events[start].event_type)) start--;
  if (start < 0) return detail.running ? <div className="turn-progress">正在连接…</div> : null;
  const events = detail.events.slice(start);
  const end = detail.running ? now : Date.parse(events[events.length - 1].created_at);
  const discussionStart = detail.discussing && detail.executing
    ? [...events].reverse().find(e => e.event_type === "conversation.started") : undefined;
  const elapsed = duration(end - Date.parse((discussionStart ?? events[0]).created_at));
  const lines = events.map(e => {
    switch (e.event_type) {
      case "conversation.started": return e.payload.follow_up ? "PM 收到下一版想法" : "PM 收到消息";
      case "conversation.stopped": return "已停止回复";
      case "conversation.error": return "本轮讨论未完成";
      case "conversation.completed": return "PM 已回复";
      case "plan.confirmed": return "已确认计划";
      case "plan.dispatching": return "PM 正在拆分任务";
      case "project.resumed": return e.payload.phase === "review" ? "已继续评审" : "已从断点恢复";
      case "spec.resolving": return "PM 正在处理评审异议";
      case "spec.resolved": return "PM 已修订争议条款";
      case "spec.locked": return e.payload.direct ? "按已确认计划直接派工" : "规格已锁定";
      case "spec.blocked": return "方案评审已暂停";
      case "spec.feedback": return e.actor + " 已提交评审意见";
      case "spec.review_started": return e.actor + " 开始评审";
      case "conversation.indexed": return "已查看项目目录 · " + e.payload.count + " 个文件";
      case "conversation.read": return "已读取 " + e.payload.path;
      case "consult.started": return "正在咨询" + roleLabel(e.actor);
      case "consult.completed": return roleLabel(e.actor) + "已回复";
      case "consult.failed": return roleLabel(e.actor) + "暂时不可用";
      case "conversation.synthesizing": return "正在汇总建议";
      case "harness.activity": return (isDiscussion(e) ? "讨论 · " : "") + e.actor + " · " + activityLabel(e);
      case "team.selected": return "已组建团队";
      case "project.stopped": return "已停止";
      case "project.error": return "本轮未完成";
      case "delivery.progress": return "自动交付 · " + deliveryStage(String(e.payload.stage ?? ""));
      case "delivery.failed": return "交付失败 · " + String(e.payload.summary ?? "");
      case "delivery.completed": return "交付完成 · " + String(e.payload.summary ?? "");
      case "work.created": return "已分派工单 · " + e.actor;
      case "work.started": return "工单开始 · " + e.actor;
      case "work.finished": return e.actor + " · " + statusLabel(String(e.payload.status ?? "awaiting_review"));
      case "work.blocked": return "工单阻塞 · " + e.actor;
      default: return "";
    }
  }).filter(Boolean);
  if (!lines.length) return null;
  return <details className="turn-progress" onToggle={e => setOpen(e.currentTarget.open)}>
    <summary>{detail.executing
      ? <>本轮执行记录{discussionStart && ` · PM 正在回复 · ${elapsed}`}</>
      : <>{detail.discussing ? lines[lines.length - 1] : "本轮活动"} · {elapsed}</>}</summary>
    {open && lines.map((line, i) => <div key={i}>{line}</div>)}
  </details>;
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
    (e) => !e.stale && e.snapshot_hash === detail.view.current_snapshot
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
                <span className="roster-preview">{order.goal}</span>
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
