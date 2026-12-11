import { useEffect, useState } from "react";
import type { ProjectDetailResponse } from "../types/api";
import { statusLabel } from "../utils/format";
import { MenuIcon } from "./Icons";

interface SpecViewProps {
  detail: ProjectDetailResponse | null;
  onOpenMobileSidebar: () => void;
}

export function SpecView({ detail, onOpenMobileSidebar }: SpecViewProps) {
  const specs = detail?.specs ?? [];
  const latestVersion = specs[specs.length - 1]?.version ?? 0;
  const [selectedVersion, setSelectedVersion] = useState<number>(latestVersion);

  useEffect(() => {
    setSelectedVersion(latestVersion);
  }, [latestVersion]);

  const activeSpec =
    specs.find((item) => item.version === selectedVersion) ??
    specs[specs.length - 1] ??
    null;

  const reviews =
    detail && activeSpec
      ? detail.spec_reviews[String(activeSpec.version)] ?? []
      : [];
  const sharedEntries = activeSpec
    ? Object.entries(activeSpec.shared_file_owners)
    : [];

  return (
    <section className="main-stage" aria-label="统一方案与跨角色接口契约">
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
            <span className="stage-title">方案与契约</span>
            <span className="stage-subtitle">
              {activeSpec
                ? `UnifiedSpec v${activeSpec.version} · ${statusLabel(activeSpec.status)}`
                : "尚无统一规格方案"}
            </span>
          </div>
        </div>
      </header>

      <div className="page-scroll">
        <div className="page-inner">
          {!activeSpec ? (
            <div className="panel-card panel-card-pad">
              <h1 className="page-title">尚未生成统一规格方案</h1>
              <p className="page-desc">
                完成需求澄清与成员提案汇总后，带版本的 UnifiedSpec、定向签核意见与正常/异常接口契约将在此呈现。
              </p>
            </div>
          ) : (
            <>
              <div className="page-head">
                <div>
                  <h1 className="page-title">
                    UnifiedSpec v{activeSpec.version}
                  </h1>
                  <p className="page-desc">{activeSpec.summary}</p>
                </div>

                <div className="segment-row" role="group" aria-label="版本切换">
                  {specs.map((spec) => (
                    <button
                      key={spec.version}
                      type="button"
                      className="segment-btn"
                      aria-pressed={activeSpec.version === spec.version}
                      onClick={() => setSelectedVersion(spec.version)}
                    >
                      <span className="mono-xs">v{spec.version}</span>
                      <span>{statusLabel(spec.status)}</span>
                    </button>
                  ))}
                </div>
              </div>

              {activeSpec.revision_reason || activeSpec.blocked_reason ? (
                <div className="panel-card panel-card-pad">
                  {activeSpec.revision_reason ? (
                    <div className="page-desc">
                      修订原因：{activeSpec.revision_reason}
                    </div>
                  ) : null}
                  {activeSpec.blocked_reason ? (
                    <div className="field-helper--error">
                      阻塞说明：{activeSpec.blocked_reason}
                    </div>
                  ) : null}
                </div>
              ) : null}

              <div className="panel-card">
                <div className="table-wrap">
                  <table className="data-table">
                    <thead>
                      <tr>
                        <th>条款</th>
                        <th>负责人</th>
                        <th>定向评审者</th>
                        <th>内容</th>
                        <th>关联验收项</th>
                      </tr>
                    </thead>
                    <tbody>
                      {activeSpec.clauses.map((clause) => (
                        <tr key={clause.clause_id}>
                          <td className="mono">{clause.clause_id}</td>
                          <td className="mono-xs">{clause.owner_instance_id}</td>
                          <td className="mono-xs">
                            {clause.required_reviewers.join(", ") || "无"}
                          </td>
                          <td>
                            <div>{clause.title}</div>
                            <div className="stage-subtitle">{clause.details}</div>
                          </td>
                          <td className="mono-xs">
                            {clause.related_criteria_ids.join(", ") || "无"}
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </div>

              {reviews.length > 0 ? (
                <div className="panel-card">
                  <div className="table-wrap">
                    <table className="data-table">
                      <thead>
                        <tr>
                          <th>评审成员</th>
                          <th>条款</th>
                          <th>决定</th>
                          <th>依据 / 冲突点</th>
                          <th>解除条件</th>
                        </tr>
                      </thead>
                      <tbody>
                        {reviews.flatMap((review) =>
                          review.clause_feedbacks.map((fb, idx) => (
                            <tr
                              key={`${review.reviewer_instance_id}-${fb.clause_id}-${idx}`}
                              className={
                                fb.decision === "approve"
                                  ? "row--plus"
                                  : "row--minus"
                              }
                            >
                              <td>
                                <div className="mono-xs">
                                  {review.reviewer_instance_id}
                                </div>
                                <div className="stage-subtitle">
                                  {review.role_id}
                                </div>
                              </td>
                              <td className="mono-xs">{fb.clause_id}</td>
                              <td>
                                <span
                                  className={
                                    fb.decision === "approve"
                                      ? "chip chip--ok"
                                      : "chip chip--bad"
                                  }
                                >
                                  {fb.decision === "approve"
                                    ? "同意签核"
                                    : "提出异议"}
                                </span>
                              </td>
                              <td>
                                <div>{fb.basis_or_conflict}</div>
                                {fb.consequence ? (
                                  <div className="stage-subtitle">
                                    后果：{fb.consequence}
                                  </div>
                                ) : null}
                              </td>
                              <td>{fb.resolution_condition || "已满足"}</td>
                            </tr>
                          ))
                        )}
                      </tbody>
                    </table>
                  </div>
                </div>
              ) : null}

              {activeSpec.contracts.map((contract) => {
                const normals = contract.examples.filter(
                  (e) => e.kind === "normal"
                );
                const errors = contract.examples.filter(
                  (e) => e.kind === "error"
                );
                return (
                  <div
                    key={contract.contract_id}
                    className="panel-card panel-card-pad"
                  >
                    <div className="page-head">
                      <div>
                        <h2 className="ask-card-title">
                          {contract.title} ({contract.contract_id})
                        </h2>
                        <p className="page-desc">{contract.spec_summary}</p>
                      </div>
                      <span className="mono-xs">
                        提供方 {contract.provider_instance_id} → 消费方{" "}
                        {contract.consumer_instance_ids.join(", ")}
                      </span>
                    </div>

                    <div className="contract-compare">
                      <div className="contract-pane contract-pane--normal">
                        <span className="field-label">正常样例</span>
                        {normals.map((ex, i) => (
                          <div key={i}>
                            <div className="stage-subtitle">{ex.name}</div>
                            <pre className="code-block">
                              {JSON.stringify(
                                {
                                  input: ex.request_or_input,
                                  expected: ex.expected_output,
                                },
                                null,
                                2
                              )}
                            </pre>
                          </div>
                        ))}
                      </div>
                      <div className="contract-pane contract-pane--error">
                        <span className="field-label">异常样例</span>
                        {errors.map((ex, i) => (
                          <div key={i}>
                            <div className="stage-subtitle">{ex.name}</div>
                            <pre className="code-block">
                              {JSON.stringify(
                                {
                                  input: ex.request_or_input,
                                  expected: ex.expected_output,
                                },
                                null,
                                2
                              )}
                            </pre>
                          </div>
                        ))}
                      </div>
                    </div>
                  </div>
                );
              })}

              {sharedEntries.length > 0 ? (
                <div className="panel-card">
                  <div className="table-wrap">
                    <table className="data-table">
                      <thead>
                        <tr>
                          <th>共享文件路径</th>
                          <th>唯一写入负责人</th>
                        </tr>
                      </thead>
                      <tbody>
                        {sharedEntries.map(([path, owner]) => (
                          <tr key={path}>
                            <td className="mono-xs">{path}</td>
                            <td className="mono-xs">{owner}</td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                </div>
              ) : null}
            </>
          )}
        </div>
      </div>
    </section>
  );
}
