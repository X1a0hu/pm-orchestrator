import { useEffect, useRef, useState, useSyncExternalStore } from "react";
import { RefreshCw, RotateCcw, X } from "lucide-react";
import { getModels, type ModelCatalog } from "../api/client";
import type { HarnessBackend, HarnessesResponse, ProjectHarnessConfig, RoleManifest } from "../types/api";
import { modelLabel, roleLabel } from "../utils/format";

// Pickers for the same engine share a pending request and update together.
function createCatalog(backend: HarnessBackend) {
  const listeners = new Set<() => void>();
  let state: { data?: ModelCatalog; loading: boolean; failed: boolean } = {loading: false, failed: false};
  function publish(next: typeof state) {
    state = next;
    listeners.forEach(listener => listener());
  }
  return {
    read: () => state,
    subscribe(listener: () => void) {
      listeners.add(listener);
      return () => { listeners.delete(listener); };
    },
    refresh() {
      if (state.loading) return;
      publish({...state, loading: true});
      void getModels(backend).then(
        data => publish({data, loading: false, failed: false}),
        () => publish({...state, loading: false, failed: true}),
      );
    },
  };
}

const catalogs = new WeakMap<HarnessesResponse, Map<HarnessBackend, ReturnType<typeof createCatalog>>>();
const idle = { read: () => null, subscribe: () => () => {}, refresh: () => {} };

function catalog(data: HarnessesResponse, backend: HarnessBackend) {
  let cache = catalogs.get(data);
  if (!cache) {
    cache = new Map();
    catalogs.set(data, cache);
  }
  if (!cache.has(backend)) cache.set(backend, createCatalog(backend));
  return cache.get(backend)!;
}

interface PickerProps {
  engines: HarnessesResponse | null;
  backend: HarnessBackend;
  label: string;
  value: string;
  onChange: (model: string) => void;
  disabled?: boolean;
  placeholder?: string;
  inheritedModel?: string | null;
}

export function ModelPicker({ engines, backend, label, value, onChange, disabled, placeholder, inheritedModel }: PickerProps) {
  const [manual, setManual] = useState(false);
  const status = engines?.harnesses.find(h => h.backend === backend);
  const store = engines && !disabled && status?.authenticated ? catalog(engines, backend) : idle;
  const state = useSyncExternalStore(store.subscribe, store.read);
  useEffect(() => { store.refresh(); }, [store]);
  const data = state?.data;
  const stale = state?.failed || data?.stale;
  const gateway = data?.source === "sub2api";
  const options = new Set(data?.models);
  const fallback = inheritedModel || status?.default_model;
  if (!gateway && status?.default_model) options.add(status.default_model);
  if (!gateway && value) options.add(value);
  const missingValue = gateway && value && !options.has(value);
  const missingDefault = gateway && fallback && !options.has(fallback);
  const unavailable = !manual && !stale && (value ? missingValue : missingDefault);
  const defaultLabel = placeholder || (status?.default_model ? "引擎默认 · " + status.default_model : "引擎默认");
  return <div className="model-picker">
    <div className="model-picker-row">
    <select className="select" aria-label={label} disabled={disabled}
      aria-busy={!!state?.loading} onPointerDown={store.refresh}
      onKeyDown={e => { if (["Enter", " ", "F4"].includes(e.key) || (e.altKey && e.key === "ArrowDown")) store.refresh(); }}
      value={manual ? ":manual:" : value} onChange={e => {
        const v = e.target.value;
        setManual(v === ":manual:");
        if (v !== ":manual:") onChange(v);
      }}>
      <option value="" disabled={!!missingDefault && !stale}>{defaultLabel}{missingDefault && !stale ? "（不可用）" : ""}</option>
      {missingValue && <option value={value} disabled>{value}{stale ? "（待确认）" : "（不可用）"}</option>}
      {state?.loading && !data && <option disabled>正在获取模型…</option>}
      {[...options].map(model => <option key={model} value={model}>{model}</option>)}
      <option value=":manual:">自定义模型 ID…</option>
    </select>
    {state && <button type="button" className="icon-btn" aria-label={label + " · 刷新模型列表"}
      title="刷新模型列表" disabled={state.loading} onClick={store.refresh}>
      <RefreshCw size={15} className={state.loading ? "model-refreshing" : undefined}/>
    </button>}
    </div>
    {stale ? <span className="field-helper model-warning" role="status">
      {data ? "刷新失败，显示上次成功的列表" : "模型列表暂不可用"}
    </span> : unavailable ? <span className="field-helper model-warning" role="alert">
      {value || fallback} 已不可用，请重新选择模型
    </span> : gateway && !options.size ? <span className="field-helper" role="status">上游未提供可用模型</span> : null}
    {manual && !disabled && <input className="input" aria-label={label + " ID"} placeholder="模型 ID"
      autoFocus required maxLength={256} value={value} onChange={e => onChange(e.target.value.trim())} />}
  </div>;
}

