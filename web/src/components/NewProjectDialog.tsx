import { useEffect, useRef, useState } from "react";
import { PathFields } from "./WorkspaceDialog";
import type {
  ChangeIntent, ConfigResponse, CreateProjectPayload, HarnessBackend, HarnessesResponse, ProjectHarnessConfig,
  RoleHarnessBinding, RoleManifest,
} from "../types/api";
import { CloseIcon } from "./Icons";
import { Readiness } from "./HarnessSettingsDialog";
import { ModelDialog, ModelPicker } from "./ModelPicker";
import { useConsultation } from "./ConsultantPicker";
import { advisorTargets } from "../utils/consultation";
import { roleTargets, routingTiers, updateModel, updateTier, useWorkspaceRoles, type ModelTuning } from "../utils/modelConfig";
import { defaultHarness, engineChoiceLabel, modelLabel, roleLabel, routingTierLabels } from "../utils/format";
import { automaticHint, creationOptions, deliveryHint, type ComposerMode } from "../utils/delivery";

const backends = ["codex", "antigravity", "custom_api"] as const;

const intents = {
  auto: ["自动判断", "根据需求和目录现状判断变更范围。"],
  greenfield: ["从 0 新建", "在目标目录创建新项目和初始结构。"],
  modify: ["存量修改", "在已有代码上修复问题或增加功能。"],
  refactor: ["代码重构", "保留对外行为，对照改动前基线验证重构结果。"],
};

interface NewProjectDialogProps {
  roles: RoleManifest[];
  engines: HarnessesResponse | null;
  onSettings: () => void;
  open: boolean;
  initialPath?: string;
  initialDemo?: boolean;
  config: ConfigResponse | null;
  onClose: () => void;
  onCreate: (payload: CreateProjectPayload) => Promise<void>;
}

