import type { ProjectDetailResponse } from "../types/api";
import {
  formatTime,
  shortHash,
  statusLabel,
  statusTone,
} from "../utils/format";

interface EvidenceViewProps {
  detail: ProjectDetailResponse;
}

export function EvidenceView({ detail }: EvidenceViewProps) {
  const { view, evidence, approval_requests, approval_decisions, external_operations } =
    detail;
  const review = view.latest_review;
  const decisionsById = new Map(
    approval_decisions.map((item) => [item.approval_id, item])
  );

  return (
    <div className="stage-body">
      <section aria-label="验收项覆盖总览">
        <div className="section-bar">
          <h2 className="section-title">终审报告与验收项覆盖</h2>
          {review ? (
            <span className={`chip chip--${statusTone(review.verdict)}`}>
              {statusLabel(review.verdict)}
            </span>
          ) : null}
        </div>

        {review ? (
          <>
            <p className="section-subtitle">{review.summary}</p>
            <div className="table-wrap">
              <table className="data-table">
                <thead>
                  <tr>
                    <th>验收项</th>
                    <th>核验状态</th>
                    <th>绑定证据</th>
                    <th>说明</th>
                  </tr>
                </thead>
                <tbody>
                  {review.criteria_statuses.map((item) => (
                    <tr
                      key={item.criterion_id}
                      className={
                        item.status === "verified"
                          ? "row--plus"
                          : item.status === "failed"
                          ? "row--minus"
                          : undefined
                      }
                    >
                      <td className="measured">{item.criterion_id}</td>
                      <td>
                        <span className={`chip chip--${statusTone(item.status)}`}>
                          {statusLabel(item.status)}
                        </span>
                      </td>
                      <td className="measured-xs">
                        {item.evidence_ids.join(", ") || "无"}
                      </td>
                      <td>{item.notes || "已对照当前快照核验"}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </>
        ) : (
          <div className="inspector-well">
            <p className="section-subtitle">
              尚无终审报告。工单执行与独立验证完成后，主 Agent 会汇总绑定当前代码快照的核验结论。
            </p>
          </div>
        )}
      </section>

      <section aria-label="版本绑定实测证据">
        <div className="section-bar">
          <h2 className="section-title">实测证据台账</h2>
          <span className="measured-xs">{evidence.length} 条记录</span>
        </div>

        {evidence.length === 0 ? (
          <div className="inspector-well">
            <p className="section-subtitle">
              暂无实测证据。QA、Security 或 DevOps 执行验证后会在此记录快照与实测命令。
            </p>
          </div>
        ) : (
          <div className="table-wrap">
            <table className="data-table">
              <thead>
                <tr>
                  <th>证据编号</th>
                  <th>产出角色</th>
                  <th>绑定快照</th>
                  <th>时效</th>
                  <th>结论</th>
                  <th>预期与实际</th>
                </tr>
              </thead>
              <tbody>
                {evidence.map((item) => {
                  const fresh =
                    !item.stale && item.snapshot_hash === view.current_snapshot;
                  return (
                    <tr key={item.evidence_id}>
                      <td className="measured-xs">{item.evidence_id}</td>
                      <td>
                        <div className="measured-xs">{item.produced_by}</div>
                        <div className="section-subtitle">{item.role_id}</div>
                      </td>
                      <td className="measured-xs" title={item.snapshot_hash}>
                        {shortHash(item.snapshot_hash)}
                      </td>
                      <td>
                        <span
                          className={
                            fresh ? "chip chip--instrument" : "chip"
                          }
                        >
                          {fresh ? "当前快照有效" : "旧快照已失效"}
                        </span>
                      </td>
                      <td>
                        <span
                          className={
                            item.passed ? "chip chip--ok" : "chip chip--bad"
                          }
                        >
                          {item.passed ? "通过" : "失败"}
                        </span>
                      </td>
                      <td>
                        <div>{item.summary}</div>
                        {item.expected_vs_actual ? (
                          <div className="section-subtitle">
                            {item.expected_vs_actual}
                          </div>
                        ) : null}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
      </section>

      <section aria-label="人工审批与外部操作台账">
        <h2 className="section-title">人工审批与外部操作记录</h2>

        {approval_requests.length === 0 && external_operations.length === 0 ? (
          <div className="inspector-well">
            <p className="section-subtitle">
              本项目尚未触发高危操作审批或外部发布指令。
            </p>
          </div>
        ) : (
          <div className="table-wrap">
            <table className="data-table">
              <thead>
                <tr>
                  <th>审批编号</th>
                  <th>操作与环境</th>
                  <th>制品快照</th>
                  <th>状态</th>
                  <th>审批人及备注</th>
                </tr>
              </thead>
              <tbody>
                {approval_requests.map((req) => {
                  const decision = decisionsById.get(req.approval_id);
                  return (
                    <tr key={req.approval_id}>
                      <td className="measured-xs">{req.approval_id}</td>
                      <td>
                        <div className="measured-xs">{req.operation}</div>
                        <div className="section-subtitle">
                          环境 {req.target_environment}
                        </div>
                      </td>
                      <td className="measured-xs">
                        {shortHash(req.artifact_version)}
                      </td>
                      <td>
                        <span className={`chip chip--${statusTone(req.status)}`}>
                          {statusLabel(req.status)}
                        </span>
                      </td>
                      <td>
                        {decision ? (
                          <div>
                            <div>
                              {decision.approver} ({formatTime(decision.decided_at)})
                            </div>
                            <div className="section-subtitle">
                              {decision.reason || "无备注"}
                            </div>
                          </div>
                        ) : (
                          "等待审批"
                        )}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}

        {external_operations.length > 0 ? (
          <div className="table-wrap">
            <table className="data-table">
              <thead>
                <tr>
                  <th>操作编号</th>
                  <th>环境与命令</th>
                  <th>执行状态</th>
                  <th>外部回执</th>
                  <th>更新时间</th>
                </tr>
              </thead>
              <tbody>
                {external_operations.map((op) => (
                  <tr key={op.op_id}>
                    <td className="measured-xs">{op.op_id}</td>
                    <td className="measured-xs">
                      {op.target_environment}: {op.operation}
                    </td>
                    <td>
                      <span className={`chip chip--${statusTone(op.status)}`}>
                        {statusLabel(op.status)}
                      </span>
                    </td>
                    <td className="measured-xs">
                      {op.external_ref || "待外部核对"}
                    </td>
                    <td className="measured-xs">{formatTime(op.updated_at)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        ) : null}
      </section>
    </div>
  );
}
