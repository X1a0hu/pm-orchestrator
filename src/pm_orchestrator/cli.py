"""Command-line entry point and deterministic, local-only demonstration runner."""

from __future__ import annotations

import argparse
import json
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from pm_orchestrator import demo_team, models as m
from pm_orchestrator.features import FeatureController
from pm_orchestrator.interfaces import OrchestratorError, PolicyEngineProtocol, WorkspaceManagerProtocol
from pm_orchestrator.orchestrator import PMOrchestrator, create_orchestrator
from pm_orchestrator.registry import RoleRegistry


DEMO_REQUESTS = {
    "button": "把普通按钮文案从“提交”改成“保存”。",
    "contract": "统一前后端列表接口，约定空列表与错误的返回值。",
    "devops": "完成前后端功能，验证候选版本并受控发布。",
    "full_team": "重构用户权限设置页并补齐接口契约、安全审查与使用文档。",
}

_DEMO_STEPS = {
    "project.started": 1, "team": 2,
    "project.planning": 3, "proposal": 3, "spec": 3,
    "batch": 4, "work": 4, "diff": 4, "help": 4, "approval": 4,
    "project.reviewed": 5, "project.completed": 5,
}


class DemoRunner:
    """Scripted member and PM responses used exclusively by the offline scenarios."""

    def __init__(self, scenario: str, workspace: WorkspaceManagerProtocol, policy: PolicyEngineProtocol):
        self.scenario, self.workspace, self.policy = scenario, workspace, policy

    def run_pm_intake(self, *, project_id, user_request, available_roles, workspace_files) -> m.RequirementBrief:
        if self.scenario == 'full_team':
            return demo_team.intake(project_id, user_request)
        simple = self.scenario == "button"
        ids = ["frontend"] if simple else ["backend", "frontend", "qa"]
        members = [m.RoleAssignment(instance_id=name, role_id="qa" if name == "qa" else "implementer",
            deliverable_owner_for=[] if name == "qa" else ["AC1"], write_scope=[f"{name}/**"],
            review_focus=["AC1"] if name == "qa" else [], rationale=f"{name} 负责对应模块交付或验证") for name in ids]
        return m.RequirementBrief(project_id=project_id, user_request=user_request, summary=user_request,
            acceptance_criteria=[m.AcceptanceCriterion(id="AC1", description=user_request,
                verifiable_by="implementer" if simple else "qa")], selected_members=members,
            risk_signals=[{"button": m.RiskCategory.UI_CHANGE, "contract": m.RiskCategory.SHARED_CONTRACT,
                           "devops": m.RiskCategory.CORE_FLOW}[self.scenario]])

    def run_member_proposal(self, *, brief, assignment, role, round_number, prior_notes=None) -> m.Proposal:
        return m.Proposal(instance_id=assignment.instance_id, role_id=role.id, round_number=round_number,
                          design_summary="\n".join(prior_notes or [assignment.rationale]))

    def run_pm_synthesize_spec(self, *, brief, proposals, prior_spec=None, prior_reviews=None, version=1) -> m.UnifiedSpec:
        if self.scenario == 'full_team':
            revision = proposals[0].design_summary.splitlines()[0] if version > 2 and proposals else ''
            return demo_team.synthesize(brief, version, revision)
        contract = self.scenario == "contract"
        owner = "frontend" if self.scenario == "button" else "backend"
        contracts = []
        if contract:
            examples = [m.ContractExample(name="有数据", kind="normal", request_or_input={"query": "known"},
                            expected_output={"status": 200, "items": [1]}),
                        m.ContractExample(name="无结果", kind="error", request_or_input={"query": "absent"},
                            expected_output={"status": 404} if version == 1 else {"status": 200, "items": []})]
            contracts = [m.InterfaceContract(contract_id="items", title="列表查询", provider_instance_id="backend",
                consumer_instance_ids=["frontend"], spec_summary="客户端与服务端共用的查询结果", examples=examples)]
        return m.UnifiedSpec(project_id=brief.project_id, version=version, status=m.SpecStatus.REVIEWING,
            summary=brief.summary, contracts=contracts, acceptance_criteria=brief.acceptance_criteria,
            clauses=[m.SpecClause(clause_id="S1", title="交付约定", owner_instance_id=owner,
                details="按样例实现与验证" if contract else brief.summary, related_criteria_ids=["AC1"])],
            revision_reason="按反馈修订" if prior_spec else "")

    def run_member_spec_review(self, *, spec, assignment, role, round_number) -> m.SpecReview:
        objecting = self.scenario == "contract" and spec.version == 1 and assignment.instance_id == "frontend"
        feedback = m.ClauseFeedback(clause_id="S1", decision="object" if objecting else "approve",
            basis_or_conflict="前端将无结果视为空列表，草案返回 404" if objecting else "验收输入和预期一致",
            consequence="空列表显示为错误" if objecting else "",
            resolution_condition="正常返回 200 和空 items" if objecting else "")
        if self.scenario == 'full_team' and spec.version == 1 and role.id in {'security', 'ui'}:
            issue, impact, fix = {
                'security': ('缺少越权变更样例', '普通成员的写权限边界不清', '明确最小权限边界并补充越权返回 403 的样例'),
                'ui': ('缺少无权限态', '用户无法理解保存失败的原因', '补充禁用保存的交互和 403 错误反馈文案'),
            }[role.id]
            feedback = m.ClauseFeedback(clause_id='S1', decision='object', basis_or_conflict=issue,
                                        consequence=impact, resolution_condition=fix)
        return m.SpecReview(reviewer_instance_id=assignment.instance_id, role_id=role.id,
                            spec_version=spec.version, round_number=round_number, clause_feedbacks=[feedback])

    def run_member_execution(self, *, spec, work_order, role, approvals=None, approval_requests=None):
        order = work_order
        base_files = self.workspace.capture_file_hashes()
        commands, help_requests, evidence = [], [], []
        if order.answer_for:
            return m.Deliverable(order_id=order.order_id, instance_id=order.instance_id, role_id=role.id,
                spec_version=spec.version, base_snapshot=order.base_snapshot, result_snapshot=order.base_snapshot,
                summary="演示答疑只提供本地交付结果，外部事实仍需独立核实"), []
        if self.scenario == 'full_team':
            commands.append(demo_team.execute(self.workspace, spec, order))
        elif role.id == 'security':
            commands.append(m.CommandExecutionRecord(command='检查非预期权限配置变更', exit_code=1,
                                                      stderr_excerpt='演示方案未授权权限配置变更'))
        elif role.id == "implementer":
            path = f"{order.instance_id}/result.txt"
            text = "保存" if self.scenario == "button" else '200 {"items": []}'
            if "另存为" in order.goal:
                text = "另存为"
            self.workspace.write_file(path, text, write_scope=order.write_scope,
                                      shared_file_owners=spec.shared_file_owners, instance_id=order.instance_id)
            commands.append(m.CommandExecutionRecord(command=f"compare {path}",
                exit_code=int(self.workspace.read_file(path) != text), stdout_excerpt=text))
            if self.scenario == "devops" and order.instance_id == "backend":
                help_requests.append(m.HelpRequest(request_id=f"help-{order.order_id}",
                    from_instance_id=order.instance_id, work_order_id=order.order_id,
                    discovered_dependency="候选制品需独立执行生产发布", needed_capability="controlled_release",
                    suggested_role_id="devops", blocks_current_order=False))
        elif role.id == "devops":
            operation = "deploy demo service"
            self.policy.check_operation(project_id=spec.project_id, work_order=order, role=role,
                tool_name="deploy_release", operation=operation, target_environment="production",
                artifact_version=self.workspace.compute_snapshot(), diff_summary="演示制品", impact="仅模拟发布",
                rollback_plan="恢复上个演示版本", approvals=approvals, approval_requests=approval_requests)
            commands.append(m.CommandExecutionRecord(command=operation, environment="production", exit_code=0,
                                                      stdout_excerpt="demo://simulated-release/1"))
        else:
            passed = all(self.workspace.read_file(f"{name}/result.txt") == '200 {"items": []}'
                         for name in ("frontend", "backend"))
            commands.append(m.CommandExecutionRecord(command="compare fixture responses", exit_code=int(not passed)))
        snapshot = self.workspace.compute_snapshot()
        passed = all(c.exit_code == 0 for c in commands)
        deliverable = m.Deliverable(order_id=order.order_id, instance_id=order.instance_id, role_id=role.id,
            spec_version=spec.version, base_snapshot=order.base_snapshot, result_snapshot=snapshot,
            summary="演示工单完成", changed_files=self.workspace.diff_since_snapshot(base_files),
            criteria_claimed=order.criteria_ids, self_check_commands=commands, help_requests=help_requests)
        if role.id in {'security', 'qa'} or self.scenario == "button":
            evidence.append(m.VerificationEvidence(evidence_id=f"check-{uuid4().hex}", project_id=spec.project_id,
                produced_by=order.instance_id, role_id=role.id, snapshot_hash=snapshot, artifact_version=snapshot,
                criteria_ids=order.criteria_ids, passed=passed, summary="核对演示输入输出", commands=commands))
        return deliverable, evidence

    def run_pm_review(self, *, brief, spec, work_orders, deliverables, evidence, diff_findings, current_snapshot):
        statuses = []
        for criterion in spec.acceptance_criteria:
            ids = [e.evidence_id for e in evidence if e.passed and criterion.id in e.criteria_ids]
            statuses.append(m.CriterionStatus(criterion_id=criterion.id,
                            status="verified" if ids else "unverified", evidence_ids=ids))
        return m.ReviewReport(review_id=f"review-{uuid4().hex}", project_id=spec.project_id, spec_version=spec.version,
            snapshot_hash=current_snapshot, verdict="accepted" if all(s.status == "verified" for s in statuses) else "blocked",
            summary="核对演示证据", criteria_statuses=statuses)

    def run_pm_incremental_analysis(self, *, brief, spec, feedback, available_roles, workspace_files):
        affected = {'ui', 'frontend', 'security', 'qa', 'docs'} if self.scenario == 'full_team' else {'frontend', 'qa'}
        members = [a for a in brief.selected_members if a.instance_id in affected]
        criteria = [c.id for c in spec.acceptance_criteria]
        return m.IncrementalPlan(feedback=feedback, summary="更新前端并复查受影响行为", affected_roles=members,
                                 affected_criteria_ids=criteria, regression_criteria_ids=criteria,
                                 needs_spec_revision=True, spec_revision_reason=feedback)