export function NewProjectDialog({
  roles = [], engines, onSettings,
  open,
  initialPath,
  initialDemo,
  config,
  onClose,
  onCreate,
}: NewProjectDialogProps) {
  const dialogRef = useRef<HTMLDialogElement | null>(null);
  const requestRef = useRef<HTMLTextAreaElement>(null);
  const [modeChoice, setMode] = useState<"demo" | "live" | null>(null);
  const ready = engines?.harnesses.some(h => h.authenticated);
  const defaultDemo = initialDemo || (!initialPath && !ready && !engines?.defaults);
  const mode = modeChoice ?? (defaultDemo ? "demo" : "live");
  const [scenario, setScenario] = useState<string>("full_team");
  const [userRequest, setUserRequest] = useState("");
  const [interactive, setInteractive] = useState(true);
  const [workflow, setWorkflow] = useState<ComposerMode>("plan");
  const [advanced, setAdvanced] = useState(false);
  const [override, setOverride] = useState<ProjectHarnessConfig | null>(null);
  const [consultationTarget, setConsultationTarget] = useState<string | null>(null);
  const harness = override ?? defaultHarness(engines);
  const {default_backend: backend, role_bindings: bindings} = harness;
  const status = (key: HarnessBackend) => engines?.harnesses.find(h => h.backend === key);
  const roleCount = Object.keys(bindings).length;
  const tiers = Object.values(harness.tier_bindings ?? {});
  const unready = backends.filter(key => key !== backend && !status(key)?.authenticated &&
    [...Object.values(bindings), ...tiers].some(binding => binding.backend === key));
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState("");

  const [path, setPath] = useState(initialPath ?? config?.workspace ?? "");
  const deliveryEnabled = mode === "live" && !!config?.auto_delivery_enabled && path === config.workspace;
  const roleWorkspace = path === config?.workspace ? undefined : path;
  const consultation = useConsultation({roles, engines, config: harness, workspace: roleWorkspace, onSettings: setConsultationTarget,
    disabled: submitting, enabled: open && mode === "live" && workflow !== "auto", input: requestRef,
    text: userRequest, setText: value => { setMode(mode); setUserRequest(value); setError(""); }});
  useEffect(() => {
    if (!deliveryEnabled && workflow === "auto") setWorkflow("plan");
  }, [deliveryEnabled, workflow]);
  const [create, setCreate] = useState(false);
  const [intent, setIntent] = useState<ChangeIntent>("auto");
  useEffect(() => {
    if (open) {
      setPath(initialPath ?? config?.workspace ?? "");
      setCreate(false);
      setIntent("auto");
      setWorkflow("plan");
      setError("");
    }
  }, [open, config?.workspace, initialPath]);
  useEffect(() => {
    if (!open) {
      setMode(null);
      setOverride(null);
      setConsultationTarget(null);
      setAdvanced(false);
      consultation.reset();
    } else if (engines && !modeChoice) {
      // Refreshing credentials must not silently switch an offline draft to live.
      setMode(mode);
    }
  }, [open, engines, modeChoice, mode]);

  const scenarios = config?.demo_scenarios ?? [
    {
      id: "full_team",
      title: "全角色协作",
      request: "重构用户权限设置页并补齐接口契约、安全审查与使用文档。",
      description: "澄清权限需求，协商、实现并独立复核",
      supports_interactive: true,
    },
    {
      id: "devops",
      title: "受控发布",
      request: "完成前后端功能，验证候选版本并受控发布。",
      description: "人工审批后模拟发布候选版本",
      supports_interactive: false,
    },
    {
      id: "contract",
      title: "前后端契约",
      request: "统一前后端列表接口，约定空列表与错误的返回值。",
      description: "协商正常和异常返回样例",
      supports_interactive: false,
    },
    {
      id: "button",
      title: "按钮文案",
      request: "把普通按钮文案从“提交”改成“保存”。",
      description: "单成员交付与自测",
      supports_interactive: false,
    },
  ];

  useEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog) return;
    if (open && !dialog.open) {
      dialog.showModal();
      requestRef.current?.focus();
    } else if (!open && dialog.open) {
      dialog.close();
    }
  }, [open]);

  const activeScenario =
    scenarios.find((item) => item.id === scenario) ?? scenarios[0];

  async function handleSubmit(event: React.FormEvent) {
    event.preventDefault();
    if (submitting || consultation.invalid) return;
    if (mode === "live" && !userRequest.trim()) {
      setError("请填写需求描述。");
      requestRef.current?.focus();
      return;
    }
    setError("");
    setSubmitting(true);
    try {
      await onCreate({
        mode,
        ...(mode === "live" && {
          ...creationOptions(workflow === "auto" && !deliveryEnabled ? "plan" : workflow),
          consultants: consultation.selected,
          harness_config: harness,
          workspace_path: path, create_workspace_if_missing: create, change_intent: intent,
        }),
        demo_scenario: mode === "demo" ? scenario : null,
        user_request:
          mode === "live"
            ? userRequest.trim()
            : userRequest.trim() || activeScenario?.request || "",
        interactive,
        sync: false,
      });
      setUserRequest("");
      onClose();
    } catch (err) {
      setError(err instanceof Error ? err.message : "启动项目失败");
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <dialog
      ref={dialogRef}
      className="app-dialog new-project-dialog"
      aria-labelledby="new-project-title"
      onCancel={(event) => {
        event.preventDefault();
        if (!submitting) onClose();
      }}
      onClick={(event) => {
        if (!submitting && event.target === dialogRef.current) {
          onClose();
        }
      }}
    >
      <div className="dialog-head" inert={submitting}>
        <h2 id="new-project-title" className="ask-card-title">新建会话</h2>
        <div className="dialog-modes" role="group" aria-label="运行模式">
          <button type="button" aria-pressed={mode === "live"}
            onClick={() => { setMode("live"); setError(""); }}>真实引擎</button>
          <button type="button" aria-pressed={mode === "demo"}
            onClick={() => { setMode("demo"); setError(""); }}>离线演练</button>
        </div>
        <button
          type="button"
          className="icon-btn"
          aria-label="关闭对话框"
          onClick={onClose}
        >
          <CloseIcon size={15} />
        </button>
      </div>

      <form onSubmit={handleSubmit} aria-busy={submitting} onKeyDown={event => {
        // A path or model input can otherwise submit the delivery form implicitly.
        if (workflow === "auto" && deliveryEnabled && event.key === "Enter" && event.target instanceof HTMLInputElement &&
          !event.nativeEvent.isComposing) event.preventDefault();
      }}>
        <div className="dialog-body" inert={submitting}>
          {open && mode === "live" && <PathFields workspace={config?.workspace ?? ""} {...{ path, setPath, create, setCreate }} />}
          {mode === "demo" ? (
            <div className="field">
              <div className="engine-row">
                <label htmlFor="demo-scenario-select" className="field-label">演示场景</label>
                {!ready && <button type="button" className="btn" onClick={onSettings}>配置真实引擎</button>}
              </div>
              <select
                id="demo-scenario-select"
                className="select"
                value={scenario}
                onChange={(event) => setScenario(event.target.value)}
              >
                {scenarios.map((item) => (
                  <option key={item.id} value={item.id}>
                    {item.title} ({item.id})
                  </option>
                ))}
              </select>
              <span className="field-helper">
                无需密钥，在隔离目录演练。{activeScenario?.description}
              </span>
            </div>
          ) : null}

          <div className="field">
            <label htmlFor="new-project-request" className="field-label">
              {mode === "demo" ? "需求描述（留空采用默认）" : "需求描述（必填）"}
            </label>
            {consultation.chips}
            {consultation.suggestions}
            <textarea
              ref={requestRef}
              id="new-project-request"
              className="textarea"
              placeholder={
                mode === "demo"
                  ? activeScenario?.request
                  : "例如：做一个能按天安排行程的旅行助手"
              }
              value={userRequest}
              {...consultation.inputProps}
              onKeyDown={consultation.handleKey}
              required={mode === "live"}
              aria-invalid={mode === "live" && !!error && !userRequest.trim()}
              aria-describedby={error ? "new-project-error" : undefined}
            />
          </div>

          {mode === "demo" ? <label className="checkbox-row">
            <input
              type="checkbox"
              checked={interactive}
              onChange={(event) => setInteractive(event.target.checked)}
            />
            <span>启用澄清提问</span>
          </label> : <>
            <div className="engine-options">
              <div className="dialog-modes" role="group" aria-label="会话方式">
                <button type="button" aria-pressed={workflow === "plan"} onClick={() => setWorkflow("plan")}>先规划</button>
                <button type="button" aria-pressed={workflow === "chat"} onClick={() => setWorkflow("chat")}>只对话</button>
                {deliveryEnabled && <button type="button" className="auto-mode"
                  disabled={!!consultation.selected} title={consultation.selected ? "请先恢复 PM 按需邀请" : automaticHint}
                  aria-pressed={workflow === "auto"}
                  onClick={() => setWorkflow("auto")}>自动交付</button>}
              </div>
              {consultation.picker}
              <span className="field-helper">
                {workflow === "chat" ? "只读讨论，随时可以生成计划。" :
                  !deliveryEnabled ? "确认计划后才会修改文件。" : workflow === "auto" ? automaticHint : deliveryHint}
              </span>
            </div>
            <div className="engine-row new-project-engine">
              <div className="engine-options">
                <span>{modelLabel(engines, harness)}</span>
                <Readiness status={status(backend)} />
                {roleCount > 0 && <span>{roleCount} 个角色单独配置</span>}
                {tiers.length > 0 && <span>{tiers.length} 个任务档位</span>}
                {intent !== "auto" && <span>{intents[intent][0]}</span>}
              </div>
              <button type="button" className="btn" onClick={onSettings}>引擎与 API</button>
            </div>
            {unready.length > 0 && <span role="status" className="field-helper field-helper--error">
              部分引擎尚未就绪，请检查{unready.map(key => engineChoiceLabel(key, status(key)?.display_name)).join("、")}。
            </span>}
            <details className="new-project-advanced" open={advanced}
              onToggle={event => setAdvanced(event.currentTarget.open)}>
              <summary className="field-label">高级设置 · 引擎、模型、角色与变更意图</summary>
              {open && advanced && <ProjectOptions engines={engines} harness={harness}
                roles={roles} workspace={roleWorkspace}
                onChange={next => { setOverride(next); setError(""); }} intent={intent} setIntent={setIntent} />}
            </details>
          </>}
          {error && <span id="new-project-error" role="alert" className="field-helper field-helper--error">{error}</span>}
        </div>

        <div className="dialog-foot">
          <button type="button" className="btn" disabled={submitting} onClick={onClose}>
            取消
          </button>
          <button
            type="submit"
            className={workflow === "auto" && deliveryEnabled ? "btn btn--delivery" : "btn btn--primary"}
            disabled={submitting || consultation.invalid}
          >
            {submitting ? "正在创建…" : mode === "demo" ? "启动演示" :
              workflow === "auto" && deliveryEnabled ? "发送并自动交付" : workflow === "chat" ? "发送" : "生成计划"}
          </button>
        </div>
      </form>
      {open && consultationTarget !== null && <ModelDialog engines={engines} config={harness} roles={roles}
        workspace={roleWorkspace} initialRole={consultationTarget} session running={submitting} creating
        onClose={() => setConsultationTarget(null)} onSave={async next => { setOverride(next); setError(""); }}/>}
    </dialog>
  );
}

