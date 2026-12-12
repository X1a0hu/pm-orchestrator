import { useEffect, useRef, useState } from "react";
import { PathFields } from "./WorkspaceDialog";
import type { ChangeIntent, ConfigResponse, CreateProjectPayload } from "../types/api";
import { CloseIcon } from "./Icons";
import { Readiness } from "./HarnessSettingsDialog";
import { ModelPicker } from "./ModelPicker";
import { defaultHarness } from "../utils/format";
import type { HarnessBackend, HarnessesResponse, ProjectHarnessConfig } from "../types/api";

const backends = ["codex", "antigravity", "custom_api"] as const;
const labels = {codex: "Codex", antigravity: "Antigravity", custom_api: "自定义接口"};
const roles = {pm: "项目经理", architect: "架构师", implementer: "开发", ui: "界面设计",
  qa: "测试", security: "安全", devops: "运维", docs: "文档"};

interface NewProjectDialogProps {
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
  engines, onSettings,
  open,
  initialPath,
  initialDemo,
  config,
  onClose,
  onCreate,
}: NewProjectDialogProps) {
  const dialogRef = useRef<HTMLDialogElement | null>(null);
  const [mode, setMode] = useState<"demo" | "live">("demo");
  const [scenario, setScenario] = useState<string>("full_team");
  const [userRequest, setUserRequest] = useState("");
  const [interactive, setInteractive] = useState(true);
  const [workflow, setWorkflow] = useState<"chat" | "plan">("chat");
  const [backend, setBackend] = useState<HarnessBackend>("custom_api");
  const [model, setModel] = useState("");
  const [bindings, setBindings] = useState<ProjectHarnessConfig["role_bindings"]>({});
  const status = (key: HarnessBackend) => engines?.harnesses.find(h => h.backend === key);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState("");

  const [path, setPath] = useState(config?.workspace ?? "");
  const [create, setCreate] = useState(false);
  const [intent, setIntent] = useState<ChangeIntent>("auto");
  const intents = {
    auto: ["自动判断", "根据需求和目录现状判断变更范围。"],
    greenfield: ["从 0 新建", "在目标目录创建新项目和初始结构。"],
    modify: ["存量修改", "在已有代码上修复问题或增加功能。"],
    refactor: ["代码重构", "保留对外行为，对照改动前基线验证重构结果。"],
  };
  useEffect(() => {
    if (open) {
      setPath(initialPath ?? config?.workspace ?? "");
      setCreate(false);
      setIntent("auto");
      setError("");
    }
  }, [open, config?.workspace, initialPath]);
  const initialized = useRef(false);
  useEffect(() => {
    if (!open) initialized.current = false;
    if (open && engines && !initialized.current) {
      initialized.current = true;
      const ready = backends.find(key => engines.harnesses.find(h => h.backend === key)?.authenticated);
      const defaults = defaultHarness(engines);
      setMode(initialDemo || (!initialPath && !ready && !engines?.defaults) ? "demo" : "live");
      setBackend(defaults.default_backend);
      setModel(defaults.default_model ?? "");
      setBindings(defaults.role_bindings);
    }
  }, [open, initialPath, initialDemo, engines]);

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
    } else if (!open && dialog.open) {
      dialog.close();
    }
  }, [open]);

  const activeScenario =
    scenarios.find((item) => item.id === scenario) ?? scenarios[0];

  async function handleSubmit(event: React.FormEvent) {
    event.preventDefault();
    if (mode === "live" && !userRequest.trim()) {
      setError("真实模型模式必须输入需求描述。");
      return;
    }
    setError("");
    setSubmitting(true);
    try {
      await onCreate({
        mode,
        ...(mode === "live" && {
          workflow,
          harness_config: {default_backend: backend, default_model: model.trim() || null, role_bindings: bindings},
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
      className="app-dialog"
      onCancel={(event) => {
        event.preventDefault();
        onClose();
      }}
      onClick={(event) => {
        if (event.target === dialogRef.current) {
          onClose();
        }
      }}
    >
      <div className="dialog-head">
        <h2 className="ask-card-title">新建会话</h2>
        <button
          type="button"
          className="icon-btn"
          aria-label="关闭对话框"
          onClick={onClose}
        >
          <CloseIcon size={15} />
        </button>
      </div>

      <form onSubmit={handleSubmit}>
        <div className="dialog-body">
          <div className="field">
            <span className="field-label">运行模式</span>
            <div className="segment-row" role="group" aria-label="选择运行模式">
              <button
                type="button"
                className="segment-btn"
                aria-pressed={mode === "demo"}
                onClick={() => {
                  setMode("demo");
                  setError("");
                }}
              >
                离线演练（免 Key）
              </button>
              <button
                type="button"
                className="segment-btn"
                aria-pressed={mode === "live"}
                onClick={() => {
                  setMode("live");
                  setError("");
                }}
              >
                真实引擎
              </button>
            </div>
            <span className="field-helper">
              {mode === "demo"
                ? "在隔离目录与真实 SQLite 中体验完整 5 步协作、问答卡片与审批门控。"
                : "只读 · 执行前需确认计划与写入范围"}
            </span>
          </div>

          {open && mode === "live" && <>
            <div className="field">
              <div className="engine-row">
                <span className="field-label">主执行引擎</span>
                <button type="button" className="btn" onClick={onSettings}>配置接口 / 检测本机引擎</button>
              </div>
              <div className="segment-row engine-selector" role="group" aria-label="主执行引擎">
                {backends.map(key => <button key={key} className="segment-btn" type="button"
                  aria-pressed={backend === key} onClick={() => {
                    if (backend !== key) { setBackend(key); setModel(""); setError(""); }
                  }}>
                  {labels[key]}{key === "custom_api" ? " (DeepSeek 等)" : " (本机)"}
                  <Readiness status={status(key)} />
                </button>)}
              </div>
            </div>
            <div className="field">
              <span className="field-label">默认模型</span>
              <ModelPicker engines={engines} key={backend} backend={backend} value={model} label="默认模型" onChange={setModel} />
            </div>
            <details className="role-engines">
              <summary className="field-label">按角色混搭引擎（可选） · {Object.keys(bindings).length} 项覆盖</summary>
              {Object.entries(roles).map(([role, title]) => {
                const binding = bindings[role];
                return <div key={role} className="role-engine">
                  <label htmlFor={`engine-${role}`} className="field-label">{title}</label>
                  <select id={`engine-${role}`} className="select" value={binding?.backend ?? ""}
                    onChange={e => {
                      const next = {...bindings};
                      if (e.target.value) next[role] = {backend: e.target.value as HarnessBackend};
                      else delete next[role];
                      setBindings(next);
                    }}>
                    <option value="">跟随项目默认</option>
                    {backends.map(k => <option key={k} value={k}>{labels[k]}</option>)}
                  </select>
                  <ModelPicker key={binding?.backend ?? "inherit"} label={title + "模型"} engines={engines}
                    disabled={!binding} backend={binding?.backend ?? backend}
                    placeholder={binding ? undefined : "跟随项目默认"}
                    value={binding?.model ?? ""} onChange={v => setBindings({...bindings,
                      [role]: {...binding, model: v || null}})} />
                </div>;
              })}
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
            <PathFields {...{ path, setPath, create, setCreate }} />
          </>}

          {mode === "demo" ? (
            <div className="field">
              <label htmlFor="demo-scenario-select" className="field-label">
                演示场景
              </label>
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
                {activeScenario?.description ?? ""}
              </span>
            </div>
          ) : null}

          <div className="field">
            <label htmlFor="new-project-request" className="field-label">
              {mode === "demo" ? "需求描述（留空采用默认）" : "简短需求描述"}
            </label>
            <textarea
              id="new-project-request"
              className="textarea"
              placeholder={
                mode === "demo"
                  ? activeScenario?.request
                  : "例如：给列表页增加按标签筛选的接口、前端页面与回归测试"
              }
              value={userRequest}
              onChange={(event) => {
                setUserRequest(event.target.value);
                if (error) setError("");
              }}
              aria-required={mode === "live"}
            />
            <span
              className={
                error ? "field-helper field-helper--error" : "field-helper"
              }
            >
              {error || "主 Agent 会按交付物与风险精准选角，不拉无关成员。"}
            </span>
          </div>

          {mode === "demo" ? <label className="checkbox-row">
            <input
              type="checkbox"
              checked={interactive}
              onChange={(event) => setInteractive(event.target.checked)}
            />
            <span>启用澄清提问</span>
          </label> : <div className="dialog-modes">
            <button type="button" aria-pressed={workflow === "chat"} onClick={() => setWorkflow("chat")}>对话</button>
            <button type="button" aria-pressed={workflow === "plan"} onClick={() => setWorkflow("plan")}>规划</button>
          </div>}
        </div>

        <div className="dialog-foot">
          <button type="button" className="btn" onClick={onClose}>
            取消
          </button>
          <button
            type="submit"
            className="btn btn--primary"
            disabled={submitting}
          >
            {submitting ? "正在创建…" : mode === "demo" ? "启动演示" : "发送"}
          </button>
        </div>
      </form>
    </dialog>
  );
}
