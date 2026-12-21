import { useState } from "react";
import type { ProjectDetailResponse, WorkOrder } from "../types/api";
import { shortHash, statusLabel } from "../utils/format";
import { TaskContent } from "./TaskContent";
import { BotAvatar } from "./BotAvatar";
import { MenuIcon, PlusIcon } from "./Icons";
import { ReworkCard, type GrantRework } from "./ReworkCard";

interface WorkOrdersViewProps {
  detail: ProjectDetailResponse | null;
  statusFilter: string;
  onStatusFilterChange: (next: string) => void;
  onOpenMobileSidebar: () => void;
  onOpenNewDialog: () => void;
  onInspectBot: (instanceId: string) => void;
  onGrant: GrantRework;
}

const FILTER_OPTIONS = [
  { id: "all", label: "全部" },
  { id: "pending", label: "待执行" },
  { id: "in_progress", label: "施工中" },
  { id: "awaiting_review", label: "待终审" },
  { id: "rework", label: "返工中" },
  { id: "blocked", label: "已阻断" },
  { id: "accepted", label: "已接受" },
];

function chipClass(status: string): string {
  if (status === "accepted" || status === "completed") return "chip chip--ok";
  if (status === "blocked") return "chip chip--bad";
  if (status === "rework") return "chip chip--warn";
  if (status === "in_progress" || status === "awaiting_review")
    return "chip chip--accent";
  return "chip";
}

