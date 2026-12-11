import { useEffect, useRef, useState } from "react";
import type { ApprovalRequest, ProjectDetailResponse } from "../types/api";
import {
  formatTime,
  isHumanActor,
  shortHash,
  statusLabel,
} from "../utils/format";
import { AlertIcon, CheckIcon, SendIcon, ShieldIcon } from "./Icons";

interface ChatPanelProps {
  detail: ProjectDetailResponse;
  busy: boolean;
  onAnswer: (answer: string) => Promise<void>;
  onIterate: (feedback: string) => Promise<void>;
  onDecideApproval: (
    approvalId: string,
    payload: { approved: boolean; approver: string; reason: string }
  ) => Promise<void>;
}

function kindLabel(kind: string): string {
  const map: Record<string, string> = {
    request: "需求提交",
    question: "澄清提问",
    answer: "用户回复",
    decision_needed: "等待拍板",
    approval_request: "高危审批",
    approval_decision: "审批结论",
    spec_update: "规格更新",
    review_summary: "终审汇总",
    iteration: "增量反馈",
    status: "进度通知",
    error: "执行异常",
  };
  return map[kind] ?? kind;
}

function ApprovalCard({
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
  const [error, setError] = useState("");
  const [submitting, setSubmitting] = useState(false);

  async function handleAction(approved: boolean) {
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
    <div className="approval-gate" role="region" aria-label="待处理高危审批">
      <div className="approval-gate-title">
        <ShieldIcon />
        <span>高危操作暂停，等待人工审批</span>
      </div>

      <dl className="kv-grid">
        <div className="kv-item">
          <dt>操作命令</dt>
          <dd className="measured">{approval.operation}</dd>
        </div>
        <div className="kv-item">
          <dt>目标环境</dt>
          <dd className="measured">{approval.target_environment}</dd>
        </div>
        <div className="kv-item">
          <dt>绑定制品版本</dt>
          <dd className="measured" title={approval.artifact_version}>
            {shortHash(approval.artifact_version)}
          </dd>
        </div>
        <div className="kv-item">
          <dt>失效时间</dt>
          <dd className="measured-xs">{formatTime(approval.expires_at)}</dd>
        </div>
        <div className="kv-item">
          <dt>变更影响</dt>
          <dd>{approval.impact}</dd>
        </div>
        <div className="kv-item">
          <dt>回滚预案</dt>
          <dd>{approval.rollback_plan}</dd>
        </div>
      </dl>

      <div className="field">
        <label htmlFor={`approver-${approval.approval_id}`} className="field-label">
          审批人
        </label>
        <input
          id={`approver-${approval.approval_id}`}
          type="text"
          className="input"
          value={approver}
          onChange={(event) => setApprover(event.target.value)}
          disabled={disabled || submitting}
          aria-invalid={Boolean(error)}
        />
      </div>

      <div className="field">
        <label htmlFor={`reason-${approval.approval_id}`} className="field-label">
          审批备注（可选）
        </label>
        <input
          id={`reason-${approval.approval_id}`}
          type="text"
          className="input"
          placeholder="核对变更范围与回滚方案后批准"
          value={reason}
          onChange={(event) => setReason(event.target.value)}
          disabled={disabled || submitting}
        />
        <span className={error ? "field-helper field-helper--error" : "field-helper"}>
          {error || "批准将绑定当前快照与操作，过期或快照变更后自动失效。"}
        </span>
      </div>

      <div className="approval-actions">
        <button
          type="button"
          className="btn btn--primary"
          disabled={disabled || submitting}
          onClick={() => handleAction(true)}
        >
          <CheckIcon />
          <span>{submitting ? "提交中" : "批准并恢复执行"}</span>
        </button>
        <button
          type="button"
          className="btn btn--danger"
          disabled={disabled || submitting}
          onClick={() => handleAction(false)}
        >
          <span>拒绝操作</span>
        </button>
      </div>
    </div>
  );
}

export function ChatPanel({
  detail,
  busy,
  onAnswer,
  onIterate,
  onDecideApproval,
}: ChatPanelProps) {
  const [text, setText] = useState("");
  const [formError, setFormError] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const streamRef = useRef<HTMLDivElement | null>(null);

  const status = detail.view.status;
  const canAnswer = status === "clarifying" || status === "waiting_user";
  const canIterate = status === "completed";
  const canCompose = !detail.running && (canAnswer || canIterate);

  useEffect(() => {
    const el = streamRef.current;
    if (el) {
      el.scrollTop = el.scrollHeight;
    }
  }, [detail.messages.length, detail.view.pending_approvals.length]);

  const composerTitle =
    status === "clarifying"
      ? "回复 PM 澄清问题"
      : status === "waiting_user"
      ? "提交方案拍板决策"
      : status === "completed"
      ? "发起后续增量改进"
      : status === "waiting_approval"
      ? "等待高危审批确认"
      : detail.running
      ? "团队协作执行中"
      : `当前状态：${statusLabel(status)}`;

  const composerPlaceholder =
    status === "clarifying"
      ? "例如：普通成员可只读查看权限矩阵，本次同步更新接口文档与 CHANGELOG。"
      : status === "waiting_user"
      ? "例如：空列表统一返回 200 空数组，越权操作统一返回 403。"
      : status === "completed"
      ? "例如：把筛选栏改为顶部横向布局，并补充对应回归测试。"
      : "当前阶段暂不支持直接发送指令。";

  const buttonLabel =
    status === "clarifying"
      ? "提交回答并继续"
      : status === "waiting_user"
      ? "确认拍板并继续"
      : "发起增量迭代";

  async function handleSubmit(event: React.FormEvent) {
    event.preventDefault();
    if (!canCompose || submitting || busy) return;
    if (!text.trim()) {
      setFormError("请输入具体答复或改进指令。");
      return;
    }
    setFormError("");
    setSubmitting(true);
    try {
      if (canAnswer) {
        await onAnswer(text.trim());
      } else if (canIterate) {
        await onIterate(text.trim());
      }
      setText("");
    } catch (err) {
      setFormError(err instanceof Error ? err.message : "发送失败，请重试。");
    } finally {
      setSubmitting(false);
    }
  }

  const awaitingQuestions = detail.awaiting_input?.questions ?? [];

  return (
    <aside className="surface qa-panel" aria-label="PM 交互式问答与审批面板">
      <div className="qa-header">
        <h2 className="section-title">PM 交互式问答</h2>
        <span className="measured-xs">{detail.messages.length} 条记录</span>
      </div>

      <div className="qa-stream" ref={streamRef}>
        {detail.messages.length === 0 ? (
          <p className="section-subtitle">
            尚无交互消息，PM 立项与协商记录会实时显示在这里。
          </p>
        ) : (
          detail.messages.map((msg) => {
            const human = isHumanActor(msg.actor, msg.role);
            const isError = msg.kind === "error";
            const entryClass = isError
              ? "msg-entry msg-entry--error"
              : human
              ? "msg-entry msg-entry--person"
              : "msg-entry msg-entry--instrument";
            const questions = Array.isArray(msg.metadata?.questions)
              ? (msg.metadata.questions as string[])
              : [];

            return (
              <article key={msg.message_id} className={entryClass}>
                <div className="msg-meta">
                  <span className="msg-author">
                    {human ? `${msg.actor}（人工）` : msg.actor}
                  </span>
                  <span className="measured-xs">
                    {kindLabel(msg.kind)} {formatTime(msg.created_at)}
                  </span>
                </div>
                <p className="msg-body">{msg.content}</p>
                {questions.length > 0 ? (
                  <ol className="question-list">
                    {questions.map((q, idx) => (
                      <li key={idx}>{q}</li>
                    ))}
                  </ol>
                ) : null}
              </article>
            );
          })
        )}

        {detail.awaiting_input?.blocked_reason &&
        detail.view.status === "waiting_user" ? (
          <div className="msg-entry msg-entry--person" role="status">
            <div className="msg-meta">
              <span className="msg-author">需要你拍板的冲突</span>
              <AlertIcon />
            </div>
            <p className="msg-body">{detail.awaiting_input.blocked_reason}</p>
          </div>
        ) : null}
      </div>

      {detail.view.pending_approvals.map((approval) => (
        <ApprovalCard
          key={approval.approval_id}
          approval={approval}
          disabled={detail.running || busy}
          onSubmit={(payload) => onDecideApproval(approval.approval_id, payload)}
        />
      ))}

      <form className="qa-composer" onSubmit={handleSubmit}>
        <div className="field">
          <label htmlFor="pm-composer-input" className="field-label">
            {composerTitle}
          </label>
          {awaitingQuestions.length > 0 && canAnswer ? (
            <span className="section-subtitle">
              请直接逐条回复上方 {awaitingQuestions.length} 项待确认问题。
            </span>
          ) : null}
          <textarea
            id="pm-composer-input"
            className="textarea"
            placeholder={composerPlaceholder}
            value={text}
            onChange={(event) => {
              setText(event.target.value);
              if (formError) setFormError("");
            }}
            onKeyDown={(event) => {
              if ((event.ctrlKey || event.metaKey) && event.key === "Enter") {
                event.preventDefault();
                event.currentTarget.form?.requestSubmit();
              }
            }}
            disabled={!canCompose || submitting || busy}
            aria-invalid={Boolean(formError)}
            aria-describedby="pm-composer-helper"
          />
          <span
            id="pm-composer-helper"
            className={
              formError ? "field-helper field-helper--error" : "field-helper"
            }
          >
            {formError ||
              (canAnswer
                ? "提交后主 Agent 会把你的决定写入规格并继续推进后续步骤。"
                : canIterate
                ? "增量反馈仅调度受影响角色，并自动作废旧快照的过期证据。"
                : status === "waiting_approval"
                ? "请先在上方审批卡片中批准或拒绝待决的高危操作。"
                : detail.running
                ? "后台正在执行当前阶段，事件流会自动刷新进度。"
                : "项目当前未处于可输入状态，可新建项目或查看阻断原因。")}
          </span>
        </div>

        <div className="composer-footer">
          <span className="measured-xs">
            状态 {statusLabel(detail.view.status)}
          </span>
          <button
            type="submit"
            className="btn btn--primary"
            disabled={!canCompose || submitting || busy}
          >
            <SendIcon />
            <span>{submitting ? "提交中" : buttonLabel}</span>
          </button>
        </div>
      </form>
    </aside>
  );
}
