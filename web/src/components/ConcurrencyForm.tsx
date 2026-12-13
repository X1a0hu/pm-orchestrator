import { useEffect, useState } from "react";
import { RefreshCw, Save } from "lucide-react";
import { getConcurrency, saveConcurrency } from "../api/client";
import type { ConcurrencyResponse, ConcurrencySettings } from "../types/api";

const limits = [
  ["global_limit", "全局"], ["codex", "Codex"],
  ["antigravity", "Antigravity"], ["custom_api", "自定义 API"],
] as const;

interface Props {
  active: boolean;
  saving: boolean;
  setSaving: (value: boolean) => void;
}

export function ConcurrencyForm({active, saving, setSaving}: Props) {
  const [data, setData] = useState<ConcurrencyResponse>();
  const [draft, setDraft] = useState<Partial<ConcurrencySettings>>({});
  const [loadError, setLoadError] = useState("");
  const [saveError, setSaveError] = useState("");
  const [saved, setSaved] = useState(false);
  const [retry, setRetry] = useState(0);

  useEffect(() => {
    if (!active || saving) return;
    const abort = new AbortController();
    let timer: number;
    async function refresh() {
      try {
        const result = await getConcurrency(abort.signal);
        if (abort.signal.aborted) return;
        setData(result);
        setLoadError("");
      } catch (error) {
        if (abort.signal.aborted) return;
        setLoadError(error instanceof Error ? error.message : "读取并发设置失败");
      }
      timer = window.setTimeout(refresh, 4000);
    }
    void refresh();
    return () => {
      abort.abort();
      window.clearTimeout(timer);
    };
  }, [active, saving, retry]);

  function edit(values: Partial<ConcurrencySettings>) {
    setDraft(current => ({...current, ...values}));
    setSaved(false);
    setSaveError("");
  }

  if (!active) return null;
  const alert = loadError && <div className="engine-row">
    <span className="field-helper field-helper--error" role="alert">{loadError}</span>
    <button type="button" className="btn" onClick={() => setRetry(n => n + 1)}>
      <RefreshCw size={14}/>重试</button>
  </div>;
  if (!data) return <div className="dialog-body">{alert || <span role="status">加载中…</span>}</div>;

  const {settings, status} = data;
  // Refresh live counters without replacing values the user is editing.
  const values = {...settings, ...draft};
  const changed = limits.some(([key]) => settings[key] !== values[key]) || settings.adaptive !== values.adaptive;
  const invalid = limits.some(([key]) => !Number.isInteger(values[key]) || values[key] < 1 || values[key] > 32);
  return <form onSubmit={async event => {
    event.preventDefault();
    if (saving || !changed || invalid) return;
    setSaving(true);
    setSaveError("");
    try {
      setData(await saveConcurrency(values));
      setDraft({});
      setSaved(true);
    } catch (err) {
      setSaveError(err instanceof Error ? err.message : "保存并发设置失败");
    } finally {
      setSaving(false);
    }
  }}>
    <div className="dialog-body">
      {alert}
      <div className="engine-row">
        <label className="checkbox-row">
          <input type="checkbox" disabled={saving} checked={values.adaptive}
            onChange={e => edit({adaptive: e.target.checked})}/>自动调节并发
        </label>
        <span className="field-helper">PM 对话预留 {status.reserved_chat}</span>
      </div>
      {status.pressure && <span className="field-helper" role="status">
        {status.pressure === "cpu" ? "CPU" : "内存"}负载高，暂缓派发新任务
      </span>}
      <table className="concurrency-table" aria-label="并发使用情况">
        <thead><tr>
          <th scope="col">范围</th><th scope="col">运行</th><th scope="col">排队</th>
          <th scope="col">生效上限</th><th scope="col">设定上限</th>
        </tr></thead>
        <tbody>{limits.map(([key, label]) => {
          const countKey = key === "global_limit" ? "total" : key;
          return <tr key={key}>
            <th scope="row">{label}</th>
            <td>{status.active[countKey]}</td>
            <td>{status.waiting[countKey]}</td>
            <td>{status.effective[key]}</td>
            <td><input type="number" className="input" aria-label={label + "并发上限"}
              min={1} max={32} required inputMode="numeric" disabled={saving}
              value={Number.isNaN(values[key]) ? "" : values[key]}
              onChange={e => edit({[key]: e.currentTarget.valueAsNumber})}/></td>
          </tr>;
        })}</tbody>
      </table>
      {invalid && <span role="alert" className="field-helper field-helper--error">并发上限必须是 1 至 32 的整数</span>}
      {saveError && <span role="alert" className="field-helper field-helper--error">{saveError}</span>}
    </div>
    <div className="dialog-foot concurrency-foot">
      {saved && <span className="field-helper" role="status">并发设置已保存</span>}
      <button type="submit" className="btn btn--primary" disabled={!changed || invalid || saving}>
        <Save size={14}/>{saving ? "保存中…" : "保存并发设置"}</button>
    </div>
  </form>;
}
