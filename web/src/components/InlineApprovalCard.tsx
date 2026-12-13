import { useState } from "react";
import type { ApprovalRequest } from "../types/api";
import { formatTime, shortHash } from "../utils/format";
import { CheckIcon, ShieldIcon } from "./Icons";

export function InlineApprovalCard({
  approval,
  disabled,
  onSubmit,
}: {
  approval: ApprovalRequest;
  disabled: boolean;
  onSubmit: (payload: {
    approved: boolean;
    approver: string;
    reason: string;
  }) => Promise<void>;
}) {
  const [approver, setApprover] = useState("release-owner");
  const [reason, setReason] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState("");

  async function decide(approved: boolean) {
    if (!approver.trim()) {
      setError("请填写审批人名称。");
      return;
    }
    setError("");
    setSubmitting(true);
    try {
      await onSubmit({
        approved,
        approver: approver.trim(),
        reason: reason.trim(),
      });
    } catch (err) {
      setError(err instanceof Error ? err.message : "提交审批失败");
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <div className="ask-card" role="group" aria-label="高危操作人工审批卡片">
      <div className="ask-card-kicker">
        <span className="ask-card-kicker-left">
          <ShieldIcon size={15} />
          <span>受控高危操作门控</span>
        </span>
        <span className="chip chip--warn">{approval.target_environment}</span>
      </div>

      <div>
        <h3 className="ask-card-title">{approval.operation}</h3>
        <p className="ask-card-subtitle">
          由 {approval.requested_by} 发起，绑定当前代码快照，批准前不会执行任何生产动作。
        </p>
      </div>

      <dl className="approval-detail-box">
        <div className="approval-kv">
          <dt>绑定制品版本</dt>
          <dd className="mono">{shortHash(approval.artifact_version)}</dd>
        </div>
        <div className="approval-kv">
          <dt>过期时间</dt>
          <dd className="mono-xs">{formatTime(approval.expires_at)}</dd>
        </div>
        <div className="approval-kv">
          <dt>影响说明</dt>
          <dd>{approval.impact}</dd>
        </div>
        <div className="approval-kv">
          <dt>回滚预案</dt>
          <dd>{approval.rollback_plan}</dd>
        </div>
      </dl>

      <div className="approval-inputs">
        <input
          type="text"
          className="input"
          aria-label="审批人"
          placeholder="审批人"
          value={approver}
          onChange={(event) => setApprover(event.target.value)}
          disabled={disabled || submitting}
        />
        <input
          type="text"
          className="input"
          aria-label="审批备注"
          placeholder="审批备注（可选）"
          value={reason}
          onChange={(event) => setReason(event.target.value)}
          disabled={disabled || submitting}
        />
      </div>

      {error ? (
        <span className="field-helper field-helper--error">{error}</span>
      ) : null}

      <div className="card-actions">
        <button
          type="button"
          className="btn btn--danger"
          disabled={disabled || submitting}
          onClick={() => void decide(false)}
        >
          拒绝
        </button>
        <button
          type="button"
          className="btn btn--primary"
          disabled={disabled || submitting}
          onClick={() => void decide(true)}
        >
          <CheckIcon size={14} />
          <span>{submitting ? "正在执行…" : "批准并恢复"}</span>
        </button>
      </div>
    </div>
  );
}
