import { useRef, useState } from "react";
import { ChevronDown, FileDiff } from "lucide-react";
import type { ChangeSet, FilePatch, ProjectDetailResponse } from "../types/api";
import type { EvidenceOverview, EvidenceRecord } from "../utils/evidence";
import { formatTime, memberLabel, roleLabel, shortHash, statusLabel } from "../utils/format";
import { criterionLabel, modelSource } from "../utils/verification";
import { CommandChecks } from "./ExecutionLedger";
import { ReviewBadge, ReviewSearch, ReviewText } from "./ReviewPage";

function useFilter(initialQuery = "") {
  const [query, setQuery] = useState(initialQuery);
  const [filter, setFilter] = useState("");
  const term = query.toLowerCase().trim();
  return {query, term, setQuery, filter, setFilter, matches: (...parts: (string | undefined)[]) =>
    !term || parts.some(part => part?.toLowerCase().includes(term))};
}

function Filters({search, label, placeholder, options, count, total}: {
  search: ReturnType<typeof useFilter>; label: string; placeholder: string;
  options: Record<string, string>; count: number; total: number;
}) {
  const {query, setQuery, filter, setFilter} = search;
  const tools = useRef<HTMLDivElement>(null);
  return <>
    <div className="review-tools" ref={tools}>
      <ReviewSearch label={"搜索" + label} placeholder={placeholder} value={query} onChange={setQuery}/>
      <select className="review-select" value={filter} onChange={event => setFilter(event.target.value)} aria-label={"筛选" + label}>
        {Object.entries(options).map(([value, title]) => <option key={value} value={value}>{title}</option>)}
      </select>
      <span className="evidence-count" role="status" aria-atomic="true">显示 {count} / {total}</span>
    </div>
    {!count && <div className="review-empty">
      <p>没有匹配的{label}</p>
      <button type="button" className="review-link" onClick={() => {
        setQuery(""); setFilter(""); tools.current?.querySelector("input")?.focus();
      }}>清除筛选</button>
    </div>}
  </>;
}

const checkType = {command_verification: "命令实测", static_inspection: "静态检查"};

function RecordRow({record}: {record: EvidenceRecord}) {
  const {item, history} = record;
  const result = item.inconclusive ? "无结论" : item.passed ? "通过" : "失败";
  const [open, setOpen] = useState(false);
  return <details className="evidence-row" onToggle={event => setOpen(event.currentTarget.open)}>
    <summary>
      <div className="evidence-main">
        <div className="evidence-line">
          <strong>{memberLabel(item.role_id, item.produced_by)}</strong>
          <span>{checkType[item.check_kind]}</span>
          <ReviewBadge tone={history ? "neutral" : "accent"}>{history ? "历史记录" : "当前记录"}</ReviewBadge>
          <ReviewBadge tone={history || item.inconclusive ? "neutral" : item.passed ? "success" : "danger"}>{result}</ReviewBadge>
        </div>
        <p className="evidence-excerpt">{item.summary}</p>
        <div className="evidence-line"><code>{item.evidence_id}</code><span>{formatTime(item.created_at)}</span></div>
      </div>
      <ChevronDown size={16} aria-hidden/>
    </summary>
    <div className="evidence-body">
      {history && <p>历史记录 · {history}</p>}
      <p>{item.summary}</p>
      {item.expected_vs_actual && <p>预期与实际 · {item.expected_vs_actual}</p>}
      <div className="evidence-meta">
        <span>验收项 · {item.criteria_ids.join("、")}</span>
        <span>验证人 · {item.produced_by} · {item.role_id} · {modelSource(item.model_identity)}</span>
        <span>规格 {item.spec_version ? "v" + item.spec_version : "未记录"} · 快照 <code>{item.snapshot_hash}</code></span>
        {item.artifact_version !== item.snapshot_hash && <span>制品版本 · <code>{item.artifact_version}</code></span>}
        {item.order_id && <span>工单 · <code>{item.order_id}</code></span>}
        {item.attempt_id && <span>执行轮次 · <code>{item.attempt_id}</code></span>}
      </div>
      {!!item.test_cases?.length && <ul>{item.test_cases.map((test, i) => <li key={i}>{test}</li>)}</ul>}
      {open && <CommandChecks commands={item.commands ?? []}/>}
    </div>
  </details>;
}

