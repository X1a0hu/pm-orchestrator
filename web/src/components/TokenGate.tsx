import { useState, type FormEvent } from "react";
import { ApiError, loginWithToken } from "../api/client";
import type { AuthStatusResponse } from "../types/api";
import { BotAvatar } from "./BotAvatar";
import { SunMoonIcon } from "./Icons";

interface TokenGateProps {
  initialError: string;
  onLogin: (status: AuthStatusResponse) => void;
  onToggleSkin: () => void;
}

export function TokenGate({ initialError, onLogin, onToggleSkin }: TokenGateProps) {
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
      <form className="token-card" method="post" onSubmit={submit}>
        <header>
          <BotAvatar roleId="pm" size={44} />
          <span className="token-badge">Token Access</span>
          <button type="button" className="icon-btn" title="切换主题" aria-label="切换主题" onClick={onToggleSkin}>
            <SunMoonIcon size={18} />
          </button>
        </header>
        <h1>PM Orchestrator</h1>
        <p>请输入访问 Token 解锁研发协作工作台</p>
        <input type="text" name="username" defaultValue="pm-orchestrator" autoComplete="username"
          className="visually-hidden" tabIndex={-1} readOnly />
        <label htmlFor="access-token">访问 Token</label>
        <div className="token-field">
          <input id="access-token" type={visible ? "text" : "password"} name="password"
            autoComplete="current-password" autoCapitalize="none" spellCheck={false}
            required placeholder="输入 Token" aria-invalid={!!error} onInput={() => setError("")} />
          <button type="button" aria-pressed={visible} onClick={() => setVisible(!visible)}>
            {visible ? "隐藏" : "显示"}
          </button>
        </div>
        {error && <div role="alert">{error}</div>}
        <button type="submit" className="btn btn--primary" disabled={busy}>
          {busy ? "正在验证…" : "进入工作台"}
        </button>
      </form>
    </main>
  );
}
