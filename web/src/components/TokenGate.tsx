import { useState, type FormEvent } from "react";
import { ApiError, loginWithToken } from "../api/client";
import type { AuthStatusResponse } from "../types/api";
import { ArrowRight, Eye, EyeOff, KeyRound, Moon, Sun } from "lucide-react";
import { TeamPortrait } from "./BotAvatar";

interface TokenGateProps {
  skin: "midnight" | "daylight";
  initialError: string;
  onLogin: (status: AuthStatusResponse) => void;
  onToggleSkin: () => void;
}

export function TokenGate({ initialError, onLogin, onToggleSkin, skin }: TokenGateProps) {
  const [visible, setVisible] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(initialError);

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (busy) return;
    const token = String(new FormData(event.currentTarget).get("password") ?? "");
    setBusy(true);
    setError("");
    try {
      onLogin(await loginWithToken(token));
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "登录失败，请检查网络后重试");
    } finally {
      setBusy(false);
    }
  }

  return (
    <main className="token-page">
      <header className="gate-top">
        <img src="/icon.svg?v=306ff00b7d" width="23" height="23" alt="" />
        PM Orchestrator
        <button type="button" className="icon-btn" title="切换主题" aria-label="切换主题" onClick={onToggleSkin}>
          {skin === "midnight" ? <Sun size={18}/> : <Moon size={18}/>}
        </button>
      </header>
      <form className="token-card" method="post" onSubmit={submit}>
        <TeamPortrait/>
        <h1>欢迎回来</h1>
        <p>输入访问令牌，进入你的协作工作台</p>
        <input type="text" name="username" aria-label="工作台账户" defaultValue="pm-orchestrator" autoComplete="username"
          className="visually-hidden" tabIndex={-1} readOnly />
        <label className="visually-hidden" htmlFor="access-token">访问 Token</label>
        <div className="token-field">
          <KeyRound size={17} aria-hidden/>
          <input id="access-token" type={visible ? "text" : "password"} name="password"
            autoComplete="current-password" autoCapitalize="none" spellCheck={false}
            required placeholder="访问令牌 (Token)" aria-invalid={!!error} onInput={() => setError("")} />
          <button type="button" aria-label={visible ? "隐藏令牌" : "显示令牌"} onClick={() => setVisible(!visible)}>
            {visible ? <EyeOff size={17}/> : <Eye size={17}/>}
          </button>
        </div>
        {error && <div role="alert">{error}</div>}
        <button type="submit" className="btn btn--primary" disabled={busy}>
          {busy ? "正在验证…" : <>进入工作台 <ArrowRight size={16}/></>}
        </button>
      </form>
    </main>
  );
}
