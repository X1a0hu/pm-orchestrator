import type { ProjectDetailResponse } from "../types/api";
import {
  STEP_LABELS,
  shortHash,
  statusLabel,
  statusTone,
} from "../utils/format";

interface PipelineBarProps {
  detail: ProjectDetailResponse;
}

export function PipelineBar({ detail }: PipelineBarProps) {
  const { view, current_step, running, mode, demo_scenario } = detail;
  const tone = statusTone(view.status);

  return (
    <section
      className="surface-split pipeline-ledger"
      aria-label="五步研发协作进度与验收总账"
    >
      <div className="surface-pane pipeline-summary">
        <div className="pipeline-title-block">
          <div className="pipeline-heading-row">
            <h1 className="project-title">{view.user_request}</h1>
            <span className={`chip chip--${tone}`} role="status">
              {running ? "执行中" : statusLabel(view.status)}
            </span>
            <span className="chip chip--instrument">
              {mode === "demo"
                ? `演示场景 ${demo_scenario ?? ""}`.trim()
                : "真实模型运行"}
            </span>
          </div>

          <div className="project-meta-row">
            <span className="meta-pair">
              <span className="meta-key">项目编号</span>
              <span className="measured">{view.project_id}</span>
            </span>
            <span className="meta-pair">
              <span className="meta-key">规格版本</span>
              <span className="measured">
                {view.current_spec_version > 0
                  ? `v${view.current_spec_version}`
                  : "未定稿"}
              </span>
            </span>
            <span className="meta-pair">
              <span className="meta-key">候选快照</span>
              <span className="measured" title={view.current_snapshot}>
                {shortHash(view.current_snapshot)}
              </span>
            </span>
            <span className="meta-pair">
              <span className="meta-key">当前阶段</span>
              <span className="measured">{current_step}/5</span>
            </span>
          </div>
        </div>

        <div className="accounting-strip" aria-label="代码验收与生产部署分账">
          <div className="accounting-cell">
            <span className="accounting-label">代码验收</span>
            <span
              className={
                view.code_accepted
                  ? "accounting-value accounting-value--ok"
                  : "accounting-value accounting-value--muted"
              }
            >
              {view.code_accepted ? "已通过证据核验" : "尚未验收"}
            </span>
          </div>
          <div className="accounting-cell">
            <span className="accounting-label">生产部署</span>
            <span
              className={
                view.deployed_to_production
                  ? "accounting-value accounting-value--ok"
                  : "accounting-value accounting-value--muted"
              }
            >
              {view.deployed_to_production ? "已确认发布上线" : "未部署生产"}
            </span>
          </div>
        </div>
      </div>

      <ol className="pipeline-steps">
        {STEP_LABELS.map((item) => {
          const isCompleted =
            view.status === "completed" || item.step < current_step;
          const isCurrent =
            view.status !== "completed" && item.step === current_step;
          const needsPerson =
            isCurrent &&
            (view.status === "clarifying" ||
              view.status === "waiting_user" ||
              view.status === "waiting_approval");
          const isBlocked =
            isCurrent &&
            (view.status === "blocked" ||
              view.status === "reconciling_operation");

          const stepClass = isBlocked
            ? "step-cell step-cell--bad"
            : needsPerson
            ? "step-cell step-cell--person"
            : isCurrent
            ? "step-cell step-cell--active"
            : isCompleted
            ? "step-cell step-cell--done"
            : "step-cell";

          return (
            <li
              key={item.step}
              className={stepClass}
              aria-current={isCurrent ? "step" : undefined}
            >
              <div className="step-head">
                <span className="step-name">{item.title}</span>
                <span className="step-index">0{item.step}</span>
              </div>
              <span className="step-desc">{item.detail}</span>
            </li>
          );
        })}
      </ol>
    </section>
  );
}