function ProjectOptions({engines, harness, roles, workspace, onChange, intent, setIntent}: {
  roles: RoleManifest[];
  workspace?: string;
  engines: HarnessesResponse | null;
  harness: ProjectHarnessConfig;
  onChange: (next: ProjectHarnessConfig) => void;
  intent: ChangeIntent;
  setIntent: (next: ChangeIntent) => void;
}) {
  const {default_backend: backend, role_bindings: bindings} = harness;
  const available = useWorkspaceRoles(roles, workspace);
  const targets = roleTargets(available.roles, harness);
  const advisors = advisorTargets(available.roles, targets);
  const label = (key: HarnessBackend) => engineChoiceLabel(key, engines?.harnesses.find(h => h.backend === key)?.display_name);
  const tuning = {effort: harness.default_effort, service_tier: harness.default_service_tier};

  function bindingRow(id: string, title: string, binding: RoleHarnessBinding | undefined, empty: string,
                      update: (key: HarnessBackend | "", model?: string, options?: ModelTuning) => ProjectHarnessConfig) {
    return <div key={id} className="role-engine">
      <label htmlFor={id} className="field-label">{title}</label>
      <select id={id} className="select" value={binding?.backend ?? ""}
        onChange={e => onChange(update(e.target.value as HarnessBackend | ""))}>
        <option value="">{empty}</option>
        {backends.map(k => <option key={k} value={k}>{label(k)}</option>)}
      </select>
      <ModelPicker key={binding?.backend ?? "inherit"} label={title + "模型"} engines={engines}
        disabled={!binding} backend={binding?.backend ?? backend}
        placeholder={binding ? undefined : empty}
        value={binding?.model ?? ""} tuning={binding ? {effort: binding.effort, service_tier: binding.service_tier} : tuning}
        onChange={(v, options) => { if (binding) onChange(update(binding.backend, v, options)); }} />
    </div>;
  }

  return <div className="new-project-options">
    <div className="field">
      <span className="field-label">主执行引擎</span>
      <div className="segment-row engine-selector" role="group" aria-label="主执行引擎">
        {backends.map(key => <button key={key} className="segment-btn" type="button"
          aria-pressed={backend === key} onClick={() => {
            if (backend !== key) {
              onChange(updateModel(harness, "", key));
            }
          }}>
          {label(key)}{key !== "custom_api" && " (本机)"}
          <Readiness status={engines?.harnesses.find(h => h.backend === key)} />
        </button>)}
      </div>
    </div>
    <div className="field">
      <span className="field-label">默认模型</span>
      <ModelPicker engines={engines} key={backend} backend={backend} value={harness.default_model ?? ""} label="默认模型"
        tuning={tuning} onChange={(id, options) => onChange(updateModel(harness, "", backend, id, options))} />
    </div>
    <details className="role-engines">
      <summary className="field-label">按任务选模型（可选） · 已启用 {Object.keys(harness.tier_bindings ?? {}).length} 档</summary>
      <p className="field-helper">让 PM 为简单、常规和复杂任务选择已配置的档位。成员和角色的指定模型优先。</p>
      {routingTiers.map(tier => bindingRow("tier-" + tier, routingTierLabels[tier], harness.tier_bindings?.[tier], "未启用",
        (key, model, options) => updateTier(harness, tier, key, model, options)))}
    </details>
    <details className="role-engines">
      <summary className="field-label">按角色混搭引擎（可选） · {Object.keys(bindings).length} 项覆盖</summary>
      {available.error && <span className="field-helper field-helper--error" role="alert">{available.error}</span>}
      {targets.filter(id => !advisors.has(id)).map(role => bindingRow("engine-" + role, roleLabel(role), bindings[role],
        harness.tier_bindings && !["pm", "review"].includes(role) ? "按档位或默认模型" : "跟随项目默认",
        (key, model, options) => updateModel(harness, role, key, model, options)))}
      {!!advisors.size && <details className="role-engines">
        <summary className="field-label">仅用于只读咨询</summary>
        {Array.from(advisors, id => bindingRow("engine-" + id, roleLabel(id), bindings[id], "沿用角色模型",
          (key, model, options) => updateModel(harness, id, key, model, options)))}
      </details>}
    </details>
    <div className="field">
      <span className="field-label">变更意图</span>
      <div className="segment-row" role="group" aria-label="变更意图">
        {(Object.keys(intents) as ChangeIntent[]).map(key => (
          <button key={key} type="button" className="segment-btn"
            aria-pressed={intent === key} onClick={() => setIntent(key)}>
            {intents[key][0]}
          </button>
        ))}
      </div>
      <span className="field-helper">{intents[intent][1]}</span>
    </div>
  </div>;
}