export function EvidenceList({records}: {records: EvidenceRecord[]}) {
  const search = useFilter();
  if (!records.length) return <div className="review-panel review-empty">
    <h2>暂无实测证据</h2><p>验证人员提交检查结果后，可在这里查看命令、测试用例和对应的代码快照。</p>
  </div>;
  const visible = records.filter(({item, history}) => {
    const current = history ? "history" : "current";
    const outcome = item.inconclusive ? "inconclusive" : item.passed ? "passed" : "failed";
    return (!search.filter || [current, outcome].includes(search.filter)) && search.matches(item.evidence_id, item.summary,
      item.order_id, item.attempt_id, item.snapshot_hash, item.produced_by, item.role_id, modelSource(item.model_identity),
      memberLabel(item.role_id, item.produced_by), checkType[item.check_kind], ...item.criteria_ids);
  });
  return <section className="review-panel" aria-label="实测证据列表">
    <Filters search={search} label="实测证据" placeholder="搜索编号、验收项、验证人或快照" count={visible.length} total={records.length}
      options={{"": "全部记录", current: "当前记录", history: "历史记录", passed: "通过", failed: "失败", inconclusive: "无结论"}}/>
    {visible.map(record => <RecordRow key={record.item.evidence_id} record={record}/>)}
  </section>;
}

export function AcceptanceList({rows, initialCriterion}: Pick<EvidenceOverview, "rows"> & {initialCriterion?: string}) {
  const search = useFilter(initialCriterion);
  if (!rows.length) return <div className="review-panel review-empty">
    <h2>暂无本轮验收项</h2><p>方案生成后，这里会列出需要验证的内容和对应的检查结果。</p>
  </div>;
  const exact = rows.find(({item}) => item.criterion_id.toLowerCase() === search.term);
  const visible = rows.filter(({item, rule, status}) => (!search.filter || status === search.filter) &&
    (exact ? item === exact.item : search.matches(item.criterion_id, rule?.description, rule?.verifiable_by,
      rule?.verifiable_by && roleLabel(rule.verifiable_by), item.notes, ...item.evidence_ids)));
  return <section className="review-panel" aria-label="验收项列表">
    <Filters search={search} label="验收项" placeholder="搜索验收项、说明或证据编号" count={visible.length} total={rows.length}
      options={{"": "全部状态", unverified: "未验证", failed: "失败", verified: "通过"}}/>
    {visible.map(({item, rule, links, missing, status}) => <article className="evidence-criterion" key={item.criterion_id}>
      <div className="evidence-id"><code>{item.criterion_id}</code>{rule && !rule.mandatory && <span>选验</span>}</div>
      <div className="evidence-main">
        <ReviewText lines={2} text={rule?.description || item.notes || "尚无验收说明"} label={item.criterion_id + " 验收要求"}/>
        {rule?.description && item.notes && item.notes !== rule.description &&
          <ReviewText className="evidence-notes" lines={2} text={item.notes} label={item.criterion_id + " 终审说明"}/>}
        {missing && <p className="evidence-warning">缺少可核对的本轮独立验证记录</p>}
        <div className="evidence-line">
          {rule?.verifiable_by && <span>验收方式 · {roleLabel(rule.verifiable_by)}</span>}
          {!links.length && status !== "verified" && <span>暂无绑定证据</span>}
        </div>
        {links.length > 0 && <details className="evidence-links">
          <summary>关联证据（{links.length}）</summary>
          {links.map(({id, record}) => record ? <RecordRow key={id} record={record}/> :
            <p className="evidence-warning" key={id}>未找到证据 <code>{id}</code></p>)}
        </details>}
      </div>
      <ReviewBadge tone={status === "verified" ? "success" : status === "failed" ? "danger" : "neutral"}>
        {missing ? "待核验" : criterionLabel(item)}
      </ReviewBadge>
    </article>)}
  </section>;
}

const changeTypes = {added: "新增", modified: "修改", deleted: "删除"};

function Patch({patch}: {patch: FilePatch}) {
  const [open, setOpen] = useState(false);
  return <details className="evidence-row" onToggle={event => setOpen(event.currentTarget.open)}>
    <summary>
      <FileDiff size={16} aria-hidden/>
      <div className="evidence-main">
        <code>{patch.path}</code>
        {patch.truncated && <span className="evidence-warning evidence-truncated">补丁已截断</span>}
      </div>
      <ReviewBadge tone={patch.change_type === "added" ? "success" : patch.change_type === "deleted" ? "danger" : "accent"}>
        {changeTypes[patch.change_type]}
      </ReviewBadge>
      <ChevronDown size={16} aria-hidden/>
    </summary>
    {open && <div className="evidence-body">
      {patch.unified_diff ? <pre className="code-block diff-block" tabIndex={0} role="region" aria-label={patch.path + " 的变更"}>
        {patch.unified_diff.split("\n").map((line, i) => <span key={i}
          className={line.startsWith("+") ? "diff-add" : line.startsWith("-") ? "diff-remove" : ""}>{line}{"\n"}</span>)}
      </pre> : <p>没有可显示的文本补丁</p>}
    </div>}
  </details>;
}

