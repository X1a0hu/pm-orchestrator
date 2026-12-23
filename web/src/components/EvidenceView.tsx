import { useState } from "react";
import { ArrowRight, CircleAlert, ClipboardList, FileSearch, History } from "lucide-react";
import type { FeatureSettings, ProjectDetailResponse } from "../types/api";
import { evidenceOverview, type EvidenceOverview } from "../utils/evidence";
import { shortHash, statusLabel } from "../utils/format";
import { baselineRecheck, executionProgress, redispatchPlan, verificationResume } from "../utils/progress";
import { modelSource, verificationLabel } from "../utils/verification";
import { AcceptanceList, ApprovalList, BaselineList, ChangeList, EvidenceList, HostChecks } from "./EvidenceRecords";
import { ExecutionLedger } from "./ExecutionLedger";
import { ReviewBadge, ReviewNav, ReviewPage, ReviewText } from "./ReviewPage";

interface EvidenceViewProps {
  detail: ProjectDetailResponse | null;
  features?: FeatureSettings;
  initialCriterion?: string;
  onOpenMobileSidebar: () => void;
  onOpenPm?: () => void;
  onOrders?: () => void;
}

type EvidenceContentProps = Pick<EvidenceViewProps, "features" | "onOpenPm" | "initialCriterion"> & {detail: ProjectDetailResponse};

function Coverage({rows, passed, failed, pending}: EvidenceOverview) {
  if (!rows.length) return null;
  return <div className="evidence-coverage" role="status" aria-atomic="true">
    <div><span>通过 <b>{passed}</b> / {rows.length}</span><span>未验证 <b>{pending}</b></span><span>失败 <b>{failed}</b></span></div>
    <div className="evidence-meter" aria-hidden>
      {!!passed && <span style={{flex: passed}}/>}
      {!!pending && <span className="evidence-unverified" style={{flex: pending}}/>}
      {!!failed && <span className="evidence-failed" style={{flex: failed}}/>}
    </div>
  </div>;
}

function reviewState(data: EvidenceOverview, detail: ProjectDetailResponse, features?: FeatureSettings) {
  const {view} = detail;
  const {historical, report, reasons, rows, failed} = data;
  const resume = verificationResume(detail, features);
  const retryPlan = redispatchPlan(detail, features);
  const comparing = baselineRecheck(detail);
  const recovery = !!(resume || retryPlan || comparing);
  const pendingApproval = !!view.pending_approvals?.length;
  const block = !comparing && (view.status === "blocked" || !historical && report?.verdict === "blocked");
  const action = resume ? "去对话继续验收" : retryPlan ? "去对话确认派工" : pendingApproval ? "去对话处理审批" :
    block ? "回到 PM 对话" : "";
  const state = (status: string, tone: "neutral" | "accent" | "success" | "warning" | "danger", context: string) => {
    const visibleReasons = recovery ? [] : reasons.filter(reason => reason !== context);
    const more = recovery ? reasons : visibleReasons.slice(1);
    const prior = historical ? report?.blocking_reasons ?? [] : [];
    const otherReasons = [...new Set([...more, ...prior])].filter(reason => reason !== report?.summary);
    return {status, tone, context, action, block, recovery, visibleReasons, otherReasons};
  };
  if (resume) {
    // The server omits the default reason for older launch failures.
    const interruption = resume.reason === "report" ? "上次未能读取有效的 QA 验收报告。" : "上次验收未能正常启动。";
    return state("可继续验收", "warning", interruption + "已保留 " + resume.changed_files + " 个文件的改动和 " +
      resume.passed_checks + " 项通过的自测，可回到对话继续验收。");
  }
  if (retryPlan) return state("待确认派工", "warning", "PM 已准备好新的派工方案，回到对话确认后可继续。");
  if (pendingApproval) return state("待人工审批", "warning", "回到对话查看待审批的操作、影响范围和回滚方案。");
  if (comparing) return state("基线复测中", "accent", "正在隔离副本中复测改动前的版本，完成后将继续独立验收。");
  if (block) {
    if (detail.candidate_changed) return state("已阻断 · 文件已变更", "danger", "候选文件已变化，请核对当前版本和本轮阻断原因。");
    return state("已阻断", "danger", historical ? "本轮尚无终审结果，上次终审已归入历史记录。" :
      report?.summary || "当前流程暂停，请核对阻断原因与工单。");
  }
  if (detail.candidate_changed) return state("需重新验证", "warning", "候选文件已变化，需要重新核对当前版本。");
  if (detail.executing && view.status === "execution") {
    const progress = executionProgress(detail);
    if (!progress.blocked && progress.resubmitting)
      return state("正在重新生成报告", "accent", "QA 正在根据已有检查结果重新生成验收报告，已完成的检查不会重复执行。");
    if (!progress.blocked && progress.verifying)
      return state("独立验收中", "accent", "QA 正在核验当前候选，验收结论以本轮终审为准。");
  }
  if (historical) return state("需重新验证", "warning", "规格、快照或执行轮次已变化，上次终审结果已归入历史记录。");
  if (rows.some(row => row.missing)) return state("证据待核验", "warning", "部分验收项缺少本轮可核对的实测证据，请展开对应条目查看。");
  if (!report) return state("待验收", "neutral", "工单执行和验证完成后，这里会显示终审结果。");
  if (failed) return state("检查未通过", "danger", report.summary);
  if (report.verdict === "changes_requested") return state("待返工", "warning", report.summary);
  const accepted = view.code_accepted && report.verdict === "accepted";
  return state(verificationLabel(detail), accepted ? "success" : "neutral", report.summary);
}

