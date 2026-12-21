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
    approvalToken?: string;
    reason: string;
  }) => Promise<void>;
}) {
  const [token, setToken] = useState("");
  const [reason, setReason] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState("");

  async function decide(approved: boolean) {
    if (approval.requires_principal && !token.trim()) {
      setError("请输入个人审批令牌。");
      return;
    }
    setError("");
    setSubmitting(true);
    try {
      await onSubmit({
        approved,
        approvalToken: token.trim(),
        reason: reason.trim(),
      });
    } catch (err) {
      setError(err instanceof Error ? err.message : "提交审批失败");
    } finally {
      setToken("");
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
        {approval.requires_principal ? <input
          type="password"
          className="input"
          aria-label="个人审批令牌"
          placeholder="个人审批令牌（仅本次使用）"
          autoComplete="off"
          value={token}
          onChange={(event) => setToken(event.target.value)}
          disabled={disabled || submitting}
        /> : <span className="field-helper">单用户模式，由工作台记录当前操作者。</span>}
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
