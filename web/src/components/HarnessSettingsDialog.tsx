import { useEffect, useRef, useState } from "react";
import { Copy, ExternalLink, LogIn, SlidersHorizontal, ToggleLeft, Waypoints } from "lucide-react";
import { checkEngine, harnessLogin } from "../api/client";
import { engineChoiceLabel } from "../utils/format";
import type { FeatureSettings, HarnessLogin, HarnessesResponse, HarnessStatus, UpdateCustomAPIPayload } from "../types/api";
import { CloseIcon, RefreshIcon } from "./Icons";
import { ConcurrencyForm } from "./ConcurrencyForm";
import { FeaturesForm } from "./FeaturesForm";

export function Readiness({ status }: { status?: HarnessStatus }) {
  if (!status) return <span className="chip">待检测</span>;
  if (!status.available) return <span className="chip">未安装</span>;
  if (!status.authenticated) return <span className="chip chip--warn">
    {status.backend === "custom_api" ? "需配置" : "需登录"}
  </span>;
  return <span className="chip chip--ok">{status.backend === "custom_api" ? "已配置" : "已认证"}</span>;
}

function CapabilityCheck({status, engines}: {status: HarnessStatus; engines: HarnessesResponse}) {
  const [message, setMessage] = useState("");
  const [checking, setChecking] = useState(false);
  const model = (engines.defaults?.default_backend === status.backend && engines.defaults.default_model) || status.default_model || "";
  async function check() {
    setChecking(true);
    try {
      const r = await checkEngine(status.backend, model);
      const label = (v: boolean|null) => v === null ? "未验证" : v ? "正常" : "未通过";
      setMessage([model, r.transport, "连接 " + label(r.connected), "原生读取 " + label(r.read),
        "写入 " + label(r.write), "命令 " + label(r.command), "沙箱 " + label(r.sandbox)].filter(Boolean).join(" · "));
    } catch (err) { setMessage(String(err)); }
    finally { setChecking(false); }
  }
  return <div className="field-helper">
    <button type="button" className="btn" disabled={checking} onClick={check} title="调用所选模型，在临时目录实测">
      {checking ? "检测中…" : "实测能力"}</button> {message}
  </div>;
}

interface Props {
  initialPage?: "engines" | "features";
  engines: HarnessesResponse | null;
  probing: boolean;
  probeError: string;
  onRefresh: () => void;
  onClose: () => void;
  onSave: (payload: UpdateCustomAPIPayload) => Promise<void>;
  onFeaturesChange?: (settings: FeatureSettings) => void;
}

export function HarnessSettingsDialog({
  engines, probing, probeError, onRefresh, onClose, onSave, onFeaturesChange, initialPage = "engines",
}: Props) {
  const ref = useRef<HTMLDialogElement>(null);
  const [saving, setSaving] = useState(false);
  const [page, setPage] = useState<"engines" | "limits" | "features">(initialPage);
  useEffect(() => {
    const dialog = ref.current!;
    dialog.showModal();
    return () => dialog.close();
  }, []);
  return <dialog className="app-dialog" ref={ref} aria-labelledby="engine-title"
    onCancel={e => { e.preventDefault(); if (!saving) onClose(); }}>
    <div className="dialog-head">
      <h2 className="ask-card-title" id="engine-title">引擎与第三方接口配置</h2>
      <button className="icon-btn" aria-label="关闭" disabled={saving} onClick={onClose}><CloseIcon /></button>
    </div>
    <div className="segment-row engine-pages" role="group" aria-label="配置类别">
      <button className="segment-btn" disabled={saving} aria-pressed={page === "engines"} onClick={() => setPage("engines")}>
        <Waypoints size={14}/>引擎与 API</button>
      <button className="segment-btn" disabled={saving} aria-pressed={page === "limits"} onClick={() => setPage("limits")}>
        <SlidersHorizontal size={14}/>并发设置</button>
      <button className="segment-btn" disabled={saving} aria-pressed={page === "features"} onClick={() => setPage("features")}>
        <ToggleLeft size={14}/>模块开关</button>
    </div>
    <div hidden={page !== "engines"}>
    <section className="dialog-body">
      <div className="engine-row">
        <strong className="field-label">本机 Sub-Agent 检测</strong>
        <button className="btn" disabled={probing || saving} onClick={onRefresh}>
          <RefreshIcon size={14} />{probing ? "检测中…" : "刷新检测"}
        </button>
      </div>
      {probeError && <span role="alert" className="field-helper field-helper--error">{probeError}</span>}
      {engines?.harnesses.filter(h => h.backend !== "custom_api").map(h =>
        <div className="field" key={h.backend}>
          <EngineLogin status={h} enabled={engines.web_login_enabled && !!h.binary_path}
            onRefresh={onRefresh} />
          <span className="field-helper engine-path">
            {[h.binary_path && (h.backend === "codex" ? "App Server / 备用 exec" : "ACP / 备用 Headless"),
              h.version, h.binary_path, !h.binary_path && h.available && "Python SDK",
              !h.available && h.backend === "codex" ? "npm install -g @openai/codex，然后执行 codex login" : h.detail]
              .filter(Boolean).join(" · ")}
          </span>
          {h.authenticated && <CapabilityCheck status={h} engines={engines}/>}
        </div>)}
    </section>
    {engines && <APIForm data={engines} key={JSON.stringify(engines.custom_api)} {...{onSave, saving, setSaving, probing}} />}
    </div>
    <ConcurrencyForm active={page === "limits"} saving={saving} setSaving={setSaving}/>
    <FeaturesForm active={page === "features"} saving={saving} setSaving={setSaving} onSaved={onFeaturesChange}/>
  </dialog>;
}

