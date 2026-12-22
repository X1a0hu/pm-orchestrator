import { useState } from "react";
import {
  ArrowRight, BookOpen, Bug, Cable, ChevronDown, FilePenLine, FlaskConical,
  ListChecks, Rocket, UsersRound, type LucideIcon,
} from "lucide-react";
import type { DemoScenarioMeta } from "../types/api";
import type { ComposerMode } from "../utils/delivery";
import { TeamPortrait } from "./BotAvatar";

const prompts = [
  {icon: BookOpen, label: "了解项目", mode: "chat", prompt: "帮我梳理这个项目的主要功能、目录结构和启动方式。"},
  {icon: ListChecks, label: "制定计划", mode: "plan", prompt: "帮我制定一份实现计划，列出需要改动的文件和验收标准。我的需求是"},
  {icon: Bug, label: "排查问题", mode: "chat", prompt: "帮我分析这个问题的可能原因和排查步骤。复现过程如下"},
] as const;

const demoIcons: Record<string, LucideIcon> = {
  button: FilePenLine, contract: Cable, devops: Rocket, full_team: UsersRound,
};

export function ChatWelcome({primaryId, mode, needsSetup, onOpenPrimary}: {
  primaryId?: string; mode: ComposerMode; needsSetup: boolean; onOpenPrimary: () => void;
}) {
  return <div className="chat-intro">
    <TeamPortrait/>
    <h1>{primaryId ? "开始一段新对话" : "今天想一起做什么？"}</h1>
    {primaryId ? <button type="button" className="continue-chat" onClick={onOpenPrimary}>
      继续主会话 <ArrowRight size={15}/>
    </button> : <p>{needsSetup ? "连接引擎开始对话，或先试试离线演练。" :
      mode === "auto" ? "本次将新建独立会话并自动交付。" : "直接发消息即可建立主会话，下次打开工作区时继续聊。"}</p>}
  </div>;
}

export function Starters({scenarios, offline, busy, canFill, onFill, onDemo}: {
  scenarios: DemoScenarioMeta[]; offline: boolean; busy: boolean; canFill: boolean;
  onFill: (text: string, mode: "chat" | "plan") => void; onDemo: (item: DemoScenarioMeta) => void;
}) {
  const [showDemos, setShowDemos] = useState(false);
  return <div className="starters">
    {!offline && <div className="starter-actions" aria-label="快捷提问">
      {prompts.map(({icon: Icon, label, prompt, mode}) => <button type="button" key={label}
        disabled={!canFill} title={canFill ? prompt : "请先清空输入框"} onClick={() => onFill(prompt, mode)}>
        <Icon size={15}/>{label}
      </button>)}
      {!!scenarios.length && <button type="button" aria-expanded={showDemos} onClick={() => setShowDemos(!showDemos)}>
        <FlaskConical size={15}/>离线演练<ChevronDown size={13}/>
      </button>}
    </div>}
    {!!scenarios.length && (offline || showDemos) && <div className="starter-grid" aria-label="快捷离线体验场景">
      {scenarios.map(item => {
        const Icon = demoIcons[item.id] ?? FlaskConical;
        return <button key={item.id} type="button" className="starter-card" disabled={busy}
          onClick={() => onDemo(item)} title={item.request}>
          <Icon size={18}/>
          <span><strong>{item.title}<span className="visually-hidden"> · 离线演练</span></strong>
            <span>{item.description}</span>
          </span>
          <ArrowRight size={15}/>
        </button>;
      })}
    </div>}
  </div>;
}
