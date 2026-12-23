import { useState } from "react";
import { ArrowRight, FileText } from "lucide-react";
import type { DraftPlan, FeatureSettings, ProjectDetailResponse, UnifiedSpec } from "../types/api";
import { statusLabel } from "../utils/format";
import { baselineRecheck, redispatchPlan, verificationResume } from "../utils/progress";
import { AgentMessage } from "./AgentMessage";
import { ReviewBadge, ReviewPage, ReviewText } from "./ReviewPage";
import { SpecRecords } from "./SpecRecords";

interface SpecViewProps {
  detail: ProjectDetailResponse | null;
  onOpenMobileSidebar: () => void;
  features?: FeatureSettings;
  onOpenPm?: () => void;
  onEvidence?: (criterion?: string) => void;
}

const intents = {auto: "自动判断", greenfield: "从 0 新建", modify: "存量修改", refactor: "代码重构"};
const tones = {drafting: "neutral", reviewing: "accent", locked: "success", blocked: "danger"} as const;

// Plan revisions and spec versions are separate sequences, even if the numbers coincide.
export function specSelection(detail: ProjectDetailResponse, selected: number | null) {
  const specs = [...detail.specs].sort((a, b) => b.version - a.version);
  const plan = detail.workflow?.mode === "plan" && detail.view.status === "plan" ? detail.workflow.plan : null;
  const current = detail.view.current_spec_version ?? specs[0]?.version;
  const pinned = specs.find(item => item.version === selected);
  const spec = pinned ?? (plan ? null : specs.find(item => item.version === current) ?? specs[0]);
  return {specs, plan, spec, current, historical: !!spec && (!!plan || spec.version !== current)};
}

function SpecNotes({spec, historical, onOpenPm}: {
  spec: UnifiedSpec; historical: boolean; onOpenPm?: () => void;
}) {
  const decisions = spec.user_decisions_needed;
  return <>
    {spec.blocked_reason && <div className="spec-notice" data-kind="blocked">
      <strong>{historical ? "当时的阻断原因" : "方案阻断原因"}</strong>
      <ReviewText label="阻断原因" text={spec.blocked_reason} lines={3}/>
    </div>}
    {decisions.length > 0 && <div className="spec-notice" data-kind="decision">
      <strong>{historical ? "当时的待确认事项" : "待你确认"}</strong>
      <ol>{decisions.map((text, i) => <li key={i}>{text}</li>)}</ol>
      {!historical && onOpenPm && <button className="review-link" type="button" onClick={onOpenPm}>
        去对话答复<ArrowRight size={14} aria-hidden/>
      </button>}
    </div>}
    {spec.revision_reason && <div className="spec-notice">
      <strong>修订原因</strong><ReviewText label="修订原因" text={spec.revision_reason} lines={2}/>
    </div>}
  </>;
}

function PlanPreview({plan, issue}: {plan: DraftPlan; issue?: string}) {
  return <section className="review-panel spec-plan" aria-label="计划草稿正文">
    {issue && <div className="spec-notice" data-kind="decision"><strong>派工提示</strong><span>{issue}</span></div>}
    <AgentMessage text={plan.content}/>
    {plan.write_scope.length > 0 && <details>
      <summary>计划写入范围（{plan.write_scope.length}）</summary>
      <ul>{plan.write_scope.map((path, i) => <li key={i}><code>{path}</code></li>)}</ul>
    </details>}
  </section>;
}

type SpecContentProps = Pick<SpecViewProps, "onOpenPm" | "onEvidence" | "features"> & {detail: ProjectDetailResponse};

