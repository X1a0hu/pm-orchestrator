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
      title: "全角色交互演练",
      request: "重构用户权限设置页并补齐接口契约、安全审查与使用文档。",
      description:
        "包含 PM 澄清问答暂停、architect/ui/implementer/security/qa/docs 协同与证据审校。",
      supports_interactive: true,
    },
    {
      id: "devops",
      title: "中途补拉 DevOps 与生产审批",
      request: "完成前后端功能，验证候选版本并受控发布。",
      description: "演示施工中途求助 DevOps，并在生产发布前停住等待人工审批。",
      supports_interactive: false,
    },
    {
      id: "contract",
      title: "跨前后端接口契约协商",
      request: "统一前后端列表接口，约定空列表与错误的返回值。",
      description: "演示第 3 步方案评审提前拦下 404/200 语义冲突。",
      supports_interactive: false,
    },
    {
      id: "button",
      title: "极简文案修改（防过度选角）",
      request: "把普通按钮文案从“提交”改成“保存”。",
      description: "演示只派 1 名实现成员，不拉无关角色开会。",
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
      setError("真实模型模式必须输入项目需求描述。");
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
      setError(err instanceof Error ? err.message : "创建项目失败");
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
        <h2 className="section-title">启动新的五步协作项目</h2>
        <button
          type="button"
          className="btn btn--icon"
          aria-label="关闭对话框"
          onClick={onClose}
        >
          <CloseIcon />
        </button>
      </div>

      <form onSubmit={handleSubmit}>
        <div className="dialog-body">
          <div className="field">
            <span className="field-label">运行模式</span>
            <div className="mode-toggle" role="group" aria-label="运行模式">
              <button
                type="button"
                className="mode-option"
                aria-pressed={mode === "demo"}
                onClick={() => {
                  setMode("demo");
                  setError("");
                }}
              >
                离线演示（免 Key）
              </button>
              <button
                type="button"
                className="mode-option"
                aria-pressed={mode === "live"}
                onClick={() => {
                  setMode("live");
                  setError("");
                }}
              >
                OpenAI / 兼容 API
              </button>
            </div>
            <span className="field-helper">
              {mode === "demo"
                ? "在隔离目录与真实 SQLite 中体验澄清问答、契约冲突拦截与审批门控。"
                : config?.llm.configured
                ? `已检测工作区配置：${config.llm.model}`
                : "需在工作区 .env 配置 OPENAI_API_KEY（仅支持 OpenAI 官方与第三方兼容接口）。"}
            </span>
          </div>

          {mode === "demo" ? (
            <div className="field">
              <label htmlFor="demo-scenario-select" className="field-label">
                选择演示场景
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
              {mode === "demo"
                ? "需求描述（留空使用场景默认需求）"
                : "简短需求描述（必填）"}
            </label>
            <textarea
              id="new-project-request"
              className="textarea"
              placeholder={
                mode === "demo"
                  ? activeScenario?.request
                  : "例如：给列表页增加按标签筛选的后端接口、前端界面与回归测试"
              }
              value={userRequest}
              onChange={(event) => {
                setUserRequest(event.target.value);
                if (error) setError("");
              }}
              aria-required={mode === "live"}
              aria-invalid={Boolean(error)}
              aria-describedby="new-project-helper"
            />
            <span
              id="new-project-helper"
              className={
                error ? "field-helper field-helper--error" : "field-helper"
              }
            >
              {error ||
                (mode === "live" && !config?.llm.configured
                  ? "当前未检测到 OPENAI_API_KEY，提交后会返回配置提示。"
                  : "主 Agent 会按交付物与风险信号自动选角，不拉无关成员。")}
            </span>
          </div>

          <label className="checkbox-row">
            <input
              type="checkbox"
              checked={interactive}
              onChange={(event) => setInteractive(event.target.checked)}
            />
            <span>
              启用交互式澄清（当主 Agent 发现待确认问题时暂停在问答台等你回复）
            </span>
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
            {submitting ? "正在启动" : "启动项目"}
          </button>
        </div>
      </form>
    </dialog>
  );
}