function EngineLogin({ status, enabled, onRefresh }: {
  status: HarnessStatus; enabled: boolean; onRefresh: () => void;
}) {
  const { backend } = status;
  const [flow, setFlow] = useState<HarnessLogin | null>(null);
  const [starting, setStarting] = useState(false);
  const [submitted, setSubmitted] = useState(false);
  const [code, setCode] = useState("");
  const [error, setError] = useState("");
  const [message, setMessage] = useState("");
  const active = useRef<string | undefined>(undefined);
  const generation = useRef(0);

  function cancel() {
    generation.current++;
    const id = active.current;
    active.current = undefined;
    if (id) void harnessLogin(backend, "cancel", id).catch(() => {});
  }
  useEffect(() => {
    window.addEventListener("pagehide", cancel);
    return () => {
      window.removeEventListener("pagehide", cancel);
      cancel();
    };
  }, [backend]);

  function finish() {
    cancel();
    setMessage("");
    setCode("");
    setFlow(null);
    setSubmitted(false);
    setError("");
  }

  async function start() {
    const version = ++generation.current;
    setStarting(true);
    setError("");
    setMessage("");
    const tab = window.open("about:blank", "_blank");
    if (tab) tab.opener = null;
    try {
      const next = await harnessLogin(backend, "start");
      if (!next.flow_id || !next.url) throw new Error("未获取到授权地址");
      if (version !== generation.current) {
        tab?.close();
        await harnessLogin(backend, "cancel", next.flow_id);
        return;
      }
      active.current = next.flow_id;
      setFlow(next);
      if (tab && !tab.closed) tab.location.replace(next.url);
    } catch (err) {
      tab?.close();
      if (version === generation.current) setError(err instanceof Error ? err.message : "无法发起登录");
    } finally {
      if (version === generation.current) setStarting(false);
    }
  }

  useEffect(() => {
    const id = flow?.flow_id;
    if (!id) return;
    let timer: number;
    async function check() {
      try {
        const result = await harnessLogin(backend, "status", id);
        if (active.current !== id) return;
        if (result.state === "pending") {
          timer = window.setTimeout(check, 2000);
          return;
        }
        finish();
        if (result.state === "success") {
          setMessage("登录成功");
          onRefresh();
        } else setError("授权未完成，请重新登录");
      } catch (err) {
        if (active.current !== id) return;
        finish();
        setError(err instanceof Error ? err.message : "检测登录状态失败");
      }
    }
    timer = window.setTimeout(check, 1500);
    return () => window.clearTimeout(timer);
  }, [flow, backend]);

  return <>
    <div className="engine-row">
      <strong>{engineChoiceLabel(backend, status.display_name)}</strong><Readiness status={status} />
      {enabled && !flow && <button className="btn engine-login" disabled={starting} onClick={start}
        aria-label={status.display_name + " 网页登录"}>
        <LogIn size={14} />{starting ? "连接中…" : "网页登录"}
      </button>}
    </div>
    {flow && <div className="engine-auth">
      <div className="engine-row">
        <a href={flow.url} target="_blank" rel="noopener noreferrer">
          {backend === "codex" ? "OpenAI 设备授权" : "Google 授权"} <ExternalLink size={14} />
        </a>
        <button className="btn engine-login" onClick={finish}>取消登录</button>
      </div>
      {flow.device_code ? <div className="engine-row">
        <span>设备码</span><code>{flow.device_code}</code>
        <button className="icon-btn" title="复制设备码" aria-label="复制设备码" onClick={async () => {
          try { await navigator.clipboard.writeText(flow.device_code!); setMessage("已复制"); }
          catch { setError("无法复制，请手动选择设备码"); }
        }}><Copy size={15} /></button>
        <span className="field-helper">等待授权…</span>
      </div> : submitted ? <span role="status">正在验证授权码…</span> :
        <form className="engine-row" onSubmit={async event => {
          event.preventDefault();
          setSubmitted(true);
          setError("");
          try {
            await harnessLogin(backend, "submit", flow.flow_id, code.trim());
            setCode("");
          } catch (err) {
            if (active.current !== flow.flow_id) return;
            setSubmitted(false);
            setError(err instanceof Error ? err.message : "验证失败");
          }
        }}>
          <input type="password" autoComplete="off" className="input" required maxLength={4096}
            aria-label="Google 授权码" placeholder="Google 授权码" value={code} onChange={e => setCode(e.target.value)} />
          <button type="submit" className="btn btn--primary" disabled={!code.trim()}>完成登录</button>
        </form>}
    </div>}
    {message && <span className="field-helper" role="status">{message}</span>}
    {error && <span className="field-helper field-helper--error" role="alert">{error}</span>}
  </>;
}