function SpecContent({detail, features, onOpenPm, onEvidence}: SpecContentProps) {
  const [selected, setSelected] = useState<number | null>(null);
  const {specs, spec, plan, current, historical} = specSelection(detail, selected);
  const intent = !historical && spec && detail.brief?.change_intent;
  const comparing = !historical && baselineRecheck(detail);
  const projectBlocked = !historical && !comparing && detail.view.status === "blocked";
  const next = projectBlocked && (verificationResume(detail, features) ? "继续验收" : redispatchPlan(detail, features) ? "确认派工" : "");
  if (!spec && !plan) return <div className="review-panel review-empty">
    <FileText size={26} aria-hidden/><h1>尚未生成统一方案</h1>
    <p>完成需求澄清和方案汇总后，可在这里查看条款、验收项和评审意见。</p>
    {onOpenPm && <button className="review-link" type="button" onClick={onOpenPm}>回到对话<ArrowRight size={14} aria-hidden/></button>}
  </div>;

  return <>
    <section className="review-overview" aria-label="方案概览">
      <div className="spec-intro">
        <div className="review-heading">
          {spec ? <>
            <h1>{historical ? "历史方案" : "统一方案"} v{spec.version}</h1>
            <ReviewBadge tone={tones[spec.status]}>{statusLabel(spec.status)}</ReviewBadge>
            {comparing && <ReviewBadge tone="accent">基线复测中</ReviewBadge>}
            {projectBlocked && !next && spec.status !== "blocked" && <ReviewBadge tone="danger">项目已阻断</ReviewBadge>}
            {intent && <span className="review-context">{intents[intent]}</span>}
            {next && onOpenPm && <button type="button" className="review-link" onClick={onOpenPm}>
              去对话{next}<ArrowRight size={14} aria-hidden/>
            </button>}
          </> : <><h1>计划草稿</h1><ReviewBadge>第 {plan?.revision} 版</ReviewBadge></>}
        </div>
        {spec ? <ReviewText key={spec.version} text={spec.summary} label="方案摘要" lines={2}/> :
          <p className="review-context">计划尚未确认为统一方案，可在对话中继续调整。</p>}
      </div>
      <div className="spec-actions">
        {specs.length > (plan ? 0 : 1) && <select className="review-select" aria-label="切换方案版本"
          value={spec?.version ?? "draft"} onChange={event => {
            const value = event.target.value;
            const followCurrent = value === "draft" || (!plan && Number(value) === current);
            setSelected(followCurrent ? null : Number(value));
          }}>
          {plan && <option value="draft">计划草稿 · 第 {plan.revision} 版</option>}
          {specs.map(item => <option key={item.version} value={item.version}>
            v{item.version} · {statusLabel(item.status)}{!plan && item.version === current ? " · 当前" : ""}
          </option>)}
        </select>}
        {spec && !historical && onEvidence && <button type="button" className="review-link" onClick={() => onEvidence()}>
          查看证据<ArrowRight size={14} aria-hidden/>
        </button>}
        {(!spec || (projectBlocked && !next && !spec.user_decisions_needed.length)) && onOpenPm &&
          <button type="button" className="review-link" onClick={onOpenPm}>
          回到对话<ArrowRight size={14} aria-hidden/>
        </button>}
      </div>
    </section>
    {spec ? <div className="spec-content" key={spec.version}>
      <SpecNotes spec={spec} historical={historical} onOpenPm={onOpenPm}/>
      <SpecRecords detail={detail} spec={spec} historical={historical} onEvidence={onEvidence}/>
    </div> : plan && <PlanPreview plan={plan} issue={detail.dispatch_issue}/>}
  </>;
}

export function SpecView({detail, features, onOpenMobileSidebar, onOpenPm, onEvidence}: SpecViewProps) {
  return <ReviewPage title="方案与契约" label="统一方案与跨角色接口契约" className="spec-page" detail={detail}
    onOpenMobileSidebar={onOpenMobileSidebar}>
    {detail ? <SpecContent key={detail.view.project_id} detail={detail} features={features} onOpenPm={onOpenPm} onEvidence={onEvidence}/> :
      <div className="review-panel review-empty"><FileText size={26} aria-hidden/>
        <h1>选择一个项目会话</h1><p>从侧栏选择会话后，即可查看方案与契约。</p>
      </div>}
  </ReviewPage>;
}
