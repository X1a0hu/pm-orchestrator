import { useEffect, useRef, useState } from "react";
import { Check, Copy, Info, UserRound } from "lucide-react";
import { formatTime } from "../utils/format";
import { BotAvatar } from "./BotAvatar";

const shortTime = new Intl.DateTimeFormat("zh-CN", {hour: "2-digit", minute: "2-digit", hour12: false});
const day = new Intl.DateTimeFormat("zh-CN", {month: "long", day: "numeric", year: "numeric"});

export function DayStamp({date, previous}: {date: string; previous?: string}) {
  const at = new Date(date);
  if (!Number.isFinite(at.getTime()) || (previous && new Date(previous).toDateString() === at.toDateString())) return null;
  return <time className="chat-day-stamp" dateTime={date}>{day.format(at)}</time>;
}

export function MessageByline({name, roleId, actor, date, text}: {
  name: string; roleId: string; actor: string; date: string; text: string;
}) {
  const [result, setResult] = useState("");
  const timer = useRef<number | undefined>(undefined);
  useEffect(() => () => window.clearTimeout(timer.current), []);
  async function copy() {
    try {
      await navigator.clipboard.writeText(text);
      setResult("已复制");
    } catch { setResult("无法复制，请手动选择文本"); }
    window.clearTimeout(timer.current);
    timer.current = window.setTimeout(() => setResult(""), 2000);
  }
  const at = new Date(date);
  return <div className="bubble-author-row">
    {actor === "system" ? <Info size={17}/> : actor === "user" ? <UserRound size={17} aria-hidden/>
      : <BotAvatar roleId={roleId} instanceId={actor} size={25}/>}
    <strong>{name}</strong>
    <time dateTime={date} title={formatTime(date)}>{Number.isFinite(at.getTime()) && shortTime.format(at)}</time>
    {text && <button type="button" className="icon-btn copy-reply" onClick={copy}
      aria-label="复制回复" title="复制回复">
      {result === "已复制" ? <Check size={14}/> : <Copy size={14}/>}
    </button>}
    {result && <span role="status">{result}</span>}
  </div>;
}