export function ChangeList({changes, historical}: {changes: ChangeSet | null; historical: boolean}) {
  const search = useFilter();
  const patches = changes?.patches ?? [];
  const visible = patches.filter(patch => (!search.filter || search.filter === patch.change_type) && search.matches(patch.path));
  return <section className="review-panel" aria-label="实际代码变更补丁">
    {changes && <div className="evidence-section-head">
      <h2>代码变更</h2>
      {historical && <ReviewBadge>历史快照</ReviewBadge>}
      <code title={changes.base_snapshot + " → " + changes.result_snapshot}>{shortHash(changes.base_snapshot)} → {shortHash(changes.result_snapshot)}</code>
      {changes.truncated && <span className="evidence-warning">仅显示部分变更</span>}
    </div>}
    {!patches.length ? <div className="review-empty">暂无可查看的代码补丁</div> : <>
      <Filters search={search} label="变更文件" placeholder="搜索文件路径" count={visible.length} total={patches.length}
        options={{"": "全部变更", ...changeTypes}}/>
      {visible.map(patch => <Patch key={patch.path} patch={patch}/>)}
    </>}
  </section>;
}

export function HostChecks({hostChecks}: Pick<EvidenceOverview, "hostChecks">) {
  return <section className="review-panel" aria-label="QA 宿主检查回执">
    <div className="evidence-section-head"><h2>QA 宿主检查回执</h2><span>仅为宿主检查，不能代替独立验收</span></div>
    {hostChecks.map(run => <details className="evidence-row" key={run.seq}>
      <summary>
        <div className="evidence-main">
          <div className="evidence-line">
            <strong>{run.actor}</strong><ReviewBadge>{run.historical ? "历史记录" : "尚无交付报告"}</ReviewBadge>
            <code>{shortHash(run.snapshot)}</code><span>{formatTime(run.created)}</span>
          </div>
          <div className="evidence-line">已执行 {run.commands.length} 项 · 非零退出 {run.commands.filter(cmd => cmd.exit_code).length} 项 · 未获回执 {run.missing.length} 项</div>
        </div>
        <ChevronDown size={16} aria-hidden/>
      </summary>
      <div className="evidence-body">
        <div className="evidence-meta">
          <span>工单 · <code>{run.order_id}</code>　执行轮次 · <code>{run.attempt_id}</code></span>
          <span>快照 · <code>{run.snapshot}</code></span>
        </div>
        {run.commands.map((check, i) => <div key={i} className="evidence-line">
          <ReviewBadge tone={check.exit_code ? "danger" : "neutral"}>退出码 {check.exit_code}</ReviewBadge>
          <code>{check.command}</code><span>{check.sandboxed ? "隔离副本" : "未隔离"}</span>
          {!check.verification_eligible && <span>不计入验收</span>}
        </div>)}
        {run.missing.map((command, i) => <p className="evidence-warning" key={i}>未获回执 · <code>{command}</code></p>)}
      </div>
    </details>)}
  </section>;
}

export function BaselineList({runs, events}: {runs: ProjectDetailResponse["baseline_runs"]; events: ProjectDetailResponse["events"]}) {
  const comparisons = new Map<string, string>();
  for (const event of events) {
    const payload = event.payload;
    if (event.actor !== "pm" || event.project_id !== runs[0]?.project_id) continue;
    if (event.event_type === "baseline.recheck_skipped" && typeof payload.source_run_id === "string")
      comparisons.set(payload.source_run_id, typeof payload.reason === "string" ? payload.reason : "旧环境的基线无法复测");
    if (event.event_type === "baseline.completed" && payload.comparison_available === false && typeof payload.run_id === "string")
      comparisons.set(payload.run_id, typeof payload.summary === "string" ? payload.summary : "基线复测无法用于比较");
  }
  return <section className="review-panel" aria-label="改动前基线测试">
    <div className="evidence-section-head"><h2>改动前基线测试</h2><span>{runs.length} 次</span></div>
    {[...runs].reverse().map(run => {
      const unavailable = comparisons.get(run.run_id);
      return <details className="evidence-row" key={run.run_id}>
        <summary>
          <div className="evidence-main">
            <div className="evidence-line">
              {unavailable ? <ReviewBadge tone="warning">无法比较</ReviewBadge> :
                <ReviewBadge tone={run.passed ? "success" : "danger"}>{run.passed ? "通过" : "失败"}</ReviewBadge>}
              <code title={run.snapshot_hash}>v{run.spec_version} · {shortHash(run.snapshot_hash)}</code>{formatTime(run.created_at)}
            </div>
            <p className="evidence-excerpt">{unavailable || run.summary}</p>
          </div>
          <ChevronDown size={16} aria-hidden/>
        </summary>
        <div className="evidence-body">
          {unavailable && unavailable !== run.summary && <p className="evidence-warning">{unavailable}</p>}
          <p>{run.summary}</p><CommandChecks commands={run.commands}/>
        </div>
      </details>;
    })}
  </section>;
}

