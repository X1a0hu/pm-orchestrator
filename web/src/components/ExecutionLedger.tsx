import type { CommandExecutionRecord, ProjectDetailResponse } from "../types/api";
import { formatTime, shortHash } from "../utils/format";
import { grantLabel, modelSource } from "../utils/verification";
import { RoutingFacts } from "./RoutingFacts";

export function CommandChecks({commands}: {commands: CommandExecutionRecord[]}) {
  return commands.map((command, i) => <details key={i} className="audit-row">
    <summary>
      <span className={command.exit_code ? "chip chip--bad" : "chip"}>退出码 {command.exit_code}</span>{" "}
      <code>{command.command}</code>
    </summary>
    {!!command.criteria_ids?.length && <p className="field-helper">检查项 {command.criteria_ids.join("、")}</p>}
    {command.verification_eligible === false && <p className="field-helper">操作回执，不计入验收。</p>}
    <p className="field-helper">{command.sandboxed ? "隔离副本" : "执行记录"} · {command.environment}
      {command.snapshot_hash && <> · 快照 {shortHash(command.snapshot_hash)}</>}</p>
    {command.stdout_excerpt && <pre className="code-block">{command.stdout_excerpt}</pre>}
    {command.stderr_excerpt && <pre className="code-block">{command.stderr_excerpt}</pre>}
  </details>);
}

const scopes = (items: string[] | null, fallback: string) => items == null ? fallback : items.join("、") || "无";

export function ExecutionLedger({detail}: {detail: ProjectDetailResponse}) {
  const retests = (detail.events ?? []).filter(e => e.event_type === "work.retested");
  const routes = new Map((detail.events ?? []).filter(e => e.event_type === "work.routed" && e.payload.attempt_id)
    .map(e => [JSON.stringify([e.payload.order_id, e.payload.attempt_id]), e]));
  const grants = detail.grants ?? [];
  const deliverables = detail.deliverables ?? [];
  if (!grants.length && !deliverables.length) return null;
  return <section className="panel-card panel-card-pad" aria-label="任务授权与检查记录">
    <h2 className="ask-card-title">交付与检查记录（{deliverables.length}）</h2>
    <p className="page-desc">开发自测与独立验证分开记录。展开可查看执行轮次、模型来源和各命令的实际结果。</p>
    {[...deliverables].reverse().map((d, i) => <details key={d.attempt_id || i} className="audit-row">
      <summary>{d.instance_id} · v{d.spec_version} · {shortHash(d.result_snapshot)} · {d.self_check_commands.length} 项命令</summary>
      <p className="field-helper">{modelSource(d.model_identity)}</p>
      <p className="mono-xs">{d.order_id} · {d.attempt_id || "历史交付"}</p>
      <p>{d.summary}</p>
      <p className="field-helper">申领验收项 {d.criteria_claimed.join("、") || "无"}</p>
      <CommandChecks commands={d.self_check_commands}/>
      {retests.filter(e => e.payload.source_attempt === d.attempt_id && d.attempt_id).map(e => (
        <div key={e.seq} className="audit-row">
          <strong>最终候选复测 · {shortHash(String(e.payload.snapshot))}</strong>
          <p className="mono-xs">{String(e.payload.attempt_id)}</p>
          {e.payload.error ? <p className="field-helper field-helper--error">{String(e.payload.error)}</p> : null}
          {Array.isArray(e.payload.commands) && <CommandChecks commands={e.payload.commands}/>}
        </div>
      ))}
    </details>)}
    {grants.length > 0 && <details className="audit-row">
      <summary>工单授权记录（{grants.length}）</summary>
      <p className="page-desc">每次执行单独授权，宿主检查命令禁用网络，写入同时受已确认计划限制。</p>
      {[...grants].reverse().map(g => <details key={g.attempt_id} className="audit-row">
        <summary><span className="chip">{grantLabel(g, detail)}</span>{" "}
          {g.instance_id} · {g.phase} · {formatTime(g.issued_at)}</summary>
        <p className="mono-xs">{g.order_id} · {g.attempt_id}</p>
        <dl className="approval-detail-box">
          <RoutingFacts event={routes.get(JSON.stringify([g.order_id, g.attempt_id]))}/>
          <div className="approval-kv"><dt>版本与快照</dt><dd>v{g.spec_version} · {shortHash(g.base_snapshot)}</dd></div>
          <div className="approval-kv"><dt>读取范围</dt><dd>{scopes(g.read_scope, "项目可见文件")}</dd></div>
          <div className="approval-kv"><dt>写入范围</dt><dd>{scopes(g.write_scope, "无")}</dd></div>
          <div className="approval-kv"><dt>授权工具</dt><dd>{scopes(g.allowed_tools, "无")}</dd></div>
          <div className="approval-kv"><dt>检查命令</dt><dd>{g.allowed_tools.includes("run_command")
            ? scopes(g.allowed_commands, "按宿主策略逐条检查") : "无"}</dd></div>
          <div className="approval-kv"><dt>目标环境</dt><dd>{scopes(g.allowed_environments, "按宿主策略限制")}</dd></div>
          <div className="approval-kv"><dt>到期时间</dt><dd>{formatTime(g.expires_at)}</dd></div>
          {g.revoked_at && <div className="approval-kv"><dt>撤销时间</dt><dd>{formatTime(g.revoked_at)}</dd></div>}
        </dl>
      </details>)}
    </details>}
  </section>;
}