def _demo(scenario: str) -> int:
    from pm_orchestrator.policy import PolicyEngine
    from pm_orchestrator.state import StateStore
    from pm_orchestrator.workspace import WorkspaceManager

    for name in DEMO_REQUESTS if scenario == "all" else [scenario]:
        print(f"\n{name} · 离线演示（临时文件与模拟发布）")
        with TemporaryDirectory(prefix="pm-demo-") as directory, StateStore(":memory:") as store:
            workspace, policy = WorkspaceManager(directory), PolicyEngine()
            pm = PMOrchestrator(RoleRegistry.load_default(), store, policy, workspace, DemoRunner(name, workspace, policy))
            view = pm.start_project(DEMO_REQUESTS[name], project_id=name)
            if view.pending_approvals:
                print(f"模拟人工审批前　{view.status}  code_accepted={view.code_accepted}  "
                      f"deployed_to_production={view.deployed_to_production}")
                view = pm.approve_and_resume(name, view.pending_approvals[0].approval_id, approved=True, approver="demo")
            step = 1
            for event in store.list_events(name):
                # New activity events inherit the current phase until a known transition.
                group = event.event_type.partition(".")[0]
                step = _DEMO_STEPS.get(event.event_type, _DEMO_STEPS.get(group, step))
                print(f"[{step}/5] {event.event_type} ({event.actor}) {json.dumps(event.payload, ensure_ascii=False)}")
            print(f"{view.status}  code_accepted={view.code_accepted}  deployed_to_production={view.deployed_to_production}")
            if view.status != "completed":
                return 1
    return 0