function ReviewOverview({data, detail, features, onOpenPm}: EvidenceContentProps & {data: EvidenceOverview}) {
  const {view} = detail;
  const {historical, report} = data;
  const {status, tone, context, action, block, recovery, visibleReasons, otherReasons} = reviewState(data, detail, features);
  const archive = historical || recovery;
  return <>
    <section className="review-overview" aria-label="本轮验收概览">
      <div className="evidence-main">
        <div className="review-heading">
          <h1>验收概览</h1>
          <ReviewBadge tone={tone}>{status}</ReviewBadge>
          {!!view.current_spec_version && <span className="review-context">规格 v{view.current_spec_version}</span>}
          {view.current_snapshot && <code className="review-context" title={view.current_snapshot}>快照 {shortHash(view.current_snapshot)}</code>}
          {onOpenPm && action && <button type="button" className="review-link" onClick={onOpenPm}>
            {action}
            <ArrowRight size={14} aria-hidden/>
          </button>}
        </div>
        <ReviewText className="evidence-summary" text={context} label="验收摘要" lines={2}/>
      </div>
      <Coverage {...data}/>
    </section>
    {(!!visibleReasons.length || report || !!otherReasons.length) && <div className="evidence-report">
      {visibleReasons.length > 0 && <div className="evidence-issue" role="status">
        <strong><CircleAlert size={15} aria-hidden/>{block ? "阻断原因" : "需核对"}</strong>
        <ReviewText text={visibleReasons[0]} label="首条原因" lines={2}/>
      </div>}
      {(report || !!otherReasons.length) && <details key={report?.review_id}>
        <summary>{archive ? <History size={15} aria-hidden/> : <FileSearch size={15} aria-hidden/>}
          {recovery ? "上次终审与中断记录" : historical ? "上次终审记录" : "终审详情"}
          {visibleReasons.length > 1 && <span>另有 {visibleReasons.length - 1} 条原因</span>}
        </summary>
        <div className="evidence-body">
          {report && <div className="evidence-meta">
            <span>终审规格 v{report.spec_version} · 快照 <code>{report.snapshot_hash}</code></span>
            {report.model_identity && <span>终审模型 · {modelSource(report.model_identity)}</span>}
            {!!report.author_models?.length && <span>代码作者 · {report.author_models.join("、")}</span>}
          </div>}
          {report?.summary && report.summary !== context && <p>{report.summary}</p>}
          {otherReasons.map((reason, i) => <p key={i}>{reason}</p>)}
          {report?.rework_instructions?.map((instruction, i) => <p key={i}>
            返工 · {instruction.instance_id} · {instruction.reason} {instruction.required_changes.join("、")}
          </p>)}
          {historical && report?.criteria_statuses.map(item => <div key={item.criterion_id} className="evidence-meta">
            <span>历史记录 · {item.criterion_id} · {statusLabel(item.status)} {item.notes}</span>
            {item.evidence_ids.length > 0 && <code>{item.evidence_ids.join("、")}</code>}
          </div>)}
        </div>
      </details>}
    </div>}
  </>;
}

