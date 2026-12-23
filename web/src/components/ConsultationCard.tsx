import { AtSign, ChevronDown, MessageCircleReply, PanelRight, UsersRound } from "lucide-react";
import { roleLabel } from "../utils/format";
import { advisorId, advisorStatus, type Round } from "../utils/consultation";
import { BotAvatar } from "./BotAvatar";

export function ConsultationCard({round, onInvite, onExpand, onInspect}: {
  round: Round; onInvite?: (ids: string[]) => void; onExpand: () => void; onInspect?: (id: string) => void;
}) {
  const ids = round.members.map(m => m.role);
  const answered = round.members.filter(m => m.state === "replied").length;
  const underway = round.members.some(m => m.state === "waiting" || m.state === "asking");
  const heading = round.requested ? "点名咨询" : "PM 发起咨询";
  return <section className="consultation-card" aria-label={heading}>
    <header>
      <UsersRound size={15} aria-hidden/><strong>{heading}</strong>
      <span role={underway ? "status" : undefined} aria-atomic="true">{answered}/{ids.length} 已回复</span>
      {!underway && onInvite && <button type="button" onClick={() => onInvite(ids)}
        title="将这些成员加入下一条消息，不会直接发送"><AtSign size={13} aria-hidden/>再次点名</button>}
    </header>
    {round.members.map(member => {
      const {role, state, question, answer} = member;
      const name = roleLabel(role);
      const pending = state === "waiting" || state === "asking";
      return <details key={role} className="consultation-member" data-state={state}>
        <summary onClick={event => { if (!event.currentTarget.closest("details")?.open) onExpand(); }}>
          <BotAvatar roleId={role} size={30} mood={pending ? "working" : state === "replied" ? "ok" : "alert"}/>
          <span className="consultation-member-info">
            <span><strong>{name}</strong><small title={"本轮配置 · " + member.model}>{member.model}</small></span>
            {answer && <span className="consultation-preview">{answer}</span>}
          </span>
          <span className="consultation-status">{advisorStatus[state]}</span>
          <ChevronDown size={14} aria-hidden/>
        </summary>
        <div className="consultation-excerpt">
          <small>本轮配置 · {member.model}</small>
          {!round.requested && question && <p><strong>PM 提问</strong>{question}</p>}
          <p>{answer ?? (pending ? "正在等待建议…" : "本轮咨询已中断。")}</p>
          <div className="consultation-actions">
            {!underway && onInvite && <button type="button" onClick={() => onInvite([role])}>
              <MessageCircleReply size={14} aria-hidden/>追问{name}
            </button>}
            {onInspect && <button type="button" aria-label={name + "的咨询记录"} onClick={() => onInspect(advisorId(role))}>
              <PanelRight size={14} aria-hidden/>咨询记录
            </button>}
          </div>
        </div>
      </details>;
    })}
  </section>;
}
