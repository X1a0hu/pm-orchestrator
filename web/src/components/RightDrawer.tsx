import { useState } from "react";
import type { ProjectDetailResponse, RoleManifest } from "../types/api";
import {
  eventStepNumber,
  formatTime,
  phaseLabel,
  shortHash,
  statusLabel,
} from "../utils/format";
import { BotAvatar } from "./BotAvatar";
import { CloseIcon } from "./Icons";

interface RightDrawerProps {
  open: boolean;
  detail: ProjectDetailResponse | null;
  roles: RoleManifest[];
  activeBotId: string;
  onClose: () => void;
  onSelectBot: (instanceId: string) => void;
}

export function RightDrawer({
  open,
  detail,
  roles,
  activeBotId,
  onClose,
  onSelectBot,
}: RightDrawerProps) {
  const [section, setSection] = useState<"overview" | "timeline" | "profile">(
    "overview"
  );

  if (!open) return null;

  const isMemberProfile = activeBotId !== "pm";
  const matchedOrder = detail?.view.work_orders.find(
    (o) => o.instance_id === activeBotId
  );
  const matchedMember = detail?.brief?.selected_members.find(
    (m) => m.instance_id === activeBotId
  );
  const roleId = isMemberProfile
    ? matchedMember?.role_id ?? matchedOrder?.role_id ?? activeBotId
    : "pm";
  const manifest = roles.find((r) => r.id === roleId) ?? null;

  const showProfile = isMemberProfile || section === "profile" || !detail;

  return (
    <aside className="right-drawer" aria-label="右侧详情与角色档案抽屉">
      <div className="drawer-header">
        <span className="drawer-title">
          {showProfile ? "Agent 角色档案" : "项目实时检查器"}
        </span>
        <button
          type="button"
          className="icon-btn"
          aria-label="关闭抽屉"
          onClick={onClose}
        >
          <CloseIcon size={15} />
        </button>
      </div>

      <div className="drawer-scroll">
        {detail && !isMemberProfile ? (
          <div className="segment-row" role="group" aria-label="检查器视图">
            <button
              type="button"
              className="segment-btn"
              aria-pressed={section === "overview"}
              onClick={() => setSection("overview")}
            >
              总账与工单
            </button>
            <button
              type="button"
              className="segment-btn"
              aria-pressed={section === "timeline"}
              onClick={() => setSection("timeline")}
            >
              事件流 ({detail.events.length})
            </button>
            <button
              type="button"
              className="segment-btn"
              aria-pressed={section === "profile"}
              onClick={() => setSection("profile")}
            >
              PM 档案
            </button>
          </div>
        ) : null}

        {showProfile && manifest ? (
          <>
            <div className="profile-hero">
              <BotAvatar
                roleId={manifest.id}
                instanceId={activeBotId}
                size={68}
              />
              <h3 className="stage-title">
                {isMemberProfile ? activeBotId : manifest.name}
              </h3>
              <span className="stage-subtitle">{manifest.name}</span>
              <ul className="inline-tags">
                {manifest.phases.map((p) => (
                  <li key={p} className="chip chip--accent">
                    {phaseLabel(p)}
                  </li>
                ))}
                <li className="chip">{manifest.cost_preference ?? "default"}</li>
              </ul>
            </div>

            <div className="drawer-card">
              <span className="drawer-section-label">写入权限范围</span>
              <div className="mono-xs">
                {manifest.default_write_scope.length > 0
                  ? manifest.default_write_scope.join(", ")
                  : "严格只读（default_write_scope: []）"}
              </div>
            </div>

            <div className="drawer-card">
              <span className="drawer-section-label">核心职责</span>
              <ul className="ask-question-items">
                {manifest.responsibilities.map((item, idx) => (
                  <li key={idx}>{item}</li>
                ))}
              </ul>
            </div>

            <div className="drawer-card">
              <span className="drawer-section-label">触发信号 (activate_when)</span>
              <ul className="inline-tags">
                {manifest.activate_when.map((sig) => (
                  <li key={sig} className="chip mono-xs">
                    {sig}
                  </li>
                ))}
              </ul>
            </div>

            <div className="drawer-card">
              <span className="drawer-section-label">各阶段申请工具</span>
              <pre className="code-block">
                {JSON.stringify(manifest.requested_tools_by_phase, null, 2)}
              </pre>
            </div>

            <div className="drawer-card">
              <span className="drawer-section-label">角色指令 (entrypoint)</span>
              <pre className="code-block">{manifest.entrypoint.trim()}</pre>
            </div>
          </>
        ) : detail && section === "timeline" ? (
          <div className="drawer-card">
            <span className="drawer-section-label">持久化审计事件流</span>
            <ol className="audit-trail">
              {[...detail.events].reverse().map((ev) => (
                <li key={ev.seq} className="audit-item">
                  <div className="audit-head">
                    <span className="mono-xs">#{ev.seq}</span>
                    <span className="chip chip--accent">
                      {eventStepNumber(ev.event_type)}/5
                    </span>
                    <span className="mono-xs">{ev.event_type}</span>
                  </div>
                  <div className="stage-subtitle">
                    {ev.actor} · {formatTime(ev.created_at)}
                  </div>
                </li>
              ))}
            </ol>
          </div>
        ) : detail ? (
          <>
            <div className="drawer-card">
              <span className="drawer-section-label">交付双账本</span>
              <div className="activity-order-row">
                <span>代码验收</span>
                <span
                  className={
                    detail.view.code_accepted ? "chip chip--ok" : "chip"
                  }
                >
                  {detail.view.code_accepted ? "已通过证据核验" : "未验收"}
                </span>
              </div>
              <div className="activity-order-row">
                <span>生产部署</span>
                <span
                  className={
                    detail.view.deployed_to_production
                      ? "chip chip--ok"
                      : "chip"
                  }
                >
                  {detail.view.deployed_to_production ? "已确认发布" : "未部署"}
                </span>
              </div>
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

            <div className="drawer-card">
              <span className="drawer-section-label">
                活跃工单 ({detail.view.work_orders.length})
              </span>
              {detail.view.work_orders.length === 0 ? (
                <span className="stage-subtitle">方案锁定后将按交付物自动派单。</span>
              ) : (
                detail.view.work_orders.map((order) => (
                  <div key={order.order_id} className="activity-order-row">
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
                      <span>{order.instance_id}</span>
                    </button>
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
                ))
              )}
            </div>

            {detail.view.latest_review ? (
              <div className="drawer-card">
                <span className="drawer-section-label">最新终审结论</span>
                <p className="ask-card-subtitle">
                  {detail.view.latest_review.summary}
                </p>
                {detail.view.latest_review.criteria_statuses.map((c) => (
                  <div key={c.criterion_id} className="activity-order-row">
                    <span className="mono-xs">{c.criterion_id}</span>
                    <span
                      className={
                        c.status === "verified"
                          ? "chip chip--ok"
                          : c.status === "failed"
                          ? "chip chip--bad"
                          : "chip"
                      }
                    >
                      {statusLabel(c.status)}
                    </span>
                  </div>
                ))}
              </div>
            ) : null}
          </>
        ) : null}
      </div>
    </aside>
  );
}
