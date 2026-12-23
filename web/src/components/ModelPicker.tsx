import { useEffect, useLayoutEffect, useRef, useState, useSyncExternalStore } from "react";
import { RefreshCw, RotateCcw, X, Zap } from "lucide-react";
import { getModels, type ModelCatalog } from "../api/client";
import type { HarnessBackend, HarnessesResponse, ProjectHarnessConfig, ReasoningEffort, RoleAssignment, RoleManifest, RoutingTier } from "../types/api";
import { roleTargets, routingTiers, updateModel, updateTier, useWorkspaceRoles, type ModelTuning } from "../utils/modelConfig";
import { engineChoiceLabel, modelLabel, presetEffort, roleLabel, routingTierLabels } from "../utils/format";
import { advisorTargets } from "../utils/consultation";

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

const effortNames: Record<ReasoningEffort, string> = {
  none: "关闭", minimal: "最低", low: "低", medium: "中", high: "高", xhigh: "很高", max: "极高", ultra: "超高",
};
const commonEfforts: Record<HarnessBackend, ReasoningEffort[]> = {
  codex: ["low", "medium", "high", "xhigh"],
  antigravity: ["none", "low", "medium", "high", "xhigh", "max"],
  custom_api: ["none", "minimal", "low", "medium", "high", "xhigh", "max"],
};

interface PickerProps {
  engines: HarnessesResponse | null;
  backend: HarnessBackend;
  label: string;
  value: string;
  onChange: (model: string, tuning: ModelTuning) => void;
  tuning: ModelTuning;
  disabled?: boolean;
  placeholder?: string;
  inheritedModel?: string | null;
}