def _model_config(args, saved: m.ProjectHarnessConfig | None = None) -> m.ProjectHarnessConfig:
    from pm_orchestrator.cross_review import model_key

    config = saved.model_copy(deep=True) if saved else m.ProjectHarnessConfig()
    if getattr(args, "backend", None):
        config = m.ProjectHarnessConfig(default_backend=args.backend)
    if getattr(args, "model", None):
        config.default_model = args.model.strip()
    if args.review_model is not None or args.review_backend:
        if not model_key(args.review_model or ""):
            raise OrchestratorError("请使用 --review-model 指定明确的复核模型")
        binding = m.RoleHarnessBinding(backend=args.review_backend or config.default_backend,
                                       model=args.review_model.strip())
        config.role_bindings.update({key: binding for key in ("qa", "security", "review")})
    return config


def _existing_project(args, root: Path):
    from pm_orchestrator.policy import PolicyEngine
    from pm_orchestrator.project_session import WorkspacePaths, approval_scope, requires_plan
    from pm_orchestrator.state import StateStore
    from pm_orchestrator.workspace import WorkspaceManager

    pid = args.project_id
    path = root / ".pm-agent" / "state.db"
    if not path.is_file() or path.resolve() != path:
        raise OrchestratorError(f"工作区缺少有效的项目数据库 {path}")
    with StateStore(path) as store, ExitStack() as resources:
        if getattr(args, "primary", False):
            pid = store.primary_project_id(str(root))
            if not pid:
                raise OrchestratorError("当前工作区还没有主会话，请先在工作台设置")
            WorkspacePaths().project(root, pid, store.get_project_meta(pid))
        if args.command == "status":
            return store.get_project_view(pid)
        if args.command == "spec":
            spec = store.get_latest_spec(pid)
            if spec is None:
                raise OrchestratorError(f"项目 {pid} 尚无方案")
            return spec

        meta = store.get_project_meta(pid)
        if meta["session_state"] != "active":
            raise OrchestratorError("会话已关闭，请先恢复会话")
        target = WorkspacePaths().project(root, pid, meta)
        flow = store.workflow(pid)
        if args.command == "iterate" and requires_plan(meta, flow):
            raise OrchestratorError(f"请在 Web 工作台切换到 {root}，打开会话 {pid}，选择“规划下一版”并确认计划")
        if args.command == "review" and (meta["mode"] != "live" or requires_plan(meta, flow)):
            raise OrchestratorError("此命令仅复核原生 CLI 项目。Web 会话请在工作台切换复核模型并继续。")
        scope = approval_scope(meta, flow) if args.command == "approve" else None
        if meta["mode"] == "demo":
            workspace, policy = WorkspaceManager(target), PolicyEngine()
            registry = RoleRegistry.load_default([target.parents[2] / ".pm-agent" / "roles"])
            runner = DemoRunner(meta["demo_scenario"], workspace, policy)
            pm = PMOrchestrator(registry, store, policy, workspace, runner)
        else:
            config = meta["harness_config"]
            if args.command in {"iterate", "review"}:
                config = _model_config(args, config)
                if args.command == "iterate":
                    store.set_project_meta(pid, harness_config=config)
            pm = create_orchestrator(target, store=store, config_root=root,
                                     env_file=args.env_file, harness_config=config)
            resources.callback(pm.runner.close)
        with pm.workspace.lock:
            if args.command == "review":
                from pm_orchestrator.recovery import pending_model_review, retry_model_review

                detail = store.get_project_detail(pid)
                orders = pending_model_review(detail, pm.workspace.compute_snapshot(), native=True)
                if orders is None:
                    raise OrchestratorError("没有因模型冲突暂停的复核，或候选版本已变化")
                retry_model_review(pm, detail, orders, save_config=True)
                return pm.get_status(pid)
            if args.command == "approve":
                import os
                from pm_orchestrator.approvals import cli_actor
                pm.workspace.authorized_scope = scope
                return pm.approve_and_resume(pid, args.approval_id, approved=not args.reject,
                    approver=cli_actor(), approval_token=os.getenv("PM_APPROVER_TOKEN", ""), reason=args.reason)
            return pm.iterate(pid, args.feedback)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="pm-orchestrator", description="项目经理 Agent · 五步研发协作")
    commands = parser.add_subparsers(dest="command", required=True)
    for name, help_text in (("harnesses", "检测执行后端"), ("roles", "列出角色插件"), ("start", "从需求开始项目"), ("status", "查看状态与待审批事项"),
                            ("spec", "查看最新方案"), ("approve", "审批受控操作并恢复"), ("iterate", "发起增量迭代"),
                            ("review", "换用独立模型继续验收已提交的候选版本")):
        sub = commands.add_parser(name, help=help_text)
        sub.add_argument("--workspace", type=Path, default=Path.cwd(), help="项目工作区目录")
        if name in {"start", "iterate"}:
            sub.add_argument("--backend", choices=list(m.HarnessBackend), type=m.HarnessBackend)
            sub.add_argument("--model", help="项目默认模型")
        if name in {"start", "iterate", "review"}:
            sub.add_argument("--review-backend", choices=list(m.HarnessBackend), type=m.HarnessBackend)
            sub.add_argument("--review-model", required=name == "review", help="QA、安全与 PM 终审使用的独立模型")
        if name in {"start", "approve", "iterate", "harnesses", "review"}:
            sub.add_argument("--env-file", type=Path, help="OpenAI 或第三方兼容 API 的环境配置文件")
        if name == "start":
            sub.add_argument("request", help="需求描述")
            sub.add_argument("--project-id")
            sub.add_argument("--intent", type=m.ChangeIntent, choices=list(m.ChangeIntent))
        elif name in {"status", "spec"}:
            target = sub.add_mutually_exclusive_group(required=True)
            target.add_argument("project_id", nargs="?")
            target.add_argument("--primary", action="store_true", help="查看此工作区的主会话")
        elif name not in {"roles", "harnesses"}:
            sub.add_argument("project_id")
        if name == "approve":
            sub.add_argument("approval_id")
            sub.add_argument("--approver", help="兼容旧命令，实际审批人由个人令牌或操作系统账号确定")
            sub.add_argument("--reject", action="store_true")
            sub.add_argument("--reason", default="")
        if name == "iterate":
            sub.add_argument("feedback")
    serve = commands.add_parser('serve', help='启动 Web API 与进度看板')
    serve.add_argument('--workspace', type=Path, default=Path.cwd())
    serve.add_argument('--host', default='127.0.0.1')
    serve.add_argument('--port', type=int, default=8765)
    serve.add_argument('--env-file', type=Path)
    serve.add_argument('--static-dir', type=Path)
    serve.add_argument('--auth-token', help='Web 访问 Token（也可通过环境变量 PM_AUTH_TOKEN 设置）')
    serve.add_argument('--auth-token-file', type=Path, help='读取或自动持久化随机访问 Token 的文件路径')
    serve.add_argument('--auto-token', action='store_true', help='未配置 Token 时自动生成并持久化随机访问 Token')
    demo = commands.add_parser("demo", help="离线运行四条黄金场景，无需 API Key")
    demo.add_argument("--scenario", choices=["all", *DEMO_REQUESTS], default="all")
    args = parser.parse_args(argv)
    try:
        if args.command == "demo":
            return _demo(args.scenario)
        root = args.workspace.resolve()
        if args.command == "harnesses":
            from pm_orchestrator.harnesses import probe_all_harnesses
            print(json.dumps([s.model_dump() for s in probe_all_harnesses(root, args.env_file)],
                             ensure_ascii=False, indent=2))
            return 0
        if args.command == 'serve':
            import uvicorn
            from pm_orchestrator.server import create_app

            app = create_app(root, env_file=args.env_file, static_dir=args.static_dir,
                             auth_token=args.auth_token, auth_token_file=args.auth_token_file, auto_token=args.auto_token)
            # Bound open SSE connections so lifespan shutdown can drain the project workers.
            uvicorn.run(app, host=args.host, port=args.port, timeout_graceful_shutdown=5)
            return 0
        if args.command == "roles":
            features = FeatureController(root).settings
            for role in RoleRegistry.load_default(
                [root / ".pm-agent" / "roles"], disabled_roles=features.disabled_roles
            ).list_roles():
                print(f"{role.id}\t{role.name}\t{', '.join(role.capabilities)}")
            return 0
        if args.command == "start":
            config = _model_config(args)
            pm = create_orchestrator(root, env_file=args.env_file, harness_config=config)
            with pm.store, ExitStack() as resources:
                resources.callback(pm.runner.close)
                result = pm.start_project(args.request, project_id=args.project_id, change_intent=args.intent)
        else:
            result = _existing_project(args, root)
        print(result.model_dump_json(indent=2))
    except (OrchestratorError, OSError, ValueError) as exc:
        parser.exit(1, f"{parser.prog}: {exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
