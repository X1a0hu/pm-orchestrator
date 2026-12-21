import { useState } from "react";

export function EarlierHistory({label, remaining, onEarlier}: {
  label: string; remaining: number; onEarlier: () => Promise<void>;
}) {
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  if (!remaining) return null;

  async function load() {
    setLoading(true);
    setError("");
    try { await onEarlier(); }
    catch (err) { setError(err instanceof Error ? err.message : "历史加载失败，请重试"); }
    finally { setLoading(false); }
  }

  return <div className="chat-day-stamp">
    <button className="btn" type="button" onClick={() => void load()} disabled={loading} aria-busy={loading}>
      {loading ? "加载中…" : label + " · 还有 " + remaining + " 条"}
    </button>
    {error && <div role="alert">{error}</div>}
  </div>;
}
