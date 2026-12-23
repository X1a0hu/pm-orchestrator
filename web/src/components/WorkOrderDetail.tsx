import { useState } from "react";
import { ReviewText } from "./ReviewPage";
import { ArrowLeft, ChevronDown, CircleAlert, FileCode2, History, ShieldCheck, Terminal, UserRound } from "lucide-react";
import type { Deliverable, ProjectDetailResponse, WorkOrder } from "../types/api";
import { memberLabel, phaseLabel, roleLabel, shortHash } from "../utils/format";
import { verificationSetup } from "../utils/progress";
import { ticketLabel, type TicketStatus } from "../utils/workOrders";
import { BotAvatar } from "./BotAvatar";
import { FileList, TaskContent } from "./TaskContent";

export function OrderState({status}: {status: TicketStatus}) {
  return <span className="ticket-state" data-state={status}>{ticketLabel(status)}</span>;
}

function Submission({item}: {item: Deliverable}) {
  const checks = item.self_check_commands;
  const passed = checks.filter(c => c.exit_code === 0).length;
  return <div className="order-submission">
    <ReviewText label="交付说明" text={item.summary}/>
    {item.unresolved_issues.length > 0 && <div className="order-issue">
      <strong>未决事项</strong>
      <ReviewText label="未决事项" text={item.unresolved_issues.join("\n")}/>
    </div>}
    {item.changed_files.length > 0 && <details className="task-fold">
      <summary><FileCode2 size={16} aria-hidden/>改动文件<span>{item.changed_files.length} 个文件</span><ChevronDown size={15} aria-hidden/></summary>
      <FileList paths={item.changed_files}/>
    </details>}
    {checks.length > 0 && <details className="task-fold">
      <summary><Terminal size={16} aria-hidden/>检查记录<span data-failed={passed !== checks.length}>
        {passed} / {checks.length} 条成功</span><ChevronDown size={15} aria-hidden/></summary>
      {checks.map((cmd, index) => <pre key={index} className="code-block">
        {["$ " + cmd.command, "[exit=" + cmd.exit_code + " env=" + cmd.environment + "]",
          cmd.stdout_excerpt, cmd.stderr_excerpt].filter(Boolean).join("\n")}
      </pre>)}
    </details>}
  </div>;
}

function OrderInfo({order}: {order: WorkOrder}) {
  const [copied, setCopied] = useState("");
  const commands = order.allowed_tools.includes("run_command") ? order.allowed_commands : [];
  async function copyId() {
    try {
      await navigator.clipboard.writeText(order.order_id);
      setCopied("已复制");
    } catch { setCopied("请手动选择编号复制"); }
  }
  return <details className="task-fold">
    <summary><ShieldCheck size={16} aria-hidden/>工单与权限<span>{order.allowed_tools.length} 个工具</span><ChevronDown size={15} aria-hidden/></summary>
    <dl className="approval-detail-box">
      <div className="approval-kv"><dt>工单编号</dt><dd className="order-id">
        <code>{order.order_id}</code>
        <button type="button" className="orders-link" onClick={copyId}>复制编号</button>
        <span role="status">{copied}</span>
      </dd></div>
      <div className="approval-kv"><dt>执行成员与角色</dt><dd>{order.instance_id} · {roleLabel(order.role_id)}</dd></div>
      <div className="approval-kv"><dt>规格版本与基准快照</dt><dd>v{order.spec_version} / <code>{shortHash(order.base_snapshot)}</code></dd></div>
      <div className="approval-kv"><dt>已返工 / 上限</dt><dd>{order.rework_count} / {order.max_reworks}</dd></div>
      <div className="approval-kv"><dt>授权工具</dt><dd><code>{order.allowed_tools.join(", ") || "无"}</code></dd></div>
      <div className="approval-kv"><dt>允许的执行环境</dt><dd>
        {order.allowed_environments == null ? "按宿主策略限制" : order.allowed_environments.map(env =>
          env === "isolated" ? "隔离环境" : env === "local" ? "本地环境" : env).join("、") || "无"}
      </dd></div>
      <div className="approval-kv order-permissions"><dt>允许的命令</dt><dd>
        {commands == null ? "按宿主策略逐条检查" : commands.length ? <details><summary>查看 {commands.length} 条命令</summary>
          {commands.map((cmd, i) => <code key={i}>{cmd}</code>)}
        </details> : "无"}
      </dd></div>
      <div className="approval-kv order-permissions"><dt>读取范围</dt><dd>
        {order.read_scope == null ? "项目可见文件" : order.read_scope.length ? <details><summary>查看 {order.read_scope.length} 个路径</summary>
          <FileList paths={order.read_scope}/>
        </details> : "无"}
      </dd></div>
      <div className="approval-kv"><dt>前置依赖</dt><dd><code>{order.dependencies.join(", ") || "无"}</code></dd></div>
    </dl>
  </details>;
}

