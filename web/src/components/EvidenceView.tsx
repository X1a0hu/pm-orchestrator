import type { ProjectDetailResponse } from "../types/api";
import { formatTime, shortHash, statusLabel } from "../utils/format";
import { ExecutionLedger } from "./ExecutionLedger";
import { criterionLabel, modelSource, staleReview, verificationLabel } from "../utils/verification";
import { MenuIcon } from "./Icons";

interface EvidenceViewProps {
  detail: ProjectDetailResponse | null;
  onOpenMobileSidebar: () => void;
}

export function EvidenceView({
  detail,
  onOpenMobileSidebar,
}: EvidenceViewProps) {
  const review = detail?.view.latest_review ?? null;
  const stale = !!detail && staleReview(detail);
  const evidence = detail?.evidence ?? [];
  const approvalRequests = detail?.approval_requests ?? [];
  const decisionsById = new Map(
    (detail?.approval_decisions ?? []).map((item) => [item.approval_id, item])
  );
  const externalOps = detail?.external_operations ?? [];

  return (
    <section className="main-stage review-page" aria-label="验证证据与审批台账">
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
            <span className="stage-title">证据与审批</span>
            <span className="stage-subtitle">
              按验收项查看验证方式、代码快照、实际执行模型与工单权限
            </span>
          </div>
        </div>
      </header>

      <div className="page-scroll">
        <div className="page-inner">
          {!detail ? (
            <div className="panel-card panel-card-pad">
              <h1 className="page-title">暂无审校与审批记录</h1>
              <p className="page-desc">
                启动项目后，QA、Security、DevOps 的实测证据与高危操作审批台账会在此完整留痕。
              </p>
            </div>
          ) : (
            <>
              <div className="panel-card panel-card-pad">
                <div className="page-head">
                  <div>
                    <h1 className="page-title">终审报告与验收项覆盖</h1>
                    <p className="page-desc">
                      {review
                        ? review.summary
                        : "尚未产出终审报告，待工单执行与验证完成后自动生成。"}
                    </p>
                    {stale && <p className="field-helper field-helper--error" role="status">候选代码、规格或执行轮次已变化，下方为历史记录。</p>}
                    {review?.model_identity && <p className="field-helper">终审模型 {modelSource(review.model_identity)}</p>}
                    {!!review?.author_models?.length && <p className="field-helper">代码作者 {review.author_models.join("、")}</p>}
                    {!!review?.blocking_reasons?.length && <ul>{review.blocking_reasons.map((r, i) => <li key={i}>{r}</li>)}</ul>}
                  </div>
                  {review ? (
                    <span
                      className={
                        !stale && detail.view.code_accepted && review.verdict === "accepted"
                          ? "chip chip--ok"
                          : "chip chip--bad"
                      }
                    >
                      {verificationLabel(detail)}
                    </span>
                  ) : null}
                </div>

                {review ? (
                  <div className="table-wrap">
                    <table className="data-table record-table">
                      <thead>
                        <tr>
                          <th scope="col">验收项</th>
                          <th scope="col">状态</th>
                          <th scope="col">绑定证据</th>
                          <th scope="col">说明</th>
                        </tr>
                      </thead>
                      <tbody>
                        {review.criteria_statuses.map((item) => (
                          <tr
                            key={item.criterion_id}
                            className={
                              !stale && item.status === "verified"
                                ? "row--plus"
                                : item.status === "failed"
                                ? "row--minus"
                                : undefined
                            }
                          >
                            <td data-label="验收项" className="mono"><div>{item.criterion_id}</div></td>
                            <td data-label="状态">
                              <div>
                                <span
                                  className={
                                    !stale && item.status === "verified"
                                      ? "chip chip--ok"
                                      : item.status === "failed"
                                      ? "chip chip--bad"
                                      : "chip"
                                  }
                                >
                                  {stale ? "历史记录" : criterionLabel(item)}
                                </span>
                              </div>
                            </td>
                            <td data-label="绑定证据" className="mono-xs">
                              <div>
                                {item.evidence_ids.join(", ") || "无"}
                              </div>
                            </td>
                            <td data-label="说明"><div>{item.notes || (item.status === "verified" ? "已记录检查结果" : "尚无通过依据")}</div></td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                ) : null}
              </div>

              <ExecutionLedger detail={detail}/>

              {detail.baseline_runs.length > 0 && <section className="panel-card panel-card-pad">
                <h2 className="ask-card-title">改动前基线测试记录</h2>
                {detail.baseline_runs.map(run => (
                  <div className="audit-row" key={run.run_id}>
                    <div className="path-row">
                      <span className={run.passed ? "chip chip--ok" : "chip chip--bad"}>
                        {run.passed ? "通过" : "失败"}
                      </span>
                      <code title={run.snapshot_hash}>{shortHash(run.snapshot_hash)}</code>
                      <span>{formatTime(run.created_at)}</span>
                    </div>
                    <p>{run.summary}</p>
                    {run.commands.map((cmd, i) => (
                      <pre key={i} className="code-block">{[cmd.command + " (exit " + cmd.exit_code + ")",
                        cmd.stdout_excerpt, cmd.stderr_excerpt].filter(Boolean).join("\n")}</pre>
                    ))}
                  </div>
                ))}
              </section>}

              {detail.latest_changeset && detail.latest_changeset.patches.length > 0 && (
                <section className="panel-card panel-card-pad">
                  <h2 className="ask-card-title">实际代码变更补丁 · Unified Diff</h2>
                  {detail.latest_changeset.patches.map(patch => (
                    <div key={patch.path} className="audit-row">
                      <div className="path-row">
                        <code>{patch.path}</code>
                        <span className={"chip chip--" + ({added: "ok", modified: "warn", deleted: "bad"})[patch.change_type]}>
                          {patch.change_type}
                        </span>
                        {patch.truncated && <span>补丁已截断</span>}
                      </div>
                      <pre className="code-block diff-block" tabIndex={0} role="region" aria-label={patch.path + " 的变更"}>
                        {patch.unified_diff.split("\n").map((line, i) => (
                          <span key={i} className={line.startsWith("+") ? "diff-add" : line.startsWith("-") ? "diff-remove" : ""}>
                            {line}{"\n"}
                          </span>
                        ))}
                      </pre>
                    </div>
                  ))}
                  {detail.latest_changeset.truncated && <p className="field-helper">仅显示部分变更</p>}
                </section>
              )}

              <div className="panel-card">
                <div className="panel-card-pad">
                  <h2 className="ask-card-title">
                    版本绑定实测证据 ({evidence.length})
                  </h2>
                </div>
                {evidence.length === 0 ? (
                  <div className="panel-card-pad">
                    <p className="page-desc">暂无实测证据。</p>
                  </div>
                ) : (
                  <div className="table-wrap">
                    <table className="data-table record-table">
                      <thead>
                        <tr>
                          <th scope="col">证据编号</th>
                          <th scope="col">验证角色</th>
                          <th scope="col">绑定快照</th>
                          <th scope="col">时效</th>
                          <th scope="col">结果</th>
                          <th scope="col">摘要</th>
                        </tr>
                      </thead>
                      <tbody>
                        {evidence.map((ev) => {
                          const fresh =
                            !detail.candidate_changed && !ev.stale && ev.snapshot_hash === detail.view.current_snapshot &&
                            (!ev.attempt_id || detail.view.work_orders.some(o => o.attempt_id === ev.attempt_id &&
                              o.order_id === ev.order_id && detail.current_order_ids?.includes(o.order_id)));
                          return (
                            <tr key={ev.evidence_id}>
                              <td data-label="证据编号" className="mono-xs"><div>{ev.evidence_id}<div className="field-helper">{ev.criteria_ids.join("、")}</div></div></td>
                              <td data-label="验证角色">
                                <div>
                                  <div className="mono-xs">{ev.produced_by}</div>
                                  <div className="field-helper">{modelSource(ev.model_identity)}</div>
                                  {ev.attempt_id && <code className="mono-xs" title={ev.attempt_id}>{shortHash(ev.attempt_id)}</code>}
                                  <div className="stage-subtitle">
                                    {ev.role_id}
                                    <span className="chip">{ev.check_kind === "command_verification" ? "命令实测" : "静态检查"}</span>
                                  </div>
                                </div>
                              </td>
                              <td data-label="绑定快照" className="mono-xs">
                                <div>
                                  {shortHash(ev.snapshot_hash)}
                                </div>
                              </td>
                              <td data-label="时效">
                                <div>
                                  <span
                                    className={
                                      fresh ? "chip chip--accent" : "chip"
                                    }
                                  >
                                    {fresh ? "当前记录" : "历史记录"}
                                  </span>
                                </div>
                              </td>
                              <td data-label="结果">
                                <div>
                                  <span
                                    className={
                                      !fresh || ev.inconclusive ? "chip" : ev.passed
                                        ? "chip chip--ok"
                                        : "chip chip--bad"
                                    }
                                  >
                                    {ev.inconclusive ? "未验证" : ev.passed ? "通过" : "失败"}
                                  </span>
                                </div>
                              </td>
                              <td data-label="摘要">
                                <div>
                                  <div>{ev.summary}</div>
                                  {ev.expected_vs_actual ? (
                                    <div className="stage-subtitle">
                                      {ev.expected_vs_actual}
                                    </div>
                                  ) : null}
                                </div>
                              </td>
                            </tr>
                          );
                        })}
                      </tbody>
                    </table>
                  </div>
                )}
              </div>

              <div className="panel-card">
                <div className="panel-card-pad">
                  <h2 className="ask-card-title">
                    高危审批与外部操作 ({approvalRequests.length})
                  </h2>
                </div>
                {approvalRequests.length === 0 && externalOps.length === 0 ? (
                  <div className="panel-card-pad">
                    <p className="page-desc">
                      当前项目尚未触发生产发布或高危命令审批。
                    </p>
                  </div>
                ) : (
                  <div className="table-wrap">
                    <table className="data-table record-table">
                      <thead>
                        <tr>
                          <th scope="col">审批编号</th>
                          <th scope="col">命令与环境</th>
                          <th scope="col">制品版本</th>
                          <th scope="col">状态</th>
                          <th scope="col">审批人及时间</th>
                        </tr>
                      </thead>
                      <tbody>
                        {approvalRequests.map((req) => {
                          const decision = decisionsById.get(req.approval_id);
                          return (
                            <tr key={req.approval_id}>
                              <td data-label="审批编号" className="mono-xs"><div>{req.approval_id}</div></td>
                              <td data-label="命令与环境">
                                <div>
                                  <div className="mono-xs">{req.operation}</div>
                                  <div className="stage-subtitle">
                                    {req.target_environment}
                                  </div>
                                </div>
                              </td>
                              <td data-label="制品版本" className="mono-xs">
                                <div>
                                  {shortHash(req.artifact_version)}
                                </div>
                              </td>
                              <td data-label="状态">
                                <div>
                                  <span
                                    className={
                                      req.status === "approved"
                                        ? "chip chip--ok"
                                        : req.status === "pending"
                                        ? "chip chip--warn"
                                        : "chip chip--bad"
                                    }
                                  >
                                    {statusLabel(req.status)}
                                  </span>
                                </div>
                              </td>
                              <td data-label="审批人及时间">
                                <div>
                                  {decision
                                    ? `${decision.approver} (${formatTime(decision.decided_at)})`
                                    : "等待人工审批"}
                                </div>
                              </td>
                            </tr>
                          );
                        })}
                      </tbody>
                    </table>
                  </div>
                )}

                {externalOps.length > 0 ? (
                  <div className="table-wrap">
                    <table className="data-table record-table">
                      <thead>
                        <tr>
                          <th scope="col">外部操作</th>
                          <th scope="col">环境与命令</th>
                          <th scope="col">状态</th>
                          <th scope="col">回执引用</th>
                        </tr>
                      </thead>
                      <tbody>
                        {externalOps.map((op) => (
                          <tr key={op.op_id}>
                            <td data-label="外部操作" className="mono-xs"><div>{op.op_id}</div></td>
                            <td data-label="环境与命令" className="mono-xs">
                              <div>
                                {op.target_environment}: {op.operation}
                              </div>
                            </td>
                            <td data-label="状态">
                              <div>
                                <span
                                  className={
                                    op.status === "confirmed_succeeded"
                                      ? "chip chip--ok"
                                      : "chip chip--warn"
                                  }
                                >
                                  {statusLabel(op.status)}
                                </span>
                              </div>
                            </td>
                            <td data-label="回执引用" className="mono-xs">
                              <div>
                                {op.external_ref || "待核对"}
                              </div>
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                ) : null}
              </div>
            </>
          )}
        </div>
      </div>
    </section>
  );
}
