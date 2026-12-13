import type { ProjectDetailResponse, RoleAssignment } from "../types/api";
import { memberLabel, shortHash, statusLabel } from "../utils/format";
import { AgentMessage } from "./AgentMessage";
import { BotAvatar } from "./BotAvatar";

export function MemberThread({ detail, activeBotId, activeMember }: {
  detail: ProjectDetailResponse;
  activeBotId: string;
  activeMember: { roleId: string; fromBrief?: RoleAssignment } | null;
}) {
  return (
    <div className="chat-column">
      <div className="chat-day-stamp">
        成员工作轨迹 · {memberLabel(activeMember?.roleId ?? activeBotId, activeBotId)}
      </div>

      {activeMember?.fromBrief ? (
        <div className="bubble-row bubble-row--bot">
          <div className="bubble-author-row">
            <BotAvatar
              roleId={activeMember.roleId}
              instanceId={activeBotId}
              size={16}
            />
            <span>分工职责</span>
          </div>
          <div className="bubble bubble--bot">
            <AgentMessage text={activeMember.fromBrief.rationale} />
            {activeMember.fromBrief.write_scope.length > 0 ? (
              <div className="mono-xs">
                写入范围：{activeMember.fromBrief.write_scope.join(", ")}
              </div>
            ) : (
              <div className="mono-xs">写入范围：严格只读</div>
            )}
          </div>
        </div>
      ) : null}

      {detail.proposals
        .filter((p) => p.instance_id === activeBotId)
        .map((proposal, idx) => (
          <div key={idx} className="bubble-row bubble-row--bot">
            <div className="bubble-author-row">
              <span>方案草案 · 第 {proposal.round_number} 轮</span>
            </div>
            <div className="bubble bubble--bot">
              <AgentMessage text={proposal.design_summary} />
            </div>
          </div>
        ))}

      {Object.entries(detail.spec_reviews).flatMap(([version, reviews]) =>
        reviews
          .filter((r) => r.reviewer_instance_id === activeBotId)
          .flatMap((r) =>
            r.clause_feedbacks.map((fb, idx) => (
              <div
                key={`${version}-${fb.clause_id}-${idx}`}
                className="bubble-row bubble-row--bot"
              >
                <div className="bubble-author-row">
                  <span>
                    规格 v{version} 签核 · 条款 {fb.clause_id}
                  </span>
                  <span
                    className={
                      fb.decision === "approve"
                        ? "chip chip--ok"
                        : "chip chip--bad"
                    }
                  >
                    {fb.decision === "approve" ? "同意签核" : "提出异议"}
                  </span>
                </div>
                <div className="bubble bubble--bot">
                  <AgentMessage text={fb.basis_or_conflict} />
                  {fb.resolution_condition ? (
                    <div className="ask-card-subtitle">
                      <AgentMessage text={"解除条件：" + fb.resolution_condition} />
                    </div>
                  ) : null}
                </div>
              </div>
            ))
          )
      )}

      {detail.view.work_orders
        .filter((o) => o.instance_id === activeBotId)
        .map((order) => {
          const deliv = [...detail.deliverables]
            .reverse()
            .find((d) => d.order_id === order.order_id);
          return (
            <div key={order.order_id} className="ask-card">
              <div className="ask-card-kicker">
                <span className="mono-xs">{order.order_id}</span>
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
              <h3 className="ask-card-title">{order.goal}</h3>
              {order.blocked_reason ? (
                <p className="ask-card-subtitle">
                  阻断原因：{order.blocked_reason}
                </p>
              ) : null}
              {deliv ? (
                <>
                  <div className="ask-card-subtitle">
                    改动文件：
                    <span className="mono-xs">
                      {deliv.changed_files.join(", ") || "无文件改动（只读）"}
                    </span>
                  </div>
                  {deliv.self_check_commands.map((cmd, i) => (
                    <pre key={i} className="code-block">
                      {`$ ${cmd.command}\n[exit=${cmd.exit_code} env=${cmd.environment}] ${cmd.stdout_excerpt || cmd.stderr_excerpt}`}
                    </pre>
                  ))}
                </>
              ) : null}
            </div>
          );
        })}

      {detail.evidence
        .filter((e) => e.produced_by === activeBotId)
        .map((ev) => (
          <div key={ev.evidence_id} className="ask-card">
            <div className="ask-card-kicker">
              <span className="mono-xs">
                验证证据 · {shortHash(ev.snapshot_hash)}
              </span>
              <span
                className={
                  ev.stale
                    ? "chip"
                    : ev.passed
                    ? "chip chip--ok"
                    : "chip chip--bad"
                }
              >
                {ev.stale ? "旧快照已失效" : ev.passed ? "验证通过" : "验证失败"}
              </span>
            </div>
            <h3 className="ask-card-title">{ev.summary}</h3>
            {ev.expected_vs_actual ? (
              <p className="ask-card-subtitle">{ev.expected_vs_actual}</p>
            ) : null}
          </div>
        ))}
    </div>
  );
}
