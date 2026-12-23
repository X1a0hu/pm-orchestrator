import { useState } from "react";
import { ChevronRight, X } from "lucide-react";
import type { QueuedTurn } from "../types/api";
import { selectionLabel } from "../utils/consultation";

const modes = {assistant: "智能", chat: "对话", plan: "规划"};

type QueueProps = {
  queue: QueuedTurn[];
  processing: string;
  pausedByError: boolean;
  held: boolean;
  locked: boolean;
  busy: boolean;
  stopping: boolean;
  ready: boolean;
  discussing: boolean;
  onAction: (item: QueuedTurn, action: "send" | "pause" | "cancel") => Promise<void>;
};

export function TurnQueue({queue, processing, pausedByError, held, locked, busy, stopping, ready, discussing, onAction}: QueueProps) {
  const [removing, setRemoving] = useState<string | null>(null);
  return <div className="pending-turns" aria-label="排队消息">
    {queue.map((item, index) => {
      const head = index === 0;
      const label = item.paused || head && pausedByError ? "已暂停" : processing === item.queued_id ? "处理中" :
        head && held ? "等待送达确认" : locked && item.mode !== "chat" ? "等待解除规划限制" : "排队中";
      return <div className="pending-turn" key={item.queued_id}>
        <details>
          <summary><ChevronRight size={13}/><strong>{modes[item.mode]} · {label}</strong>
            <span>{item.consultants && selectionLabel(item.consultants) + " · "}{item.text}</span></summary>
          {item.consultants && <p>{selectionLabel(item.consultants)}</p>}
          <p>{item.text}</p>
        </details>
        {removing === item.queued_id ? <>
          <button type="button" className="btn" onClick={() => setRemoving(null)}>保留</button>
          <button type="button" className="btn btn--danger" disabled={busy} onClick={() => {
            setRemoving(null);
            void onAction(item, "cancel");
          }}>确认移除</button>
        </> : <>
          {head && !item.paused && <button type="button" className="btn" disabled={busy || stopping}
            onClick={() => void onAction(item, "pause")}>暂停排队</button>}
          {head && (item.paused || held && !discussing && !busy) && <button type="button" className="btn" disabled={!ready}
            onClick={() => void onAction(item, "send")}>{item.paused ? "继续发送" : "重试发送"}</button>}
          <button type="button" className="icon-btn" aria-label="取消排队" disabled={busy}
            onClick={() => setRemoving(item.queued_id)}><X size={15}/></button>
        </>}
      </div>;
    })}
  </div>;
}
