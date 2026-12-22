import { useEffect, useState } from "react";
import type { ProjectDetailResponse } from "../types/api";
import { memberLabel, statusLabel } from "../utils/format";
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
  const preservation = activeSpec?.preservation_contract;
  const sharedEntries = activeSpec
    ? Object.entries(activeSpec.shared_file_owners)
    : [];

  return (
    <section className="main-stage review-page" aria-label="统一方案与跨角色接口契约">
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
                ? `统一方案 v${activeSpec.version} · ${statusLabel(activeSpec.status)}`
                : "尚无统一规格方案"}
            </span>
          </div>
        </div>
      </header>

      <div className="page-scroll">
        <div className="page-inner">
          {detail && <div className="path-row">
            {detail.brief && <span className="chip chip--accent">
              {{auto: "自动判断", greenfield: "从 0 新建", modify: "存量修改", refactor: "代码重构"}[detail.brief.change_intent]}
            </span>}
            <code className="mono-xs">{detail.workspace_path}</code>
          </div>}
          {!activeSpec ? (
            <div className="panel-card panel-card-pad">
              <h1 className="page-title">尚未生成统一规格方案</h1>
              <p className="page-desc">
                完成需求澄清与成员提案汇总后，这里会显示各版方案、评审意见和接口约定。
              </p>
            </div>
          ) : (
            <>
              <div className="page-head">
                <div>
                  <h1 className="page-title">
                    统一方案 v{activeSpec.version}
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

              {preservation && <section className="panel-card panel-card-pad">
                <h2 className="ask-card-title">重构行为保真契约</h2>
                {Object.entries({
                  保留接口: preservation.preserved_interfaces,
                  保留行为: preservation.preserved_behaviors,
                  允许变更: preservation.allowed_changes,
                  基线检查: preservation.baseline_checks,
                  回归检查: preservation.regression_checks,
                }).map(([label, values]) => (
                  <div className="audit-row" key={label}>
                    <strong>{label}</strong>
                    {values.length ? values.map((v, i) => <div key={i}>{v}</div>) : "：未指定"}
                  </div>
                ))}
              </section>}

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
                  <table className="data-table record-table">
                    <thead>
                      <tr>
                        <th scope="col">条款</th>
                        <th scope="col">负责人</th>
                        <th scope="col">定向评审者</th>
                        <th scope="col">内容</th>
                        <th scope="col">关联验收项</th>
                      </tr>
                    </thead>
                    <tbody>
                      {activeSpec.clauses.map((clause) => (
                        <tr key={clause.clause_id}>
                          <td data-label="条款" className="mono"><div>{clause.clause_id}</div></td>
                          <td data-label="负责人" className="mono-xs"><div>{clause.owner_instance_id}</div></td>
                          <td data-label="定向评审者" className="mono-xs">
                            <div>
                              {clause.required_reviewers.join(", ") || "无"}
                            </div>
                          </td>
                          <td data-label="内容">
                            <div>
                              <div>{clause.title}</div>
                              <div className="stage-subtitle">{clause.details}</div>
                            </div>
                          </td>
                          <td data-label="关联验收项" className="mono-xs">
                            <div>
                              {clause.related_criteria_ids.join(", ") || "无"}
                            </div>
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
                    <table className="data-table record-table">
                      <thead>
                        <tr>
                          <th scope="col">评审成员</th>
                          <th scope="col">条款</th>
                          <th scope="col">决定</th>
                          <th scope="col">依据 / 冲突点</th>
                          <th scope="col">解除条件</th>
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
                              <td data-label="评审成员">
                                <div>
                                  {memberLabel(review.role_id, review.reviewer_instance_id)}
                                  <div className="stage-subtitle mono-xs">{review.reviewer_instance_id}</div>
                                </div>
                              </td>
                              <td data-label="条款" className="mono-xs"><div>{fb.clause_id}</div></td>
                              <td data-label="决定">
                                <div>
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
                                </div>
                              </td>
                              <td data-label="依据 / 冲突点">
                                <div>
                                  <div>{fb.basis_or_conflict}</div>
                                  {fb.consequence ? (
                                    <div className="stage-subtitle">
                                      后果：{fb.consequence}
                                    </div>
                                  ) : null}
                                </div>
                              </td>
                              <td data-label="解除条件"><div>{fb.resolution_condition || "已满足"}</div></td>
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
                    <table className="data-table record-table">
                      <thead>
                        <tr>
                          <th scope="col">共享文件路径</th>
                          <th scope="col">唯一写入负责人</th>
                        </tr>
                      </thead>
                      <tbody>
                        {sharedEntries.map(([path, owner]) => (
                          <tr key={path}>
                            <td data-label="共享文件路径" className="mono-xs"><div>{path}</div></td>
                            <td data-label="唯一写入负责人" className="mono-xs"><div>{owner}</div></td>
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
