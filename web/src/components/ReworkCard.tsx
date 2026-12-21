import { useState } from "react";
import { RotateCcw } from "lucide-react";
import type { ExtraRework, ProjectDetailResponse } from "../types/api";
import { memberLabel } from "../utils/format";

export type GrantRework = (grant: ExtraRework) => Promise<void>;

export function ReworkCard({detail, onGrant, disabled}: {
  detail: ProjectDetailResponse;
  onGrant: GrantRework;
  disabled?: boolean;
}) {
  const ids = detail.extra_rework_order_ids;
  const review = detail.view.latest_review;
  if (!ids?.length || !review || detail.running || detail.view.status !== "blocked" ||
      detail.candidate_changed || detail.view.pending_approvals.length || review.snapshot_hash !== detail.view.current_snapshot) return null;
  const orders = detail.view.work_orders.filter(o => ids.includes(o.order_id));
  if (orders.length !== ids.length) return null;
  return <details className="rework-card" key={review.review_id}>
    <summary><RotateCcw size={16} />追加返工<span>{orders.length} 张工单可恢复</span></summary>
    <GrantForm key={review.review_id} detail={detail} disabled={disabled} onGrant={onGrant} />
  </details>;
}

function GrantForm({detail, onGrant, disabled}: Parameters<typeof ReworkCard>[0]) {
  const ids = detail.extra_rework_order_ids!;
  const review = detail.view.latest_review!;
  const [selected, setSelected] = useState(ids);
  const [attempts, setAttempts] = useState(1);
  const [note, setNote] = useState("");
  const [sending, setSending] = useState(false);
  const [error, setError] = useState("");
  const together = review.verdict === "blocked" || ids.length === 1;
  async function submit() {
    if (disabled || sending || !selected.length) return;
    setSending(true);
    setError("");
    try {
      await onGrant({review_id: review.review_id, snapshot_hash: review.snapshot_hash,
        order_ids: selected, attempts, note: note.trim() || undefined});
    } catch (err) {
      setError(err instanceof Error ? err.message : "追加失败，请刷新后重试");
    } finally { setSending(false); }
  }
  return <div className="rework-content">
    {detail.view.work_orders.filter(o => ids.includes(o.order_id)).map(o => (
      <div key={o.order_id}>
        <label className="rework-row">
          <input type="checkbox" checked={selected.includes(o.order_id)} disabled={together || sending}
            onChange={e => setSelected(e.target.checked ? [...selected, o.order_id] : selected.filter(id => id !== o.order_id))} />
          <strong>{memberLabel(o.role_id, o.instance_id)}</strong>
          <span>{o.rework_count >= o.max_reworks ? "已达上限" : "连续两轮无进展"} · {o.rework_count}/{o.max_reworks}</span>
        </label>
        <p>{review.rework_instructions.find(i => i.order_id === o.order_id)?.reason}</p>
      </div>
    ))}
    {together && ids.length > 1 && <p>本次 QA 复验需要同时修复以上依赖。</p>}
    <label className="rework-row">本次每单最多再修
      <select className="select" value={attempts} onChange={e => setAttempts(Number(e.target.value))} disabled={sending}>
        {[1,2,3,4,5].map(n => <option value={n} key={n}>{n} 次</option>)}
      </select>
    </label>
    <textarea className="textarea" rows={2} maxLength={1200} disabled={sending} value={note}
      placeholder="可选，补充复现步骤或测试现象" aria-label="补充复现信息" onChange={e => setNote(e.target.value)} />
    <p>沿用已确认的文件范围，重新调用模型修复和复验。连续两次无进展会提前暂停。</p>
    {error && <p role="alert">{error}</p>}
    <button type="button" className="btn btn--primary" disabled={disabled || sending || !selected.length}
      onClick={() => void submit()}>{sending ? "正在恢复…" : "确认追加并复验"}</button>
  </div>;
}
