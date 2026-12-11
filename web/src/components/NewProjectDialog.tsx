import { useEffect, useRef, useState } from "react";
import type { ConfigResponse, CreateProjectPayload } from "../types/api";
import { CloseIcon } from "./Icons";

interface NewProjectDialogProps {
  open: boolean;
  config: ConfigResponse | null;
  onClose: () => void;
  onCreate: (payload: CreateProjectPayload) => Promise<void>;
}

export function NewProjectDialog({
  open,
  config,
  onClose,
  onCreate,
}: NewProjectDialogProps) {
  const dialogRef = useRef<HTMLDialogElement | null>(null);
  const [mode, setMode] = useState<"demo" | "live">("demo");
  const [scenario, setScenario] = useState<string>("full_team");
  const [userRequest, setUserRequest] = useState("");
  const [interactive, setInteractive] = useState(true);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState("");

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
        <h2 className="ask-card-title">新建协作任务</h2>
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
                OpenAI / 第三方兼容 API
              </button>
            </div>
            <span className="field-helper">
              {mode === "demo"
                ? "在隔离目录与真实 SQLite 中体验完整 5 步协作、问答卡片与审批门控。"
                : config?.llm.configured
                ? `当前已连接：${config.llm.model}`
                : "需先在工作区 .env 配置 OPENAI_API_KEY（仅支持 OpenAI 官方与兼容接口）。"}
            </span>
          </div>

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

          <label className="checkbox-row">
            <input
              type="checkbox"
              checked={interactive}
              onChange={(event) => setInteractive(event.target.checked)}
            />
            <span>启用澄清提问暂停（在问答流中弹出选项卡片等待你的回复）</span>
          </label>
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
            {submitting ? "正在启动…" : "启动任务"}
          </button>
        </div>
      </form>
    </dialog>
  );
}
