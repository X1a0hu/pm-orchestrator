import { useEffect, useState } from "react";
import type { ProjectDetailResponse } from "../types/api";
import { statusLabel, statusTone } from "../utils/format";

interface SpecViewProps {
  detail: ProjectDetailResponse;
}

export function SpecView({ detail }: SpecViewProps) {
  const specs = detail.specs;
  const latestVersion = specs[specs.length - 1]?.version ?? 0;
  const [selectedVersion, setSelectedVersion] = useState<number>(latestVersion);

  useEffect(() => {
    setSelectedVersion(latestVersion);
  }, [latestVersion]);

  const activeSpec =
    specs.find((item) => item.version === selectedVersion) ??
    specs[specs.length - 1] ??
    null;

  if (!activeSpec) {
    return (
      <div className="stage-body">
        <div className="inspector-well">
          <h2 className="section-title">尚未生成统一规格方案</h2>
          <p className="section-subtitle">
            待主 Agent 完成需求澄清并汇总成员草案后，带版本的 UnifiedSpec 与接口契约会出现在这里。
          </p>
        </div>
      </div>
    );
  }

  const reviews = detail.spec_reviews[String(activeSpec.version)] ?? [];
  const sharedEntries = Object.entries(activeSpec.shared_file_owners);

  return (
    <div className="stage-body">
      <div className="section-bar">
        <div>
          <h2 className="section-title">统一规格与定向签核</h2>
          <p className="section-subtitle">{activeSpec.summary}</p>
        </div>

        <div className="filter-row" role="group" aria-label="选择规格版本">
          {specs.map((spec) => (
            <button
              key={spec.version}
              type="button"
              className="filter-chip"
              aria-pressed={activeSpec.version === spec.version}
              onClick={() => setSelectedVersion(spec.version)}
            >
              <span className="measured-xs">v{spec.version}</span>
              <span>{statusLabel(spec.status)}</span>
            </button>
          ))}
        </div>
      </div>

      <dl className="kv-grid">
        <div className="kv-item">
          <dt>方案状态</dt>
          <dd>
            <span className={`chip chip--${statusTone(activeSpec.status)}`}>
              {statusLabel(activeSpec.status)}
            </span>
          </dd>
        </div>
        {activeSpec.revision_reason ? (
          <div className="kv-item">
            <dt>版本修订原因</dt>
            <dd>{activeSpec.revision_reason}</dd>
          </div>
        ) : null}
        {activeSpec.blocked_reason ? (
          <div className="kv-item">
            <dt>当前阻塞说明</dt>
            <dd>{activeSpec.blocked_reason}</dd>
          </div>
        ) : null}
      </dl>

      <section aria-label="规格条款与签核矩阵">
        <h3 className="section-title">条款签核清单</h3>
        <div className="table-wrap">
          <table className="data-table">
            <thead>
              <tr>
                <th>条款编号</th>
                <th>负责人</th>
                <th>定向评审者</th>
                <th>条款内容</th>
                <th>关联验收项</th>
              </tr>
            </thead>
            <tbody>
              {activeSpec.clauses.map((clause) => (
                <tr key={clause.clause_id}>
                  <td className="measured">{clause.clause_id}</td>
                  <td className="measured-xs">{clause.owner_instance_id}</td>
                  <td className="measured-xs">
                    {clause.required_reviewers.join(", ") || "无"}
                  </td>
                  <td>
                    <div>{clause.title}</div>
                    <div className="section-subtitle">{clause.details}</div>
                  </td>
                  <td className="measured-xs">
                    {clause.related_criteria_ids.join(", ") || "无"}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </section>

      {reviews.length > 0 ? (
        <section aria-label="成员评审意见">
          <h3 className="section-title">本版定向评审记录</h3>
          <div className="table-wrap">
            <table className="data-table">
              <thead>
                <tr>
                  <th>评审者</th>
                  <th>条款</th>
                  <th>结论</th>
                  <th>依据或冲突点</th>
                  <th>解除条件</th>
                </tr>
              </thead>
              <tbody>
                {reviews.flatMap((review) =>
                  review.clause_feedbacks.map((fb, idx) => (
                    <tr
                      key={`${review.reviewer_instance_id}-${fb.clause_id}-${idx}`}
                      className={
                        fb.decision === "approve" ? "row--plus" : "row--minus"
                      }
                    >
                      <td>
                        <div className="measured-xs">
                          {review.reviewer_instance_id}
                        </div>
                        <div className="section-subtitle">{review.role_id}</div>
                      </td>
                      <td className="measured-xs">{fb.clause_id}</td>
                      <td>
                        <span
                          className={
                            fb.decision === "approve"
                              ? "chip chip--ok"
                              : "chip chip--bad"
                          }
                        >
                          {fb.decision === "approve" ? "同意签核" : "提出异议"}
                        </span>
                      </td>
                      <td>
                        <div>{fb.basis_or_conflict}</div>
                        {fb.consequence ? (
                          <div className="section-subtitle">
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
        </section>
      ) : null}

      {activeSpec.contracts.length > 0 ? (
        <section aria-label="跨角色接口契约">
          <h3 className="section-title">跨角色接口契约与双样例</h3>
          {activeSpec.contracts.map((contract) => {
            const normalExamples = contract.examples.filter(
              (item) => item.kind === "normal"
            );
            const errorExamples = contract.examples.filter(
              (item) => item.kind === "error"
            );
            return (
              <div key={contract.contract_id} className="inspector-well">
                <div className="section-bar">
                  <strong className="section-title">
                    {contract.title} ({contract.contract_id})
                  </strong>
                  <span className="measured-xs">
                    提供方 {contract.provider_instance_id} / 消费方{" "}
                    {contract.consumer_instance_ids.join(", ")}
                  </span>
                </div>
                <p className="section-subtitle">{contract.spec_summary}</p>
                <div className="contract-compare">
                  <div className="contract-pane contract-pane--normal">
                    <span className="field-label">正常样例</span>
                    {normalExamples.map((ex, idx) => (
                      <div key={idx}>
                        <div className="section-subtitle">{ex.name}</div>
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
                    {errorExamples.map((ex, idx) => (
                      <div key={idx}>
                        <div className="section-subtitle">{ex.name}</div>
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
        </section>
      ) : null}

      {sharedEntries.length > 0 ? (
        <section aria-label="共享文件唯一写入权">
          <h3 className="section-title">共享文件唯一写入人</h3>
          <div className="table-wrap">
            <table className="data-table">
              <thead>
                <tr>
                  <th>文件路径</th>
                  <th>唯一写入实例</th>
                </tr>
              </thead>
              <tbody>
                {sharedEntries.map(([path, owner]) => (
                  <tr key={path}>
                    <td className="measured-xs">{path}</td>
                    <td className="measured-xs">{owner}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </section>
      ) : null}
    </div>
  );
}