export function WorkOrdersView({
  detail,
  statusFilter,
  onStatusFilterChange,
  onOpenMobileSidebar,
  onOpenNewDialog,
  onInspectBot,
  onGrant,
}: WorkOrdersViewProps) {
  const orders = detail?.view.work_orders ?? [];
  const filtered =
    statusFilter === "all"
      ? orders
      : orders.filter((item) => item.status === statusFilter);

  const [selectedOrderId, setSelectedOrderId] = useState<string | null>(
    orders[0]?.order_id ?? null
  );

  const activeOrder: WorkOrder | null =
    filtered.find((item) => item.order_id === selectedOrderId) ??
    filtered[0] ??
    null;

  const submissions = (detail?.deliverables ?? []).filter(d => d.order_id === activeOrder?.order_id).reverse();
  const latestDeliverable = submissions[0];

  return (
    <section className="main-stage" aria-label="工单与进度总览">
      <header className="stage-header">
        <div className="stage-header-left">
          <button
            type="button"
            className="icon-btn mobile-menu-btn"
            aria-label="打开侧栏"
            onClick={onOpenMobileSidebar}
          >
            <MenuIcon size={16} />
          </button>
          <div className="stage-title-stack">
            <span className="stage-title">工单与进度</span>
            <span className="stage-subtitle">
              {detail
                ? `${detail.view.project_id} · 共 ${orders.length} 张工单`
                : "选择或新建项目查看工单执行进度"}
            </span>
          </div>
        </div>
        <div className="stage-header-right">
          <button
            type="button"
            className="btn btn--primary"
            onClick={onOpenNewDialog}
          >
            <PlusIcon size={14} />
            <span>新建项目</span>
          </button>
        </div>
      </header>

      <div className="page-scroll">
        <div className="page-inner">
          <div className="page-head">
            <div>
              <h1 className="page-title">工单执行面板</h1>
              <p className="page-desc">
                {detail
                  ? detail.brief?.summary ?? detail.view.user_request
                  : "每个交付物分配唯一负责人，严格受 write_scope 与共享文件归属约束。"}
              </p>
            </div>
            <div className="segment-row" role="group" aria-label="按状态筛选">
              {FILTER_OPTIONS.map((opt) => {
                const count =
                  opt.id === "all"
                    ? orders.length
                    : orders.filter((o) => o.status === opt.id).length;
                return (
                  <button
                    key={opt.id}
                    type="button"
                    className="segment-btn"
                    aria-pressed={statusFilter === opt.id}
                    onClick={() => onStatusFilterChange(opt.id)}
                  >
                    <span>{opt.label}</span>
                    <span className="mono-xs">{count}</span>
                  </button>
                );
              })}
            </div>
          </div>

          {detail && <ReworkCard detail={detail} onGrant={onGrant} />}
          {!detail || filtered.length === 0 ? (
            <div className="panel-card panel-card-pad">
              <p className="page-desc">
                {!detail
                  ? "当前暂无打开的项目，点击右上角“新建项目”即可启动。"
                  : orders.length === 0
                  ? "方案尚未锁定，完成澄清与签核后会在此生成工单列表。"
                  : "当前状态下没有匹配工单。"}
              </p>
            </div>
          ) : (
            <div className="panel-card">
              <div className="table-wrap">
                <table className="data-table">
                  <thead>
                    <tr>
                      <th>成员实例</th>
                      <th>角色</th>
                      <th>状态</th>
                      <th>验收项</th>
                      <th>返工</th>
                      <th>写入范围</th>
                    </tr>
                  </thead>
                  <tbody>
                    {filtered.map((order) => {
                      const selected = activeOrder?.order_id === order.order_id;
                      return (
                        <tr
                          key={order.order_id}
                          className={
                            selected
                              ? "is-selectable is-selected"
                              : "is-selectable"
                          }
                          onClick={() => setSelectedOrderId(order.order_id)}
                        >
                          <td>
                            <div className="activity-order-main">
                              <BotAvatar
                                roleId={order.role_id}
                                instanceId={order.instance_id}
                                size={22}
                              />
                              <div>
                                <div className="mono">{order.instance_id}</div>
                                <div className="mono-xs">{order.order_id}</div>
                              </div>
                            </div>
                          </td>
                          <td>{order.role_id}</td>
                          <td>
                            <span className={chipClass(order.status)}>
                              {statusLabel(order.status)}
                            </span>
                          </td>
                          <td className="mono-xs">
                            {order.criteria_ids.join(", ") || "无"}
                          </td>
                          <td className="mono">
                            {order.rework_count}/{order.max_reworks}
                          </td>
                          <td className="mono-xs">
                            {order.write_scope.length > 0
                              ? order.write_scope.join(", ")
                              : "只读"}
                          </td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>
            </div>
          )}

          {activeOrder ? (
            <div className="panel-card panel-card-pad">
              <div className="page-head">
                <div>
                  <h2 className="ask-card-title">
                    工单详情 · {activeOrder.instance_id}
                  </h2>

                </div>
                <button
                  type="button"
                  className="btn"
                  onClick={() => onInspectBot(activeOrder.instance_id)}
                >
                  打开成员轨迹与档案
                </button>
              </div>

              {detail && <TaskContent detail={detail} order={activeOrder}/>}
              <dl className="approval-detail-box">
                <div className="approval-kv">
                  <dt>规格版本与基准快照</dt>
                  <dd className="mono-xs">
                    v{activeOrder.spec_version} / {shortHash(activeOrder.base_snapshot)}
                  </dd>
                </div>
                <div className="approval-kv">
                  <dt>授权工具</dt>
                  <dd className="mono-xs">
                    {activeOrder.allowed_tools.join(", ") || "无"}
                  </dd>
                </div>
                <div className="approval-kv">
                  <dt>前置依赖</dt>
                  <dd className="mono-xs">
                    {activeOrder.dependencies.join(", ") || "无"}
                  </dd>
                </div>
                {activeOrder.blocked_reason ? (
                  <div className="approval-kv">
                    <dt>阻断说明</dt>
                    <dd>{activeOrder.blocked_reason}</dd>
                  </div>
                ) : null}
              </dl>

              {latestDeliverable ? (
                <>
                  <p className="page-desc">{latestDeliverable.summary}</p>
                  {submissions.length > 1 && <details className="order-submissions">
                    <summary>历次交付 · 共 {submissions.length} 次</summary>
                    {submissions.map((d, index) => <section key={d.attempt_id || index}>
                      <p><strong>第 {submissions.length - index} 次</strong> · 快照 {shortHash(d.result_snapshot)}</p>
                      <p>{d.summary}</p>
                      {d.unresolved_issues.length > 0 && <p>未决事项 · {d.unresolved_issues.join("、")}</p>}
                      {d.attempt_id && <small className="mono-xs">{d.attempt_id}</small>}
                    </section>)}
                  </details>}
                  <div className="drawer-section-label">
                    最新交付物 · 改动文件：
                    <span className="mono-xs">
                      {latestDeliverable.changed_files.join(", ") || "无"}
                    </span>
                  </div>
                  {latestDeliverable.self_check_commands.map((cmd, idx) => (
                    <pre key={idx} className="code-block">
                      {`$ ${cmd.command}\n[exit=${cmd.exit_code} env=${cmd.environment}] ${cmd.stdout_excerpt || cmd.stderr_excerpt}`}
                    </pre>
                  ))}
                </>
              ) : null}
            </div>
          ) : null}
        </div>
      </div>
    </section>
  );
}
