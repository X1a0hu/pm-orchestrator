import { useEffect, useState } from "react";
import { RefreshCw, Save } from "lucide-react";
import { getFeatures, saveFeatures } from "../api/client";
import type { FeatureSettings } from "../types/api";

const modules: Array<{
  key: keyof FeatureSettings;
  label: string;
  description: string;
}> = [
  {
    key: "devops_enabled",
    label: "运维角色（DevOps）",
    description: "开启后可分配运维任务。生产操作始终需要审批。",
  },
  {
    key: "qa_enabled",
    label: "测试角色（QA）",
    description: "与工单系统同时开启可派发独立验收。关闭后，重构等需要独立复核的任务无法仅靠开发自测通过。",
  },
  {
    key: "security_enabled",
    label: "安全审查员（Security）",
    description: "关闭后在规划、咨询与派发中屏蔽 security，跳过独立安全与合规审计。",
  },
  {
    key: "docs_enabled",
    label: "文档工程师（Docs）",
    description: "关闭后在规划、咨询与派发中屏蔽 docs，文档更新可由研发直接完成。",
  },
  {
    key: "work_orders_enabled",
    label: "工单系统与多轮返工（Work Orders）",
    description: "关闭后改为轻量执行，停用代码返工循环。PM 仍会在开工前检查权限并自动纠正分工。",
  },
];

interface Props {
  active: boolean;
  saving: boolean;
  setSaving: (value: boolean) => void;
  onSaved?: (settings: FeatureSettings) => void;
}

export function FeaturesForm({ active, saving, setSaving, onSaved }: Props) {
  const [settings, setSettings] = useState<FeatureSettings>();
  const [draft, setDraft] = useState<Partial<FeatureSettings>>({});
  const [loadError, setLoadError] = useState("");
  const [saveError, setSaveError] = useState("");
  const [saved, setSaved] = useState(false);
  const [retry, setRetry] = useState(0);

  useEffect(() => {
    if (!active || saving) return;
    const abort = new AbortController();
    async function load() {
      try {
        const result = await getFeatures(abort.signal);
        if (abort.signal.aborted) return;
        setSettings(result.settings);
        setLoadError("");
      } catch (error) {
        if (abort.signal.aborted) return;
        setLoadError(error instanceof Error ? error.message : "读取模块开关失败");
      }
    }
    void load();
    return () => abort.abort();
  }, [active, saving, retry]);

  function edit(values: Partial<FeatureSettings>) {
    setDraft((current) => ({ ...current, ...values }));
    setSaved(false);
    setSaveError("");
  }

  if (!active) return null;
  const alert = loadError && (
    <div className="engine-row">
      <span className="field-helper field-helper--error" role="alert">{loadError}</span>
      <button type="button" className="btn" onClick={() => setRetry((n) => n + 1)}>
        <RefreshCw size={14} />重试
      </button>
    </div>
  );
  if (!settings) {
    return <div className="dialog-body">{alert || <span role="status">加载中…</span>}</div>;
  }

  const values: FeatureSettings = { ...settings, ...draft };
  const changed = modules.some(({ key }) => settings[key] !== values[key]);

  return (
    <form
      onSubmit={async (event) => {
        event.preventDefault();
        if (saving || !changed) return;
        setSaving(true);
        setSaveError("");
        try {
          const result = await saveFeatures(values);
          setSettings(result.settings);
          setDraft({});
          setSaved(true);
          onSaved?.(result.settings);
        } catch (err) {
          setSaveError(err instanceof Error ? err.message : "保存模块开关失败");
        } finally {
          setSaving(false);
        }
      }}
    >
      <div className="dialog-body">
        {alert}
        <span className="field-helper">
          保留原有全部代码与历史数据，停用模块后可随时在此重新开启恢复。
        </span>
        {values.qa_enabled && !values.work_orders_enabled && <p className="field-helper field-helper--error" role="status">
          测试角色已开启，工单系统已关闭。轻量模式不会派发独立 QA，请同时开启工单系统。
        </p>}
        {values.work_orders_enabled && <p className="field-helper">请为开发与代码审查指定不同模型。身份冲突时系统会暂停复核，保留已有改动。</p>}
        {modules.map(({ key, label, description }) => (
          <div className="field" key={key}>
            <label className="checkbox-row">
              <input
                type="checkbox"
                disabled={saving}
                checked={values[key]}
                onChange={(e) => edit({ [key]: e.target.checked })}
              />
              <strong>{label}</strong>
              <span className={values[key] ? "chip chip--ok" : "chip"}>
                {values[key] ? "已启用" : "已停用"}
              </span>
            </label>
            <span className="field-helper">{description}</span>
          </div>
        ))}
        {saveError && (
          <span role="alert" className="field-helper field-helper--error">
            {saveError}
          </span>
        )}
      </div>
      <div className="dialog-foot concurrency-foot">
        {saved && <span className="field-helper" role="status">模块开关已保存并生效</span>}
        <button type="submit" className="btn btn--primary" disabled={!changed || saving}>
          <Save size={14} />{saving ? "保存中…" : "保存模块设置"}
        </button>
      </div>
    </form>
  );
}