function EvidenceContent({detail, features, onOpenPm, initialCriterion}: EvidenceContentProps) {
  const [page, setPage] = useState("criteria");
  const overview = evidenceOverview(detail);
  const changes = detail.latest_changeset;
  const baselines = detail.baseline_runs ?? [];
  const hasLedger = !!detail.deliverables?.length || !!detail.grants?.length;
  const pages = [
    {id: "criteria", label: "验收项", count: overview.rows.length},
    {id: "records", label: "实测证据", count: overview.records.length},
    {id: "execution", label: "执行记录"},
    {id: "changes", label: "代码变更", count: changes?.patches.length ?? 0},
    {id: "approvals", label: "审批与操作", count: (detail.approval_requests?.length ?? 0) + (detail.external_operations?.length ?? 0)},
  ];
  return <>
    <ReviewOverview data={overview} detail={detail} features={features} onOpenPm={onOpenPm}/>
    <ReviewNav label="证据分类" items={pages} value={page} onChange={setPage}/>
    <div hidden={page !== "criteria"}>
      <AcceptanceList rows={overview.rows} initialCriterion={initialCriterion}/>
    </div>
    {page === "records" && <EvidenceList records={overview.records}/>}
    <div className="evidence-ledger" hidden={page !== "execution"}>
      {overview.hostChecks.length > 0 && <HostChecks hostChecks={overview.hostChecks}/>}
      {hasLedger && <ExecutionLedger detail={detail}/>}
      {baselines.length > 0 && <BaselineList runs={baselines} events={detail.events ?? []}/>}
      {!hasLedger && !baselines.length && !overview.hostChecks.length &&
        <div className="review-panel review-empty">暂无交付、工单授权或基线记录</div>}
    </div>
    {page === "changes" && <ChangeList changes={changes} historical={!!detail.candidate_changed || changes?.result_snapshot !== detail.view.current_snapshot}/>}
    {page === "approvals" && <ApprovalList detail={detail} onOpenPm={onOpenPm}/>}
  </>;
}

export function EvidenceView({detail, features, initialCriterion, onOpenMobileSidebar, onOpenPm, onOrders}: EvidenceViewProps) {
  return <ReviewPage title="证据与审批" label="验证证据与审批台账" className="evidence-page" detail={detail}
    onOpenMobileSidebar={onOpenMobileSidebar} actions={detail && onOrders && features?.work_orders_enabled !== false &&
      <button type="button" className="review-link" onClick={onOrders}><ClipboardList size={16} aria-hidden/>查看工单</button>}>
    {detail ? <EvidenceContent key={detail.view.project_id} detail={detail} features={features}
      initialCriterion={initialCriterion} onOpenPm={onOpenPm}/> :
      <div className="review-panel review-empty"><FileSearch size={24} aria-hidden/>
        <h1>暂无验收记录</h1><p>选择项目会话后，可查看验收结果、代码变更和审批记录。</p>
      </div>}
  </ReviewPage>;
}