function APIForm({data, onSave, saving, setSaving, probing}: {
  data: HarnessesResponse; onSave: Props["onSave"]; saving: boolean;
  setSaving: (value: boolean) => void; probing: boolean;
}) {
  const view = data.custom_api;
  const [preset, setPreset] = useState(view.configured ? view.preset : "deepseek");
  const [url, setUrl] = useState(view.configured ? view.base_url ?? "" :
    data.presets.find(p => p.id === "deepseek")?.base_url ?? "");
  const [model, setModel] = useState(view.model);
  const [key, setKey] = useState("");
  const [visible, setVisible] = useState(false);
  const [error, setError] = useState("");
  const provider = data.presets.find(p => p.id === preset);
  const canReuse = view.stored_key && view.preset === preset &&
    (view.base_url ?? "").replace(/\/$/, "") === url.trim().replace(/\/$/, "");
  function changeEndpoint(next: string) {
    // A partially entered secret belongs to the address shown when it was typed.
    setKey("");
    setVisible(false);
    setError("");
    setUrl(next);
  }
  return <form onSubmit={async e => {
    e.preventDefault();
    setSaving(true);
    setError("");
    try {
      await onSave({preset, base_url: url.trim() || null, model: model.trim(), api_key: key.trim() || undefined});
    } catch (err) {
      setError(err instanceof Error ? err.message : "保存失败");
    } finally {
      setSaving(false);
    }
  }}>
    <div className="dialog-body api-fields">
      <strong className="field-label">自定义兼容接口配置</strong>
      <div className="segment-row" role="group" aria-label="服务商预设">
        {data.presets.map(p => <button type="button" key={p.id} className="segment-btn"
          aria-pressed={preset === p.id} disabled={saving} onClick={() => {
            if (p.id === preset) return;
            setPreset(p.id); changeEndpoint(p.base_url ?? ""); setModel(p.default_model);
          }}>{p.id === "custom" ? "自定义" : p.display_name.split(" ")[0]}</button>)}
      </div>
      {preset === "gemini" && <span className="field-helper">
        使用 Google AI Studio 的 API Key。保存后，在模型选择里为指定角色选「Gemini · 兼容接口」。其他角色可继续用 Codex 或 Antigravity。
      </span>}
      <label className="field field-label">Base URL
        <input className="input" type="url" value={url} required={preset !== "openai"} readOnly={preset === "gemini"}
          placeholder="https://api.openai.com/v1" onChange={e => changeEndpoint(e.target.value)} />
      </label>
      <label className="field field-label">Model
        <input className="input" required value={model} onChange={e => setModel(e.target.value)} />
      </label>
      {!!provider?.suggested_models?.length && <div className="engine-options" role="group" aria-label="常用模型">
        {provider.suggested_models.map(m => <button key={m} type="button"
          className="segment-btn" aria-pressed={model === m} onClick={() => setModel(m)}>{m}</button>)}
      </div>}
      <div className="field">
        <label className="field-label" htmlFor="api-key">API Key</label>
        <div className="engine-row">
          <input id="api-key" className="input" type={visible ? "text" : "password"} autoComplete="new-password"
            value={key} required={!canReuse} onChange={e => setKey(e.target.value)}
            placeholder={canReuse ? `已保存 ${view.masked_api_key}（留空保持原密钥）` : "输入 API Key"} />
          <button className="btn" type="button" aria-pressed={visible}
            onClick={() => setVisible(!visible)}>{visible ? "隐藏" : "显示"}</button>
        </div>
        {view.configured && !canReuse && <span className="field-helper">
          {view.stored_key ? "服务商或地址已更改，请重新输入密钥。" : "当前使用环境配置，保存到工作台时需要重新输入密钥。"}
          保存后，此服务中使用兼容接口的会话都会改用新配置。
        </span>}
      </div>
      {error && <span className="field-helper field-helper--error" role="alert">{error}</span>}
    </div>
    <div className="dialog-foot">
      <button className="btn btn--primary" disabled={probing || saving}>{saving ? "保存中…" : "保存接口配置"}</button>
    </div>
  </form>;
}