interface DialogProps {
  engines: HarnessesResponse | null;
  config: ProjectHarnessConfig;
  roles: RoleManifest[];
  initialRole: string;
  session: boolean;
  running: boolean;
  onClose: () => void;
  onSave: (config: ProjectHarnessConfig | null) => Promise<void>;
}

export function ModelDialog({ engines, config, roles, initialRole, session, running, onSave, onClose }: DialogProps) {
  const ref = useRef<HTMLDialogElement>(null);
  const [target, setTarget] = useState(initialRole);
  const [edited, setDraft] = useState<ProjectHarnessConfig | null>(null);
  const draft = edited ?? config;
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const binding = draft.role_bindings[target];
  const backend = binding?.backend ?? draft.default_backend;
  const model = (target ? binding?.model : draft.default_model) ?? "";
  const targets = new Set([...roles.map(r => r.id), "pm", ...Object.keys(draft.role_bindings)]);
  if (initialRole) targets.add(initialRole);
  useEffect(() => {
    const dialog = ref.current!;
    dialog.showModal();
    return () => dialog.close();
  }, []);

  function update(engine: HarnessBackend | "", value = "") {
    if (!target && engine) {
      setDraft({...draft, default_backend: engine, default_model: value || null});
      return;
    }
    const next = {...draft.role_bindings};
    if (!engine) delete next[target];
    else next[target] = {backend: engine, model: value || null};
    setDraft({...draft, role_bindings: next});
  }
  async function save(next: ProjectHarnessConfig | null) {
    setBusy(true);
    try {
      await onSave(next);
      onClose();
    } catch (err) {
      setError(err instanceof Error ? err.message : "模型保存失败");
      setBusy(false);
    }
  }
  return <dialog ref={ref} className="app-dialog model-dialog" aria-label="模型选择"
    onCancel={event => { event.preventDefault(); if (!busy) onClose(); }}>
    <form onSubmit={event => { event.preventDefault(); void save(draft); }}>
      <div className="dialog-head">
        <strong>{session ? "当前会话模型" : "新会话默认模型"}</strong>
        <button type="button" className="icon-btn" disabled={busy} onClick={onClose} aria-label="关闭"><X size={16}/></button>
      </div>
      <div className="dialog-body">
        <label className="field field-label">应用范围
          <select className="select" value={target} disabled={!engines} onChange={e => setTarget(e.target.value)}>
            <option value="">默认模型</option>
            {[...targets].map(id => <option key={id} value={id}>{roleLabel(id)}{draft.role_bindings[id] ? " · 已指定" : ""}</option>)}
          </select>
        </label>
        <label className="field field-label">执行引擎
          <select className="select" disabled={running || !engines} value={target && !binding ? "" : backend}
            onChange={e => update(e.target.value as HarnessBackend | "")}>
            {target && <option value="">跟随默认 · {modelLabel(engines, draft)}</option>}
            {engines?.harnesses.map(h => <option key={h.backend} value={h.backend}>
              {h.display_name}{h.authenticated ? "" : h.available ? " · 未就绪" : " · 未安装"}
            </option>)}
          </select>
        </label>
        <div className="field">
          <span className="field-label">模型</span>
          <ModelPicker key={target + ":" + backend} engines={engines}
            backend={backend} label="模型" value={model} disabled={running || !engines}
            inheritedModel={target && !binding ? draft.default_model : undefined}
            placeholder={target && !binding ? "跟随默认 · " + modelLabel(engines, draft) : undefined}
            onChange={v => update(target && !binding && !v ? "" : backend, v)} />
        </div>
        {!engines && <span className="field-helper" role="status">正在检测引擎…</span>}
        {running && <span className="field-helper">会话执行中，结束后可更改模型。</span>}
        {error && <span role="alert" className="field-helper field-helper--error">{error}</span>}
      </div>
      <div className="dialog-foot">
        {target ? <button type="button" className="btn" disabled={!binding || busy || running} onClick={() => update("")}>
          <RotateCcw size={14}/>跟随默认
        </button> : !session && engines?.defaults ? <button type="button" className="btn" disabled={busy}
          onClick={() => setDraft({...draft, default_model: null})}>引擎默认</button> : null}
        <button type="button" className="btn" disabled={busy} onClick={onClose}>取消</button>
        <button className="btn btn--primary" disabled={busy || running || !engines}>{busy ? "保存中…" : "保存"}</button>
      </div>
    </form>
  </dialog>;
}
