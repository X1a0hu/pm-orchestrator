import type { ProjectDetailResponse } from "../types/api";
import { formatTime, shortHash, statusLabel } from "../utils/format";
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
  const evidence = detail?.evidence ?? [];
  const approvalRequests = detail?.approval_requests ?? [];
  const decisionsById = new Map(
    (detail?.approval_decisions ?? []).map((item) => [item.approval_id, item])
  );
  const externalOps = detail?.external_operations ?? [];

  return (
    <section className="main-stage" aria-label="验证证据与审批台账">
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
              所有通过结论均强绑定当前候选代码快照，旧快照绿灯自动作废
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
                  </div>
                  {review ? (
                    <span
                      className={
                        review.verdict === "accepted"
                          ? "chip chip--ok"
                          : "chip chip--bad"
                      }
                    >
                      {statusLabel(review.verdict)}
                    </span>
                  ) : null}
                </div>

                {review ? (
                  <div className="table-wrap">
                    <table className="data-table">
                      <thead>
                        <tr>
                          <th>验收项</th>
                          <th>状态</th>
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
                            <td className="mono">{item.criterion_id}</td>
                            <td>
                              <span
                                className={
                                  item.status === "verified"
                                    ? "chip chip--ok"
                                    : item.status === "failed"
                                    ? "chip chip--bad"
                                    : "chip"
                                }
                              >
                                {statusLabel(item.status)}
                              </span>
                            </td>
                            <td className="mono-xs">
                              {item.evidence_ids.join(", ") || "无"}
                            </td>
                            <td>{item.notes || "已对照当前快照核验"}</td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                ) : null}
              </div>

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
                      <pre className="code-block diff-block">{patch.unified_diff.split("\n").map((line, i) => (
                        <span key={i} className={line.startsWith("+") ? "diff-add" : line.startsWith("-") ? "diff-remove" : ""}>
                          {line}{"\n"}
                        </span>
                      ))}</pre>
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
                    <table className="data-table">
                      <thead>
                        <tr>
                          <th>证据编号</th>
                          <th>验证角色</th>
                          <th>绑定快照</th>
                          <th>时效</th>
                          <th>结果</th>
                          <th>摘要</th>
                        </tr>
                      </thead>
                      <tbody>
                        {evidence.map((ev) => {
                          const fresh =
                            !ev.stale &&
                            ev.snapshot_hash === detail.view.current_snapshot;
                          return (
                            <tr key={ev.evidence_id}>
                              <td className="mono-xs">{ev.evidence_id}</td>
                              <td>
                                <div className="mono-xs">{ev.produced_by}</div>
                                <div className="stage-subtitle">
                                  {ev.role_id}
                                  <span className="chip">{ev.check_kind === "command_verification" ? "命令实测" : "静态检查"}</span>
                                </div>
                              </td>
                              <td className="mono-xs">
                                {shortHash(ev.snapshot_hash)}
                              </td>
                              <td>
                                <span
                                  className={
                                    fresh ? "chip chip--accent" : "chip"
                                  }
                                >
                                  {fresh ? "当前快照有效" : "旧快照已失效"}
                                </span>
                              </td>
                              <td>
                                <span
                                  className={
                                    ev.passed
                                      ? "chip chip--ok"
                                      : "chip chip--bad"
                                  }
                                >
                                  {ev.passed ? "通过" : "失败"}
                                </span>
                              </td>
                              <td>
                                <div>{ev.summary}</div>
                                {ev.expected_vs_actual ? (
                                  <div className="stage-subtitle">
                                    {ev.expected_vs_actual}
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
                    <table className="data-table">
                      <thead>
                        <tr>
                          <th>审批编号</th>
                          <th>命令与环境</th>
                          <th>制品版本</th>
                          <th>状态</th>
                          <th>审批人及时间</th>
                        </tr>
                      </thead>
                      <tbody>
                        {approvalRequests.map((req) => {
                          const decision = decisionsById.get(req.approval_id);
                          return (
                            <tr key={req.approval_id}>
                              <td className="mono-xs">{req.approval_id}</td>
                              <td>
                                <div className="mono-xs">{req.operation}</div>
                                <div className="stage-subtitle">
                                  {req.target_environment}
                                </div>
                              </td>
                              <td className="mono-xs">
                                {shortHash(req.artifact_version)}
                              </td>
                              <td>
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
                              </td>
                              <td>
                                {decision
                                  ? `${decision.approver} (${formatTime(decision.decided_at)})`
                                  : "等待人工审批"}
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
                    <table className="data-table">
                      <thead>
                        <tr>
                          <th>外部操作</th>
                          <th>环境与命令</th>
                          <th>状态</th>
                          <th>回执引用</th>
                        </tr>
                      </thead>
                      <tbody>
                        {externalOps.map((op) => (
                          <tr key={op.op_id}>
                            <td className="mono-xs">{op.op_id}</td>
                            <td className="mono-xs">
                              {op.target_environment}: {op.operation}
                            </td>
                            <td>
                              <span
                                className={
                                  op.status === "confirmed_succeeded"
                                    ? "chip chip--ok"
                                    : "chip chip--warn"
                                }
                              >
                                {statusLabel(op.status)}
                              </span>
                            </td>
                            <td className="mono-xs">
                              {op.external_ref || "待核对"}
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
