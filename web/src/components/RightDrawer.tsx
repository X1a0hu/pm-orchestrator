import { criterionLabel, staleReview, verificationLabel } from "../utils/verification";
import { useLayoutEffect, useRef, useState } from "react";
import { Activity, ClipboardCheck, PanelRightClose, PanelsTopLeft, UsersRound } from "lucide-react";
import type { FeatureSettings, ProjectDetailResponse } from "../types/api";
import {
  activityLabel,
  eventStepNumber,
  formatTime,
  memberLabel,
  shortHash,
} from "../utils/format";
import { ticketContext, ticketLabel } from "../utils/workOrders";
import { deliveryInfo } from "../utils/delivery";
import { AgentMessage } from "./AgentMessage";
import { BotAvatar } from "./BotAvatar";
import { ProjectMemory } from "./ProjectMemory";
import { UsagePanel } from "./UsagePanel";
import { EarlierHistory } from "./EarlierHistory";
import { inspectionOptions, MemberThread } from "./MemberThread";
import { advisorId } from "../utils/consultation";

interface RightDrawerProps {
  workspace?: string;
  createdAt?: string;
  onMemoryChange: () => void;
  onEarlier: () => Promise<void>;
  open: boolean;
  detail: ProjectDetailResponse | null;
  features?: FeatureSettings;
  activeBotId: string;
  inspectedMember: string;
  onInspectMember: (id: string) => void;
  connected: boolean;
  onClose: () => void;
  onSelectBot: (instanceId: string) => void;
}

