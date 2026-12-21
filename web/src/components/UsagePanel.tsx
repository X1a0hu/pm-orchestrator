import { useEffect, useId, useState } from "react";
import { ChartNoAxesColumn, ChevronDown, ChevronRight, RefreshCw } from "lucide-react";
import { getProjectUsage } from "../api/client";
import type { UsageGrouping, UsagePage, UsageRow, UsageTotals } from "../types/usage";
import { phaseLabel, ROLE_LABELS } from "../utils/format";

const pageSize = 6;
const engine = {codex: "Codex", antigravity: "Antigravity", custom_api: "兼容 API"};
const count = (n: number | null) => n == null ? "未知" : n.toLocaleString("zh-CN");
const percent = new Intl.NumberFormat("zh-CN", {style: "percent", maximumFractionDigits: 1});

function cacheRate(t: UsageTotals) {
  return t.cache_sample_input && t.cache_sample_hits != null
    ? percent.format(t.cache_sample_hits / t.cache_sample_input) : "未知";
}

function UsageCounts({row}: {row: UsageTotals}) {
  return <dl className="usage-counts">
    <div><dt>输入</dt><dd>{count(row.input_tokens)}</dd></div>
    <div><dt>输出</dt><dd>{count(row.output_tokens)}</dd></div>
    <div><dt>缓存命中</dt><dd>{count(row.cached_input_tokens)}</dd></div>
    <div><dt>命中率</dt><dd>{cacheRate(row)}</dd></div>
  </dl>;
}

function groupName(group: UsageGrouping, row: UsageRow) {
  switch (group) {
    case "actor": {
      const actor = row.actor ?? "";
      const role = actor.replace(/^consult:/, "");
      const name = Object.hasOwn(ROLE_LABELS, role) ? ROLE_LABELS[role] : role || "未知成员";
      return actor.startsWith("consult:") ? name + " · 顾问" : name;
    }
    case "model": return [row.backend && engine[row.backend], row.model || "未知模型",
      row.model_source === "requested" && "仅请求值", row.effort].filter(Boolean).join(" · ");
    case "phase": return row.phase === "discussion" ? "主控对话" : row.phase === "consult" ? "成员咨询"
      : phaseLabel(row.phase ?? "未知阶段");
    case "attempt": return row.order_id ? [row.spec_version && "v" + row.spec_version,
      row.order_id, row.attempt_id].filter(Boolean).join(" · ") : "工单外调用";
  }
}

export function UsageSummary({page}: {page: UsagePage}) {
  const t = page.totals;
  if (!t.calls) return <p className="usage-note">还没有调用记录。升级前的用量无法补录。</p>;
  return <>
    <div className="usage-total">已上报 Token <strong>{count(t.total_tokens)}</strong></div>
    <p className="usage-note">调用 {count(t.calls)} 次，{count(t.reported_calls)} 次有总量记录
      {!!t.failed_calls && <>，{count(t.failed_calls)} 次调用异常</>}。</p>
    <UsageCounts row={t}/>
    <details className="usage-note">
      <summary>统计范围与其他指标</summary>
      <p>输入、输出、缓存分别有 {count(t.input_calls)}、{count(t.output_calls)}、{count(t.cache_calls)} 次记录。
        命中率只计算同时上报输入和命中量的请求。缺失的数据不参与计算。</p>
      <p>推理 Token {count(t.reasoning_tokens)}，缓存和推理均不另加到总量。
        发出的消息正文共 {count(t.prompt_chars)} 字符。
        {t.duration_ms != null && <>各次调用合计 {(t.duration_ms / 1000).toFixed(1)} 秒，含并行调用。</>}
        {!!t.session_calls && <>本机会话复用 {count(t.reused_calls)} / {count(t.session_calls)} 次。</>}
      </p>
    </details>
    <ul className="usage-groups" aria-label="用量明细">
      {page.groups.map(row => {
        const name = groupName(page.group_by, row);
        return <li key={JSON.stringify([row.actor, row.backend, row.model, row.model_source, row.effort,
            row.phase, row.order_id, row.attempt_id, row.spec_version])}>
          <details>
            <summary><b>{name}</b> · {count(row.total_tokens)} Token
              <small>{count(row.calls)} 次调用 · {count(row.reported_calls)} 次有总量 · 缓存命中率 {cacheRate(row)}</small>
            </summary>
            <UsageCounts row={row}/>
          </details>
        </li>;
      })}
    </ul>
  </>;
}

export function UsagePanel({workspace, createdAt, projectId, running}: {
  workspace: string; createdAt: string; projectId: string; running: boolean;
}) {
  const id = useId();
  const [open, setOpen] = useState(false);
  const [groupBy, setGroupBy] = useState<UsageGrouping>("actor");
  const [offset, setOffset] = useState(0);
  const [page, setPage] = useState<UsagePage>();
  const [error, setError] = useState("");
  const [refresh, setRefresh] = useState(0);

  useEffect(() => {
    if (!open) return;
    const controller = new AbortController();
    setError("");
    setPage(undefined);
    void getProjectUsage({projectId, workspace, created_at: createdAt}, groupBy, offset, pageSize, controller.signal)
      .then(result => { if (!controller.signal.aborted) setPage(result); })
      .catch(err => {
        if (!controller.signal.aborted) setError(err instanceof Error ? err.message : "无法读取用量");
      });
    return () => controller.abort();
  }, [open, groupBy, workspace, createdAt, projectId, offset, refresh, running]);

  return <div className="usage-panel">
    <button className="memory-trigger" type="button" aria-controls={id} aria-expanded={open}
      onClick={() => setOpen(value => !value)}>
      <ChartNoAxesColumn size={16} aria-hidden />模型用量<span>调用与缓存</span>
      {open ? <ChevronDown size={15} aria-hidden /> : <ChevronRight size={15} aria-hidden />}
    </button>
    <div className="usage-body" id={id} hidden={!open}>
      <div className="usage-controls">
        <select className="select" aria-label="用量分组" value={groupBy} onChange={event => {
          setGroupBy(event.target.value as UsageGrouping);
          setOffset(0);
        }}>
          <option value="actor">按成员</option><option value="model">按模型</option>
          <option value="phase">按阶段</option><option value="attempt">按执行轮次</option>
        </select>
        <button type="button" className="icon-btn" aria-label="刷新用量" title="刷新用量"
          onClick={() => setRefresh(n => n + 1)}><RefreshCw size={14} aria-hidden /></button>
      </div>
      {error ? <p role="alert">{error}</p> : !page ? <span role="status">正在读取用量…</span> : <>
        <UsageSummary page={page}/>
        {(offset > 0 || page.has_more) && <div className="usage-controls">
          <button type="button" className="btn" disabled={!offset} onClick={() => setOffset(offset - pageSize)}>上一页</button>
          <span>第 {offset / pageSize + 1} 页</span>
          <button type="button" className="btn" disabled={!page.has_more} onClick={() => setOffset(offset + pageSize)}>下一页</button>
        </div>}
      </>}
    </div>
  </div>;
}
