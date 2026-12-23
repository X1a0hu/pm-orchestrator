import type { ProjectDetailResponse, ProjectEvent } from "../types/api";
import { memberLabel, roleLabel, statusLabel } from "./format";
import { deliveryStage } from "./delivery";

interface Update {
  at: string;
  text: string;
  key: string;
  count: number;
}

const tools: Record<string, string> = {
  read_file: "查看文件", view_file: "查看文件", list_files: "查看目录",
  search_files: "检索代码", grep_search: "检索代码",
  command_execution: "执行命令", run_command: "执行命令",
  write_file: "修改文件", edit_file: "修改文件", write_to_file: "修改文件",
  replace_file_content: "修改文件", file_change: "修改文件",
  test_command: "运行测试", build_command: "构建项目",
};

function turnStart(detail: ProjectDetailResponse) {
  const events = detail.events;
  for (let i = events.length - 1; i >= 0; i--) {
    const e = events[i];
    if (e.event_type === "conversation.started") {
      if (!e.payload.follow_up) return i;
    }
    if (["project.started", "plan.confirmed", "project.resumed", "iteration.planned", "baseline.recheck_started"].includes(e.event_type)) return i;
  }
  return 0;
}

// Build the same transcript on initial load, incremental updates and replay.
// Only public milestones and tool categories are shown. Model deltas are never displayed.
export function activityLog(detail: ProjectDetailResponse, member?: string) {
  const records: Update[] = [];
  const names = new Map(detail.view.work_orders.map(o => [o.instance_id, memberLabel(o.role_id, o.instance_id)]));
  const events = detail.events;
  let start = turnStart(detail);
  if (member) {
    start = events.length - 1;
    while (start >= 0 && !(events[start].actor === member && events[start].event_type === "work.started")) start--;
    if (start < 0) start = turnStart(detail);
  }
  let last: ProjectEvent | undefined;
  let toolCalls = 0, edits = 0, reads = 0;
  for (let i = start; i < events.length; i++) {
    const e = events[i];
    if (member && e.actor !== member) continue;
    last = e;
    const {actor, payload: p, event_type: type} = e;
    const name = actor === "pm" ? "PM" : names.get(actor) ?? roleLabel(actor.replace(/^consult:/, ""));
    function add(text: string, group = type, count = false) {
      const key = actor + "/" + group;
      const prev = records.at(-1);
      if (prev?.key === key) {
        prev.at = e.created_at;
        prev.text = text;
        if (count) prev.count++;
      } else {
        records.push({at: e.created_at, text, key, count: count ? 1 : 0});
      }
    }
    switch (type) {
      case "conversation.started":
        add(p.follow_up ? "PM 正在处理追问" : p.mode === "plan" ? "PM 正在分析需求" : "PM 正在准备回复");
        break;
      case "conversation.indexed": add("已查看项目目录 · " + p.count + " 个文件"); break;
      case "conversation.read":
        reads++;
        add("已读取 " + String(p.path), "reads", true);
        break;
      case "consult.started": add("正在咨询" + name); break;
      case "consult.completed": add(name + "已回复"); break;
      case "consult.limited": add(p.admitted === 0 ? "本轮仅由 PM 回答" : "按设置最多咨询 " + p.admitted + " 位成员"); break;
      case "consult.failed": add(name + "暂时不可用"); break;
      case "conversation.synthesizing": add("PM 正在汇总建议"); break;
      case "conversation.completed": add("PM 已回复"); break;
      case "conversation.error": add("本轮讨论未完成"); break;
      case "conversation.stopped": add("已停止回复"); break;
      case "plan.confirmed": add("已确认计划" + (p.revision ? " v" + p.revision : "")); break;
      case "plan.dispatching": add("PM 正在拆分任务"); break;
      case "plan.dispatch_reused": add("已沿用确认的分工"); break;
      case "plan.dispatch_interrupted": add("派工暂停，已保留计划"); break;
      case "project.started": add("PM 正在分析需求"); break;
      case "project.planning": case "iteration.planned": add("PM 正在整理方案"); break;
      case "project.resumed": add(p.phase === "review" ? "继续评审" : "已从断点恢复"); break;
      case "team.selected": add("已确定分工" + (Array.isArray(p.members) ? " · " + p.members.length + " 名成员" : "")); break;
      case "team.replanning": add("PM 正在核对权限并重新分工"); break;
      case "team.sandboxed": add("已修正沙盒派工，写入范围不变"); break;
      case "team.blocked": add("分工需要调整"); break;
      case "proposal.requested": add(name + "正在准备方案"); break;
      case "proposal.submitted": add(name + "已提交方案"); break;
      case "spec.resolving": add("PM 正在处理评审意见"); break;
      case "spec.resolved": add("PM 已更新方案"); break;
      case "spec.synthesizing": add("PM 正在整合方案"); break;
      case "spec.locked": add("已确定实施范围"); break;
      case "spec.blocked": add("方案评审已暂停"); break;
      case "spec.feedback": add(name + "已提交意见"); break;
      case "spec.review_started": add(name + "开始评审"); break;
      case "baseline.recheck_started": add("正在隔离副本中复测改动前的基线"); break;
      case "baseline.recheck_skipped": add("原始基线无法安全复测，仅核对当前候选"); break;
      case "baseline.completed": add(p.source_run_id ? "基线复测已结束" : "基线检查已结束"); break;
      case "qa.regression": add("已记录候选回归检查结果，等待 QA 报告"); break;
      case "qa.report_retry": add("QA 正在重新生成验收报告，沿用已有检查结果"); break;
      case "work.started": add(name + "开始处理任务"); break;
      case "work.rework": add(name + "正在返工"); break;
      case "work.reverify": case "work.recheck": add(name + "正在复验"); break;
      case "work.finished": add(name + " · " + statusLabel(String(p.status ?? "awaiting_review"))); break;
      case "work.blocked": add(p.failure_kind === "qa_report_invalid" ? "QA 报告未能通过格式校验" : name + "的任务受阻"); break;
      case "work.deferred": add(name + "的任务已暂停"); break;
      case "diff.audited": add("已核对改动" + (Array.isArray(p.changed_files) ? " · " + p.changed_files.length + " 个文件" : "")); break;
      case "approval.requested": add("等待操作审批"); break;
      case "approval.decided": add(p.approved ? "审批已通过" : "操作未获批准"); break;
      case "project.reviewed": add(p.code_accepted ? p.lightweight ? "开发自测通过" : "代码已通过验收" : "已完成评审"); break;
      case "project.completed": add(detail.auto_delivery_enabled ? "研发阶段已完成" : "本轮工作已完成"); break;
      case "project.stopped": add("任务已停止"); break;
      case "project.error": add("本轮未完成"); break;
      case "delivery.progress": add(deliveryStage(String(p.stage)), "delivery-" + p.stage); break;
      case "delivery.failed": add("交付失败"); break;
      case "delivery.completed": add("上线和推送已完成"); break;
      case "harness.activity": {
        const tool = tools[String(p.tool_name)];
        if (tool && ["item.started", "item.completed", "step_update"].includes(String(p.summary))) {
          const ended = p.summary === "item.completed";
          const key = "tool-" + tool;
          const prev = records.at(-1);
          const begin = !ended || prev?.key !== actor + "/" + key;
          if (ended) {
            toolCalls++;
            if (tool === "修改文件") edits++;
          }
          const action = ended ? (tool === "运行测试" ? "测试已结束" : tool === "构建项目" ? "构建已结束" : "已" + tool) : "正在" + tool;
          add(member ? action : name + " · " + action, key, begin);
        } else if (p.summary === "turn.rate_limited") add("模型请求受到限流", "limit");
        else if (p.summary === "turn.timeout") add("模型调用超时", "timeout");
        else if (p.summary === "transport.fallback") add("已切换备用通道", "channel");
        else if (p.summary === "turn.started" && !records.length) add(name + "正在处理请求");
        break;
      }
    }
  }
  return {records, last, start: events[start], toolCalls, edits, reads};
}