export function RightDrawer({
  workspace,
  createdAt,
  onMemoryChange,
  onEarlier,
  open,
  detail,
  features,
  activeBotId,
  inspectedMember,
  onInspectMember,
  connected,
  onClose,
  onSelectBot,
}: RightDrawerProps) {
  const [section, setSection] = useState<"overview" | "timeline">("overview");
  const scroll = useRef<HTMLDivElement>(null);
  useLayoutEffect(() => { if (scroll.current) scroll.current.scrollTop = 0; }, [inspectedMember]);
  const workOrdersEnabled = features?.work_orders_enabled ?? true;
  const devopsEnabled = features?.devops_enabled ?? true;

  if (!open) return null;
  const tickets = ticketContext(detail, features);
  const orders = tickets.current;
  const previous = !!detail && staleReview(detail);
  const delivery = detail && deliveryInfo(detail);
  const members = detail ? inspectionOptions(detail) : null;
  const selected = members?.get(inspectedMember);
  const preferred = detail?.workflow.mode === "execute" ? "member:" + activeBotId : advisorId(activeBotId);
  function show(next: typeof section) {
    onInspectMember("");
    setSection(next);
  }

  return (
    <aside className="right-drawer" aria-label="项目实时检查器抽屉">
      <div className="drawer-header">
        <span className="drawer-title"><PanelsTopLeft size={17} aria-hidden/>项目检查器</span>
        <button
          type="button"
          className="icon-btn"
          aria-label="关闭抽屉"
          onClick={onClose}
        >
          <PanelRightClose size={17} />
        </button>
      </div>

      <div className="drawer-scroll" ref={scroll}>
        {!detail ? (
          <div className="drawer-card">
            <span className="drawer-section-label">等待任务启动</span>
            <span className="stage-subtitle">
              {workOrdersEnabled
                ? "启动或选择项目后，将在此实时展示交付状态、活跃工单与持久化审计事件流。"
                : "启动或选择项目后，将在此实时展示执行状态与持久化审计事件流。"}
            </span>
          </div>
        ) : (
          <>
            <div className="segment-row" role="group" aria-label="检查器视图" data-members={!!members?.size}>
              <button
                type="button"
                className="segment-btn"
                aria-pressed={!selected && section === "overview"}
                onClick={() => show("overview")}
              >
                <ClipboardCheck size={15}/>{workOrdersEnabled ? "交付与工单" : "交付概览"}
              </button>
              {!!members?.size && <button type="button" className="segment-btn" aria-pressed={!!selected}
                onClick={() => { if (!selected) onInspectMember(members.has(preferred) ? preferred : members.keys().next().value!); }}>
                <UsersRound size={15}/>成员记录
              </button>}
              <button
                type="button"
                className="segment-btn"
                aria-pressed={!selected && section === "timeline"}
                onClick={() => show("timeline")}
              >
                <Activity size={15}/>事件流 ({detail.events.at(-1)?.seq ?? 0})
              </button>
            </div>

            {!selected && detail.mode === "live" && workspace && createdAt && <ProjectMemory
              workspace={workspace} createdAt={createdAt} detail={detail} onChange={onMemoryChange} />}

            {!selected && section === "overview" && detail.mode === "live" && workspace && createdAt && <UsagePanel
              workspace={workspace} createdAt={createdAt} projectId={detail.view.project_id} running={detail.running} />}

            {selected ? <div className="drawer-member">
              <select className="select" value={inspectedMember} aria-label="查看成员记录"
                onChange={event => onInspectMember(event.target.value)}>
                {Array.from(members!, ([id, m]) => <option key={id} value={id}>
                  {memberLabel(m.roleId, m.instanceId)} · {m.advisor ? "只读咨询" : "任务记录"}
                </option>)}
              </select>
              <MemberThread key={inspectedMember} detail={detail} activeBotId={selected.instanceId} activeMember={selected}
                inspecting connected={connected} features={features}/>
            </div> : section === "timeline" ? (
              <div className="drawer-card">
                <span className="drawer-section-label">审计记录</span>
                {!detail.events.length && <p className="field-helper">暂无事件</p>}
                <ol className="audit-trail">
                  {detail.events.filter(ev => ev.seq > (detail.history?.event_offset ?? 0)).reverse().map((ev) => (
                    <li key={ev.seq} className="audit-item">
                      <div className="audit-head">
                        <span className="mono-xs">#{ev.seq}</span>
                        <span className="chip chip--accent">
                          {ev.event_type === "harness.activity"
                            ? "引擎"
                            : detail.workflow.mode === "execute" ? eventStepNumber(ev.event_type) + "/5" : "会话"}
                        </span>
                        <span className="mono-xs">
                          {ev.event_type === "harness.activity"
                            ? activityLabel(ev)
                            : ev.event_type}
                        </span>
                      </div>
                      <div className="stage-subtitle">
                        {ev.actor} · {formatTime(ev.created_at)}
                      </div>
                      {["error", "reasons", "reason"].map(key => ev.payload[key] ?
                        <div className="activity-detail" key={key}>{String(ev.payload[key])}</div> : null)}
                    </li>
                  ))}
                </ol>
                <EarlierHistory label="加载更早的事件" remaining={detail.history?.event_offset ?? 0} onEarlier={onEarlier} />
              </div>
            ) : (
              <>
                <div className="drawer-card">
                  <span className="drawer-section-label">交付状态</span>
                  <div className="activity-order-row">
                    <span>{workOrdersEnabled ? "代码验收" : "执行结果"}</span>
                    <span
                      className={
                        detail.view.code_accepted ? "chip chip--ok" : "chip"
                      }
                    >
                      {tickets.label || verificationLabel(detail)}
                    </span>
                  </div>
                  {delivery && <div className="activity-detail" role="status">
                    <strong>{delivery.title}</strong>
                    {detail.delivery?.summary && <p>{detail.delivery.summary}</p>}
                    {detail.delivery?.commit && <code title={detail.delivery.commit}>提交 {detail.delivery.commit.slice(0, 8)}</code>}
                  </div>}
                  {(detail.auto_delivery_enabled || devopsEnabled || detail.view.deployed_to_production || detail.mode === "demo") && (
                    <div className="activity-order-row">
                      <span>生产部署</span>
                      <span
                        className={
                          detail.view.deployed_to_production
                            ? "chip chip--ok"
                            : "chip"
                        }
                      >
                        {detail.view.deployed_to_production
                          ? "已确认发布"
                          : "未部署"}
                      </span>
                    </div>
                  )}
                  <div className="activity-order-row">
                    <span>规格版本</span>
                    <span className="mono">
                      {detail.view.current_spec_version > 0
                        ? `v${detail.view.current_spec_version}`
                        : "未定稿"}
                    </span>
                  </div>
                  <div className="activity-order-row">
                    <span>候选快照</span>
                    <span className="mono" title={detail.view.current_snapshot}>
                      {shortHash(detail.view.current_snapshot)}
                    </span>
                  </div>
                </div>

                {workOrdersEnabled && (
                  <div className="drawer-card">
                    <span className="drawer-section-label">
                      本轮工单 ({orders.length})
                    </span>
                    {orders.length === 0 ? (
                      <span className="stage-subtitle">
                        方案锁定后将按交付物自动派单。
                      </span>
                    ) : (
                      orders.map((order) => {
                        const status = tickets.status(order);
                        return <div key={order.order_id} className="activity-order-row">
                          <button
                            type="button"
                            className="header-pill"
                            onClick={() => onSelectBot(order.instance_id)}
                          >
                            <BotAvatar
                              roleId={order.role_id}
                              instanceId={order.instance_id}
                              size={16}
                            />
                            <span>{memberLabel(order.role_id, order.instance_id)}</span>
                          </button>
                          <span
                            className={
                              status === "accepted"
                                ? "chip chip--ok"
                                : status === "blocked"
                                ? "chip chip--bad"
                                : "chip chip--accent"
                            }
                          >
                            {ticketLabel(status)}
                          </span>
                        </div>;
                      })
                    )}
                  </div>
                )}

                {detail.view.latest_review ? (
                  <div className="drawer-card">
                    <span className="drawer-section-label">{tickets.label ? "上次终审记录" : previous ? "历史结论 · 需重新验证" : "最新终审结论"}</span>
                    <div className="ask-card-subtitle">
                      <AgentMessage text={detail.view.latest_review.summary}/>
                    </div>
                    {detail.view.latest_review.criteria_statuses.map((c) => (
                      <div key={c.criterion_id} className="activity-order-row">
                        <span className="mono-xs">{c.criterion_id}</span>
                        <span
                          className={
                            !previous && c.status === "verified"
                              ? "chip chip--ok"
                              : c.status === "failed"
                              ? "chip chip--bad"
                              : "chip"
                          }
                        >
                          {previous ? "已失效" : criterionLabel(c)}
                        </span>
                      </div>
                    ))}
                  </div>
                ) : null}
              </>
            )}
          </>
        )}
      </div>
    </aside>
  );
}