export function ModelPicker({ engines, backend, label, value, onChange, tuning, disabled, placeholder, inheritedModel }: PickerProps) {
  const [manual, setManual] = useState(false);
  const status = engines?.harnesses.find(h => h.backend === backend);
  const store = engines && !disabled && status?.authenticated ? catalog(engines, backend) : idle;
  const state = useSyncExternalStore(store.subscribe, store.read, idle.read);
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
  const capabilities = (id: string) => data?.options?.[id || fallback || ""];
  const levels = (id: string) => {
    const supported = capabilities(id)?.efforts;
    return supported?.length ? supported : commonEfforts[backend];
  };
  const efforts = levels(value);
  const preset = presetEffort(backend, value || fallback);
  const fast = capabilities(value)?.fast !== false;
  const {effort, service_tier: tier} = tuning;
  function selectModel(id: string) {
    onChange(id, {
      effort: !preset && !presetEffort(backend, id) && effort && levels(id).includes(effort) ? effort : null,
      service_tier: tier === "priority" && capabilities(id)?.fast === false ? "default" : tier,
    });
  }
  return <div className="model-picker">
    <div className="model-picker-row">
    <select className="select" aria-label={label} disabled={disabled}
      aria-busy={!!state?.loading} onPointerDown={store.refresh}
      onKeyDown={e => { if (["Enter", " ", "F4"].includes(e.key) || (e.altKey && e.key === "ArrowDown")) store.refresh(); }}
      value={manual ? ":manual:" : value} onChange={e => {
        const v = e.target.value;
        setManual(v === ":manual:");
        if (v !== ":manual:") selectModel(v);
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
      autoFocus required maxLength={256} value={value} onChange={e => selectModel(e.target.value.trim())} />}
    <div className="model-tuning">
      <label className="field field-label">思考强度
        <select className="select" aria-label={label + "思考强度"} disabled={disabled || !!preset}
          value={preset ?? effort ?? ""} onChange={e => onChange(value, {...tuning, effort: (e.target.value as ReasoningEffort) || null})}>
          {preset ? <option value={preset}>{effortNames[preset]} · {preset}（随模型）</option> : <>
            <option value="">引擎默认{status?.default_effort ? " · " + status.default_effort : ""}</option>
            {effort && !efforts.includes(effort) && <option value={effort} disabled>{effort}（未确认）</option>}
            {efforts.map(id => <option key={id} value={id}>{effortNames[id]} · {id}</option>)}
          </>}
        </select>
        {preset && <span className="field-helper">此模型已包含思考强度。需要调整时，请在模型列表选择其他档位。</span>}
      </label>
      {backend === "codex" && <div className="field">
        <span className="field-label">速度</span>
        <div className="speed-picker" role="group" aria-label={label + "速度"}>
          {([null, "default", "priority"] as const).map(id =>
            <button type="button" key={id ?? "auto"} disabled={disabled || (id === "priority" && !fast)}
              aria-pressed={(tier ?? null) === id} onClick={() => onChange(value, {...tuning, service_tier: id})}
              title={id === "priority" ? fast ? "Fast · 可能增加用量" : "当前模型不支持 Fast" : undefined}>
              {id === "priority" ? <><Zap size={13}/>Fast</> : id === "default" ? "标准" :
                status?.default_service_tier === "priority" ? "默认 · Fast" : "默认"}
            </button>)}
        </div>
      </div>}
    </div>
  </div>;
}

interface DialogProps {
  engines: HarnessesResponse | null;
  config: ProjectHarnessConfig;
  roles: RoleManifest[];
  members?: Pick<RoleAssignment, "role_id" | "instance_id" | "routing_tier">[];
  workspace?: string;
  initialRole: string;
  session: boolean;
  creating?: boolean;
  running: boolean;
  onClose: () => void;
  onSave: (config: ProjectHarnessConfig | null) => Promise<void>;
}

export function ModelDialog({ engines, config, roles, members = [], workspace, initialRole, session, creating, running, onSave, onClose }: DialogProps) {
  const ref = useRef<HTMLDialogElement>(null);
  const [target, setTarget] = useState(initialRole ? "role:" + initialRole : "");
  // Keep the two namespaces separate even for a custom role named “fast”.
  const role = target.startsWith("role:") ? target.slice(5) : "";
  const tier = target.startsWith("tier:") ? target.slice(5) as RoutingTier : null;
  const [edited, setDraft] = useState<ProjectHarnessConfig | null>(null);
  const draft = edited ?? config;
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const available = useWorkspaceRoles(roles, workspace);
  const reserved = new Set(["pm", "review", ...available.roles.map(item => item.id)]);
  const instances = new Map(members.filter(m => m.instance_id !== m.role_id && !reserved.has(m.instance_id))
    .map(m => [m.instance_id, m]));
  const targets = roleTargets(available.roles, draft, initialRole).filter(id => !instances.has(id));
  const advisors = advisorTargets(available.roles, targets);
  const advisor = advisors.has(role) ? role.slice("consult:".length) : "";
  const member = instances.get(role);
  const binding = tier ? draft.tier_bindings?.[tier] : draft.role_bindings[role];
  const fallback = advisor ? draft.role_bindings[advisor] : member && (draft.role_bindings[member.role_id] ??
    (member.routing_tier ? draft.tier_bindings?.[member.routing_tier] : undefined));
  const inherited = tier ? "未启用此档位" : advisor ? "沿用角色 · " + modelLabel(engines, draft, advisor) : member
    ? "沿用角色或任务配置 · " + modelLabel(engines, draft, member.role_id, "", member.routing_tier)
    : role && !["pm", "review"].includes(role) && draft.tier_bindings
      ? "按任务档位或默认模型" : "跟随默认 · " + modelLabel(engines, draft);
  const backend = binding?.backend ?? fallback?.backend ?? draft.default_backend;
  const inheritedModel = fallback ? fallback.model : draft.default_model;
  const model = (target ? binding?.model : draft.default_model) ?? "";
  useLayoutEffect(() => {
    const dialog = ref.current!;
    dialog.showModal();
    return () => dialog.close();
  }, []);

  const selected = binding ?? fallback;
  const tuning = selected ? {effort: selected.effort, service_tier: selected.service_tier}
    : {effort: draft.default_effort, service_tier: draft.default_service_tier};

  function update(engine: HarnessBackend | "", value = "", options: ModelTuning = {}) {
    setDraft(tier ? updateTier(draft, tier, engine, value, options) : updateModel(draft, role, engine, value, options));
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
    onCancel={event => { event.preventDefault(); event.stopPropagation(); if (!busy) onClose(); }}>
    <form onSubmit={event => { event.preventDefault(); void save(draft); }}>
      <div className="dialog-head">
        <strong>{creating ? "仅设置本次新会话" : session ? "当前会话模型" : "新会话默认模型"}</strong>
        <button type="button" className="icon-btn" disabled={busy} onClick={onClose} aria-label="关闭"><X size={16}/></button>
      </div>
      <div className="dialog-body">
        <label className="field field-label">应用范围
          <select className="select" value={target} disabled={!engines} onChange={e => setTarget(e.target.value)}>
            <option value="">默认模型</option>
            <optgroup label="按任务档位">
              {routingTiers.map(id => <option key={id} value={"tier:" + id}>
                {routingTierLabels[id]} · {id}{draft.tier_bindings?.[id] ? " · 已指定" : ""}
              </option>)}
            </optgroup>
            {!!instances.size && <optgroup label="按会话成员">
              {Array.from(instances, ([id, m]) => <option key={id} value={"role:" + id}>
                {id} · {roleLabel(m.role_id)}{draft.role_bindings[id] ? " · 已指定" : ""}
              </option>)}
            </optgroup>}
            <optgroup label="按角色或成员">
              {targets.filter(id => !advisors.has(id)).map(id => <option key={id} value={"role:" + id}>{roleLabel(id)}{draft.role_bindings[id] ? " · 已指定" : ""}</option>)}
            </optgroup>
            {!!advisors.size && <optgroup label="仅用于只读咨询">
              {Array.from(advisors, id => <option key={id} value={"role:" + id}>
                {roleLabel(id)}{draft.role_bindings[id] ? " · 已指定" : ""}
              </option>)}
            </optgroup>}
          </select>
        </label>
        {advisor ? <span className="field-helper">只为{roleLabel(advisor)}的咨询选择模型。可选 Antigravity 接入 Gemini，或在引擎设置中配置 Gemini 兼容接口。执行和终审仍沿用各自的设置。</span>
          : tier ? <span className="field-helper">选择引擎即可启用此档位。PM 可按任务选用已启用的档位，指定成员和角色的设置优先。档位不改变权限或验收要求。</span>
          : <span className="field-helper">完整流程中，QA 和 PM 终审须独立于被审代码的作者。请为开发与审查分别指定模型，使用同一模型的其他引擎仍视为同一作者。</span>}
        {role === "review" && <span className="field-helper">代码终审可单独指定模型，项目经理仍可使用原模型讨论和规划。QA 与作者模型冲突时也可选用此模型。</span>}
        {member && <span className="field-helper">此设置仅用于当前会话中编号为 {role} 的成员，优先于角色和任务档位。更改后请更新待确认的派工预览。</span>}
        {!target && <label className="field field-label">每轮最多咨询
          <select className="select" value={draft.max_consultants ?? 3} disabled={busy || running}
            onChange={e => setDraft({...draft, max_consultants: Number(e.target.value)})}>
            <option value={0}>仅 PM 回答</option>
            {[1, 2, 3].map(n => <option key={n} value={n}>{n} 位成员</option>)}
          </select>
          <span className="field-helper">仅限制讨论和规划时的咨询人数，施工与独立复核照常进行。</span>
        </label>}
        {available.error && <span className="field-helper field-helper--error" role="alert">{available.error}</span>}
        <label className="field field-label">执行引擎
          <select className="select" disabled={running || !engines} value={target && !binding ? "" : backend}
            onChange={e => update(e.target.value as HarnessBackend | "")}>
            {target && <option value="">{inherited}</option>}
            {engines?.harnesses.map(h => <option key={h.backend} value={h.backend}>
              {engineChoiceLabel(h.backend, h.display_name)}{h.authenticated ? "" : h.available ? " · 未就绪" : " · 未安装"}
            </option>)}
          </select>
        </label>
        <div className="field">
          <span className="field-label">模型</span>
          <ModelPicker key={target + ":" + backend} engines={engines}
            backend={backend} label="模型" value={model} disabled={running || !engines || (!!tier && !binding)}
            inheritedModel={target && !binding ? inheritedModel : undefined}
            placeholder={target && !binding ? inherited : undefined}
            tuning={tuning} onChange={(v, options) =>
              update(backend, v || (target && !binding ? inheritedModel || "" : ""), options)} />
        </div>
        {!engines && <span className="field-helper" role="status">正在检测引擎…</span>}
        {running && <span className="field-helper">会话执行中，结束后可更改模型。</span>}
        {error && <span role="alert" className="field-helper field-helper--error">{error}</span>}
      </div>
      <div className="dialog-foot">
        {target ? <button type="button" className="btn" disabled={!binding || busy || running} onClick={() => update("")}>
          <RotateCcw size={14}/>{tier ? "停用档位" : "取消指定"}
        </button> : !session && engines?.defaults ? <button type="button" className="btn" disabled={busy}
          onClick={() => update(draft.default_backend)}>引擎默认</button> : null}
        <button type="button" className="btn" disabled={busy} onClick={onClose}>取消</button>
        <button className="btn btn--primary" disabled={busy || running || !engines}>{busy ? "保存中…" : "保存"}</button>
      </div>
    </form>
  </dialog>;
}