export function ApprovalList({detail, onOpenPm}: {detail: ProjectDetailResponse; onOpenPm?: () => void}) {
  const decisions = new Map((detail.approval_decisions ?? []).map(d => [d.approval_id, d]));
  const requests = [...(detail.approval_requests ?? [])].reverse();
  const operations = [...(detail.external_operations ?? [])].reverse();
  if (!requests.length && !operations.length) return <div className="review-panel review-empty">
    <h2>暂无审批与外部操作</h2><p>需要人工授权的操作和外部系统回执会记录在这里。</p>
  </div>;
  return <>
    {requests.length > 0 && <section className="review-panel" aria-label="高危操作审批">
      <div className="evidence-section-head"><h2>操作审批</h2><span>{requests.length} 条</span>
        {onOpenPm && !!detail.view.pending_approvals?.length &&
          <button type="button" className="review-link" onClick={onOpenPm}>去对话处理审批</button>}
      </div>
      {requests.map(req => {
        const decision = decisions.get(req.approval_id);
        return <details className="evidence-row" key={req.approval_id}>
          <summary>
            <div className="evidence-main">
              <div className="evidence-line"><strong>{req.target_environment}</strong>{req.requested_by}<span>{formatTime(req.created_at)}</span></div>
              <code className="evidence-excerpt">{req.operation}</code>
            </div>
            <ReviewBadge tone={req.status === "approved" ? "success" : req.status === "pending" ? "warning" :
              req.status === "rejected" ? "danger" : "neutral"}>{req.status === "pending" ? "待审批" : statusLabel(req.status)}</ReviewBadge>
            <ChevronDown size={16} aria-hidden/>
          </summary>
          <div className="evidence-body">
            <code>{req.operation}</code>
            <p>审批编号 · {req.approval_id}　工单 · {req.work_order_id}</p>
            <p>制品版本 · {req.artifact_version}</p>
            {req.diff_summary && <p>变更 · {req.diff_summary}</p>}
            {req.impact && <p>影响 · {req.impact}</p>}
            {req.rollback_plan && <p>回滚方案 · {req.rollback_plan}</p>}
            {req.expires_at && <p>到期时间 · {formatTime(req.expires_at)}</p>}
            {decision && <p>审批人 · {decision.approver} · {formatTime(decision.decided_at)}　{decision.reason}</p>}
          </div>
        </details>;
      })}
    </section>}
    {operations.length > 0 && <section className="review-panel" aria-label="外部操作回执">
      <div className="evidence-section-head"><h2>外部操作</h2><span>{operations.length} 条</span></div>
      {operations.map(op => <details className="evidence-row" key={op.op_id}>
        <summary>
          <div className="evidence-main">
            <div className="evidence-line"><strong>{op.target_environment}</strong>{formatTime(op.updated_at)}</div>
            <code className="evidence-excerpt">{op.operation}</code>
          </div>
          <ReviewBadge tone={op.status === "confirmed_succeeded" ? "success" : op.status === "confirmed_failed" ? "danger" : "warning"}>
            {statusLabel(op.status)}
          </ReviewBadge>
          <ChevronDown size={16} aria-hidden/>
        </summary>
        <div className="evidence-body">
          <code>{op.operation}</code>
          <p>操作编号 · {op.op_id}　工单 · {op.work_order_id}</p>
          {op.approval_id && <p>审批编号 · {op.approval_id}</p>}
          <p>制品版本 · {op.artifact_version}</p>
          <p>回执引用 · {op.external_ref || "待核对"}</p>
        </div>
      </details>)}
    </section>}
  </>;
}