interface DetailProps {
  detail: ProjectDetailResponse;
  order: WorkOrder;
  historical: boolean;
  status: TicketStatus;
  onInspectBot: (id: string) => void;
  onBack: () => void;
}

export function WorkOrderDetail({detail, order, historical, status, onInspectBot, onBack}: DetailProps) {
  const setup = verificationSetup(detail);
  const [latest, ...previous] = detail.deliverables.filter(d => d.order_id === order.order_id).reverse();
  const earlier = latest?.attempt_id && order.attempt_id && latest.attempt_id !== order.attempt_id;
  return <>
    <header className="order-heading">
      <button type="button" className="orders-link orders-back" onClick={onBack}><ArrowLeft size={15} aria-hidden/>返回工单列表</button>
      <BotAvatar roleId={order.role_id} instanceId={order.instance_id} size={40}/>
      <div className="order-identity">
        <div><h2>{memberLabel(order.role_id, order.instance_id)}</h2><OrderState status={status}/></div>
        <p>
          {historical && <span>历史工单</span>}
          <span className="order-instance" title={order.instance_id}>{order.instance_id}</span>
          <span className="order-reference">v{order.spec_version} · <code>{shortHash(order.order_id)}</code></span>
        </p>
      </div>
      <button className="orders-link order-member-log" type="button" onClick={() => onInspectBot(order.instance_id)}>
        <UserRound size={15} aria-hidden/>查看成员记录
      </button>
    </header>
    {order.blocked_reason && (status === "ready" || status === "redispatch" ? <details className="order-previous-error">
      <summary>{status === "redispatch" ? "原工单只读 · 查看上次受阻原因" : setup?.qa === order ?
        setup.label + " · 查看上次受阻原因" : detail.verification_resume?.reason === "report"
        ? "上次 QA 报告无效 · 查看原始错误" : "上次验收未启动 · 查看原始错误"}</summary>
      {order.blocked_reason}
    </details> : <div className="order-issue">
      <strong><CircleAlert size={15} aria-hidden/>{historical ? "历史阻断说明" : "阻断说明"}</strong>
      <ReviewText label="阻断说明" text={order.blocked_reason}/>
    </div>)}
    <div className="order-section-title">
      <h3>任务目标</h3>
      {order.phase && <span>{phaseLabel(order.phase)}阶段</span>}
      <span>{order.max_reworks ? "返工 " + order.rework_count + " / " + order.max_reworks : "未启用返工"}</span>
    </div>
    <TaskContent detail={detail} order={order} orderView={historical ? "history" : "current"}/>
    <OrderInfo order={order}/>
    {latest && <section className="order-delivery">
      <div className="order-section-title">
        <h3>{earlier ? "上次交付" : "最新交付"}</h3><span>快照 <code>{shortHash(latest.result_snapshot)}</code></span>
      </div>
      {(earlier || previous.length > 0) && latest.attempt_id && <code className="order-attempt">{latest.attempt_id}</code>}
      <Submission item={latest}/>
      {previous.length > 0 && <details className="task-fold order-history">
        <summary><History size={16} aria-hidden/>历次交付<span>另有 {previous.length} 次</span><ChevronDown size={15} aria-hidden/></summary>
        {previous.map((item, index) => <section key={item.attempt_id || index}>
          <h4>第 {previous.length - index} 次 · 快照 {shortHash(item.result_snapshot)}</h4>
          {item.attempt_id && <code>{item.attempt_id}</code>}
          <Submission item={item}/>
        </section>)}
      </details>}
    </section>}
  </>;
}
