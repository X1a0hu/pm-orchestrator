import { useState } from "react";
import type { ProjectDetailResponse, WorkOrder } from "../types/api";
import { shortHash, statusLabel, statusTone } from "../utils/format";

interface WorkOrdersViewProps {
  detail: ProjectDetailResponse;
  statusFilter: string;
  onStatusFilterChange: (next: string) => void;
}

const FILTER_OPTIONS = [
  { id: "all", label: "全部工单" },
  { id: "pending", label: "待执行" },
  { id: "in_progress", label: "施工中" },
  { id: "awaiting_review", label: "待终审" },
  { id: "rework", label: "返工中" },
  { id: "blocked", label: "已阻断" },
  { id: "accepted", label: "已接受" },
];

export function WorkOrdersView({
  detail,
  statusFilter,
  onStatusFilterChange,
}: WorkOrdersViewProps) {
  const orders = detail.view.work_orders;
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

  const orderDeliverables = activeOrder
    ? detail.deliverables.filter((item) => item.order_id === activeOrder.order_id)
    : [];
  const latestDeliverable = orderDeliverables[orderDeliverables.length - 1] ?? null;

  const orderEvidence = activeOrder
    ? detail.evidence.filter((item) => item.produced_by === activeOrder.instance_id)
    : [];

  return (
    <div className="stage-body">
      {detail.brief ? (
        <section aria-label="立项摘要与团队成员">
          <div className="section-bar">
            <h2 className="section-title">立项摘要与当前团队</h2>
            <span className="measured-xs">
              {detail.brief.selected_members.length} 名成员
            </span>
          </div>
          <p className="section-subtitle">{detail.brief.summary}</p>
          <ul className="inline-list" aria-label="已选团队成员">
            {detail.brief.selected_members.map((member) => (
              <li key={member.instance_id} className="chip chip--instrument">
                <span>{member.instance_id}</span>
                <span className="measured-xs">({member.role_id})</span>
              </li>
            ))}
          </ul>
        </section>
      ) : null}

      <section aria-label="工单进度列表">
        <div className="section-bar">
          <h2 className="section-title">工单执行进度</h2>
          <div className="filter-row" role="group" aria-label="按工单状态筛选">
            {FILTER_OPTIONS.map((option) => {
              const count =
                option.id === "all"
                  ? orders.length
                  : orders.filter((item) => item.status === option.id).length;
              return (
                <button
                  key={option.id}
                  type="button"
                  className="filter-chip"
                  aria-pressed={statusFilter === option.id}
                  onClick={() => onStatusFilterChange(option.id)}
                >
                  <span>{option.label}</span>
                  <span className="measured-xs">{count}</span>
                </button>
              );
            })}
          </div>
        </div>

        {filtered.length === 0 ? (
          <div className="inspector-well">
            <p className="section-subtitle">
              {orders.length === 0
                ? "当前项目尚未生成施工工单，方案锁定后会按交付物自动派单。"
                : "当前筛选条件下没有匹配的工单，可切回“全部工单”查看完整列表。"}
            </p>
          </div>
        ) : (
          <div className="table-wrap">
            <table className="data-table">
              <thead>
                <tr>
                  <th>成员实例</th>
                  <th>角色插件</th>
                  <th>状态</th>
                  <th>关联验收项</th>
                  <th>返工计数</th>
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
                        selected ? "is-selectable is-selected" : "is-selectable"
                      }
                      onClick={() => setSelectedOrderId(order.order_id)}
                    >
                      <td>
                        <div className="measured">{order.instance_id}</div>
                        <div className="measured-xs">{order.order_id}</div>
                      </td>
                      <td>{order.role_id}</td>
                      <td>
                        <span className={`chip chip--${statusTone(order.status)}`}>
                          {statusLabel(order.status)}
                        </span>
                      </td>
                      <td className="measured-xs">
                        {order.criteria_ids.join(", ") || "无"}
                      </td>
                      <td className="measured">
                        {order.rework_count}/{order.max_reworks}
                      </td>
                      <td className="measured-xs">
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
        )}
      </section>

      {activeOrder ? (
        <section className="inspector-well" aria-label="所选工单详情">
          <div className="section-bar">
            <h3 className="section-title">
              工单详情：{activeOrder.instance_id}
            </h3>
            <span className="measured-xs">
              规格 v{activeOrder.spec_version} 快照 {shortHash(activeOrder.base_snapshot)}
            </span>
          </div>

          <dl className="kv-grid">
            <div className="kv-item">
              <dt>工单目标</dt>
              <dd>{activeOrder.goal}</dd>
            </div>
            <div className="kv-item">
              <dt>授权工具</dt>
              <dd className="measured-xs">
                {activeOrder.allowed_tools.join(", ") || "无"}
              </dd>
            </div>
            <div className="kv-item">
              <dt>前置依赖工单</dt>
              <dd className="measured-xs">
                {activeOrder.dependencies.join(", ") || "无前置依赖"}
              </dd>
            </div>
            {activeOrder.blocked_reason ? (
              <div className="kv-item">
                <dt>阻断原因</dt>
                <dd>{activeOrder.blocked_reason}</dd>
              </div>
            ) : null}
          </dl>

          {activeOrder.rework_feedback.length > 0 ? (
            <div>
              <h3 className="field-label">返工与协作备注</h3>
              <ul className="question-list">
                {activeOrder.rework_feedback.map((item, idx) => (
                  <li key={idx}>{item}</li>
                ))}
              </ul>
            </div>
          ) : null}

          {latestDeliverable ? (
            <div>
              <h3 className="field-label">最新交付物与实测命令</h3>
              <p className="section-subtitle">{latestDeliverable.summary}</p>
              <dl className="kv-grid">
                <div className="kv-item">
                  <dt>实际改动文件</dt>
                  <dd className="measured-xs">
                    {latestDeliverable.changed_files.join(", ") || "无文件变更"}
                  </dd>
                </div>
                <div className="kv-item">
                  <dt>结果快照</dt>
                  <dd className="measured-xs">
                    {shortHash(latestDeliverable.result_snapshot)}
                  </dd>
                </div>
              </dl>

              {latestDeliverable.self_check_commands.length > 0 ? (
                <div className="table-wrap">
                  <table className="data-table">
                    <thead>
                      <tr>
                        <th>命令</th>
                        <th>环境</th>
                        <th>退出码</th>
                        <th>输出摘录</th>
                      </tr>
                    </thead>
                    <tbody>
                      {latestDeliverable.self_check_commands.map((cmd, idx) => (
                        <tr
                          key={idx}
                          className={
                            cmd.exit_code === 0 ? "row--plus" : "row--minus"
                          }
                        >
                          <td className="measured-xs">{cmd.command}</td>
                          <td className="measured-xs">{cmd.environment}</td>
                          <td className="measured">{cmd.exit_code}</td>
                          <td className="measured-xs">
                            {cmd.stdout_excerpt || cmd.stderr_excerpt || "空"}
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              ) : null}
            </div>
          ) : null}

          {orderEvidence.length > 0 ? (
            <div>
              <h3 className="field-label">该成员产出的验证证据</h3>
              <ul className="inline-list">
                {orderEvidence.map((ev) => (
                  <li
                    key={ev.evidence_id}
                    className={
                      ev.stale
                        ? "chip"
                        : ev.passed
                        ? "chip chip--ok"
                        : "chip chip--bad"
                    }
                  >
                    <span className="measured-xs">{ev.evidence_id}</span>
                    <span>
                      {ev.stale ? "已失效" : ev.passed ? "通过" : "失败"}
                    </span>
                  </li>
                ))}
              </ul>
            </div>
          ) : null}
        </section>
      ) : null}
    </div>
  );
}
