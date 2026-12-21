"""Full-stack end-to-end tests wiring real Registry, PolicyEngine, StateStore, Workspace, Runner, and Orchestrator."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from pm_orchestrator.interfaces import LLMChatResponse, ToolCallRequest
from pm_orchestrator.models import (
    AcceptanceCriterion,
    AuditVerdict,
    ClauseFeedback,
    CommandExecutionRecord,
    ContractExample,
    CriterionStatus,
    ExternalOpStatus,
    HelpRequest,
    InterfaceContract,
    ProjectHarnessConfig,
    Proposal,
    RequirementBrief,
    ReviewDecision,
    ReviewReport,
    RiskCategory,
    RoleAssignment,
    SpecClause,
    SpecReview,
    SpecStatus,
    UnifiedSpec,
)
from pm_orchestrator.orchestrator import create_orchestrator


SCRIPTED_MODELS = ProjectHarnessConfig(default_model="fixture-writer", role_bindings={
    "qa": {"backend": "custom_api", "model": "fixture-reviewer"},
    "pm": {"backend": "custom_api", "model": "fixture-reviewer"},
})


class _ContractScenarioLLM:
    """Deterministic fake LLM driving real AgentRunner tool calls for Scenario 2."""

    def __init__(self) -> None:
        self.tool_turns: dict[str, int] = {}

    def complete_json(
        self,
        messages: list[dict[str, Any]],
        schema: type,
        *,
        model: str | None = None,
        temperature: float = 0.2,
    ) -> Any:
        payload = json.loads(messages[-1]["content"])
        name = schema.__name__

        if name == "RequirementBrief":
            pid = payload["project_id"]
            return schema.model_validate(
                RequirementBrief(
                    project_id=pid,
                    user_request=payload["user_request"],
                    summary="新增跨前后端的条目查询接口与列表页展示",
                    acceptance_criteria=[
                        AcceptanceCriterion(
                            id="AC1",
                            description="空列表返回 200 与空数组，非法筛选返回 422",
                            verifiable_by="qa",
                        )
                    ],
                    risk_signals=[RiskCategory.SHARED_CONTRACT, RiskCategory.CORE_FLOW],
                    selected_members=[
                        RoleAssignment(
                            instance_id="implementer-backend",
                            role_id="implementer",
                            deliverable_owner_for=["AC1"],
                            write_scope=["backend/**"],
                            rationale="负责接口实现",
                        ),
                        RoleAssignment(
                            instance_id="implementer-frontend",
                            role_id="implementer",
                            deliverable_owner_for=["AC1"],
                            write_scope=["frontend/**"],
                            rationale="负责前端消费",
                        ),
                        RoleAssignment(
                            instance_id="qa",
                            role_id="qa",
                            review_focus=["AC1"],
                            write_scope=["tests/**"],
                            rationale="独立集成验证",
                        ),
                    ],
                ).model_dump()
            )

        if name == "Proposal":
            assignment = payload["assignment"]
            instance_id = assignment["instance_id"]
            contracts = []
            if instance_id == "implementer-backend":
                contracts = [
                    InterfaceContract(
                        contract_id="API-ITEMS",
                        title="GET /items",
                        provider_instance_id="implementer-backend",
                        consumer_instance_ids=["implementer-frontend"],
                        spec_summary="按 tag 查询条目列表",
                        examples=[
                            ContractExample(
                                name="正常有数据",
                                kind="normal",
                                request_or_input={"tag": "ai"},
                                expected_output={"status": 200, "items": ["note-1"]},
                            ),
                            ContractExample(
                                name="无匹配结果初稿404",
                                kind="error",
                                request_or_input={"tag": "missing"},
                                expected_output={"status": 404, "error": "not_found"},
                            ),
                        ],
                    )
                ]
            return schema.model_validate(
                Proposal(
                    instance_id=instance_id,
                    role_id=assignment["role_id"],
                    round_number=payload["round_number"],
                    design_summary=f"{instance_id} 方案草案",
                    proposed_contracts=contracts,
                    suggested_write_scope=assignment["write_scope"],
                ).model_dump()
            )

        if name == "UnifiedSpec":
            version = payload["version"]
            brief = payload["brief"]
            error_example = (
                ContractExample(
                    name="无匹配返回404",
                    kind="error",
                    request_or_input={"tag": "missing"},
                    expected_output={"status": 404, "error": "not_found"},
                )
                if version == 1
                else ContractExample(
                    name="非法过滤条件返回422，无匹配返回200空列表",
                    kind="error",
                    request_or_input={"tag": ""},
                    expected_output={"status": 422, "error": "invalid_tag"},
                )
            )
            return schema.model_validate(
                UnifiedSpec(
                    project_id=brief["project_id"],
                    version=version,
                    status=SpecStatus.REVIEWING,
                    summary=f"统一方案 v{version}",
                    clauses=[
                        SpecClause(
                            clause_id="C-API",
                            title="条目查询接口语义",
                            owner_instance_id="implementer-backend",
                            required_reviewers=["implementer-frontend", "qa"],
                            details="关联契约 API-ITEMS",
                            related_criteria_ids=["AC1"],
                        )
                    ],
                    contracts=[
                        InterfaceContract(
                            contract_id="API-ITEMS",
                            title="GET /items",
                            provider_instance_id="implementer-backend",
                            consumer_instance_ids=["implementer-frontend"],
                            spec_summary="按 tag 查询条目列表",
                            examples=[
                                ContractExample(
                                    name="正常查询",
                                    kind="normal",
                                    request_or_input={"tag": "ai"},
                                    expected_output={"status": 200, "items": ["note-1"]},
                                ),
                                error_example,
                            ],
                        )
                    ],
                    acceptance_criteria=brief["acceptance_criteria"],
                    revision_reason="响应前端对 404 语义的异议，统一为 200 空列表 + 422 非法参数" if version > 1 else "",
                ).model_dump()
            )

        if name == "SpecReview":
            reviewer = payload["reviewer_instance_id"]
            version = payload["spec_version"]
            if reviewer == "implementer-frontend" and version == 1:
                feedback = ClauseFeedback(
                    clause_id="C-API",
                    decision=ReviewDecision.OBJECT,
                    basis_or_conflict="空结果返回 404 会触发前端全局错误态",
                    consequence="筛选无匹配条目时页面报错而非展示空状态",
                    resolution_condition="改为 200 空数组，并将 422 留给非法 tag 参数",
                )
            else:
                feedback = ClauseFeedback(
                    clause_id="C-API",
                    decision=ReviewDecision.APPROVE,
                    basis_or_conflict=f"已核对 v{version} 正常与异常样例",
                )
            return schema.model_validate(
                SpecReview(
                    reviewer_instance_id=reviewer,
                    role_id=payload["role_id"],
                    spec_version=version,
                    round_number=payload["round_number"],
                    clause_feedbacks=[feedback],
                ).model_dump()
            )

        if name == "_ExecutionReport":
            order = payload["work_order"]
            commands = payload["commands"]
            passed = all(c["exit_code"] == 0 for c in commands) if commands else True
            return schema.model_validate(
                {
                    "summary": f"{order['instance_id']} 已完成工单",
                    "criteria_claimed": order["criteria_ids"],
                    "help_requests": [],
                    "unresolved_issues": [],
                    "verification_passed": passed,
                    "test_cases": ["test_empty_list_and_invalid_tag"] if order["role_id"] == "qa" else [],
                    "expected_vs_actual": "预期 200/422，实测一致" if passed else "实测失败",
                }
            )

        if name == "ReviewReport":
            fresh_ids = [
                ev["evidence_id"]
                for ev in payload["evidence"]
                if not ev["stale"] and ev["passed"] and ev["snapshot_hash"] == payload["current_snapshot"]
            ]
            return schema.model_validate(
                ReviewReport(
                    review_id="rev-e2e-1",
                    project_id=payload["brief"]["project_id"],
                    spec_version=payload["spec"]["version"],
                    snapshot_hash=payload["current_snapshot"],
                    verdict=AuditVerdict.ACCEPTED,
                    summary="所有强制验收项已由当前快照下的 QA 证据验证通过",
                    criteria_statuses=[
                        CriterionStatus(criterion_id="AC1", status="verified", evidence_ids=fresh_ids)
                    ],
                    code_accepted=True,
                    deployed_to_production=False,
                ).model_dump()
            )

        raise AssertionError(f"Unexpected schema {name}")

    def chat_with_tools(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        *,
        model: str | None = None,
        temperature: float = 0.2,
    ) -> LLMChatResponse:
        context = json.loads(messages[1]["content"])
        order = context["work_order"]
        instance_id = order["instance_id"]
        turn = self.tool_turns.get(order["order_id"], 0)
        self.tool_turns[order["order_id"]] = turn + 1

        if turn > 0:
            return LLMChatResponse(content="已完成工具执行。")

        if instance_id == "implementer-backend":
            code = (
                "def query_items(tag: str) -> dict:\n"
                "    if not tag:\n"
                "        return {'status': 422, 'error': 'invalid_tag'}\n"
                "    data = {'ai': ['note-1']}\n"
                "    return {'status': 200, 'items': data.get(tag, [])}\n"
            )
            return LLMChatResponse(
                tool_calls=[
                    ToolCallRequest(
                        id="call-be",
                        name="write_file",
                        arguments={"relative_path": "backend/api.py", "content": code},
                    )
                ]
            )
        if instance_id == "implementer-frontend":
            code = (
                "from backend.api import query_items\n\n"
                "def render_tag(tag: str) -> str:\n"
                "    res = query_items(tag)\n"
                "    if res['status'] == 422:\n"
                "        return 'INVALID'\n"
                "    return 'EMPTY' if not res['items'] else ','.join(res['items'])\n"
            )
            return LLMChatResponse(
                tool_calls=[
                    ToolCallRequest(
                        id="call-fe",
                        name="write_file",
                        arguments={"relative_path": "frontend/view.py", "content": code},
                    )
                ]
            )
        if instance_id == "qa":
            py = sys.executable
            check_cmd = (
                f'"{py}" -c "import sys; sys.path.insert(0, \'.\'); '
                "from frontend.view import render_tag; "
                "assert render_tag('ai') == 'note-1'; "
                "assert render_tag('missing') == 'EMPTY'; "
                "assert render_tag('') == 'INVALID'; "
                "print('QA_OK')\""
            )
            return LLMChatResponse(
                tool_calls=[
                    ToolCallRequest(
                        id="call-qa",
                        name="run_command",
                        arguments={"command": check_cmd, "target_environment": "isolated"},
                    )
                ]
            )
        return LLMChatResponse(content="done")


class _DevOpsApprovalScenarioLLM:
    """Deterministic fake LLM driving mid-run DevOps support + production approval gate."""

    def __init__(self) -> None:
        self.tool_turns: dict[str, int] = {}

    def complete_json(
        self,
        messages: list[dict[str, Any]],
        schema: type,
        *,
        model: str | None = None,
        temperature: float = 0.2,
    ) -> Any:
        payload = json.loads(messages[-1]["content"])
        name = schema.__name__

        if name == "RequirementBrief":
            pid = payload["project_id"]
            return schema.model_validate(
                RequirementBrief(
                    project_id=pid,
                    user_request=payload["user_request"],
                    summary="实现服务并上线生产",
                    acceptance_criteria=[
                        AcceptanceCriterion(id="AC1", description="服务代码通过测试并完成受控发布", verifiable_by="qa")
                    ],
                    risk_signals=[RiskCategory.CORE_FLOW],
                    selected_members=[
                        RoleAssignment(
                            instance_id="implementer-backend",
                            role_id="implementer",
                            deliverable_owner_for=["AC1"],
                            write_scope=["backend/**"],
                            rationale="后端代码",
                        ),
                        RoleAssignment(
                            instance_id="implementer-frontend",
                            role_id="implementer",
                            deliverable_owner_for=["AC1"],
                            write_scope=["frontend/**"],
                            rationale="前端代码",
                        ),
                        RoleAssignment(
                            instance_id="qa",
                            role_id="qa",
                            review_focus=["AC1"],
                            write_scope=["tests/**"],
                            rationale="集成验收",
                        ),
                    ],
                ).model_dump()
            )

        if name == "Proposal":
            assignment = payload["assignment"]
            return schema.model_validate(
                Proposal(
                    instance_id=assignment["instance_id"],
                    role_id=assignment["role_id"],
                    round_number=payload["round_number"],
                    design_summary="标准实现",
                    suggested_write_scope=assignment["write_scope"],
                ).model_dump()
            )

        if name == "UnifiedSpec":
            brief = payload["brief"]
            return schema.model_validate(
                UnifiedSpec(
                    project_id=brief["project_id"],
                    version=payload["version"],
                    status=SpecStatus.REVIEWING,
                    summary="服务方案 v1",
                    clauses=[
                        SpecClause(
                            clause_id="C1",
                            title="核心服务",
                            owner_instance_id="implementer-backend",
                            required_reviewers=["qa"],
                            details="实现并通过测试",
                            related_criteria_ids=["AC1"],
                        )
                    ],
                    acceptance_criteria=brief["acceptance_criteria"],
                ).model_dump()
            )

        if name == "SpecReview":
            return schema.model_validate(
                SpecReview(
                    reviewer_instance_id=payload["reviewer_instance_id"],
                    role_id=payload["role_id"],
                    spec_version=payload["spec_version"],
                    round_number=payload["round_number"],
                    clause_feedbacks=[
                        ClauseFeedback(
                            clause_id="C1",
                            decision=ReviewDecision.APPROVE,
                            basis_or_conflict="可测试",
                        )
                    ],
                ).model_dump()
            )

        if name == "_ExecutionReport":
            order = payload["work_order"]
            help_requests = []
            if order["instance_id"] == "implementer-backend":
                help_requests = [
                    HelpRequest(
                        request_id="help-devops-1",
                        from_instance_id="implementer-backend",
                        work_order_id=order["order_id"],
                        discovered_dependency="需要生产部署发布",
                        needed_capability="controlled_release",
                        suggested_role_id="devops",
                        blocks_current_order=False,
                    )
                ]
            commands = payload["commands"]
            passed = all(c["exit_code"] == 0 for c in commands) if commands else True
            return schema.model_validate(
                {
                    "summary": f"{order['instance_id']} 完成",
                    "criteria_claimed": order["criteria_ids"],
                    "help_requests": [h.model_dump() for h in help_requests],
                    "unresolved_issues": [],
                    "verification_passed": passed,
                    "test_cases": ["e2e_check"] if order["role_id"] in {"qa", "devops"} else [],
                    "expected_vs_actual": "通过" if passed else "失败",
                }
            )

        if name == "ReviewReport":
            fresh_ids = [
                ev["evidence_id"]
                for ev in payload["evidence"]
                if not ev["stale"] and ev["passed"] and ev["snapshot_hash"] == payload["current_snapshot"]
            ]
            has_blocked_release = any(
                o["role_id"] == "devops" and o["status"] == "blocked" for o in payload["work_orders"]
            )
            return schema.model_validate(
                ReviewReport(
                    review_id=f"rev-{len(fresh_ids)}",
                    project_id=payload["brief"]["project_id"],
                    spec_version=payload["spec"]["version"],
                    snapshot_hash=payload["current_snapshot"],
                    verdict=AuditVerdict.BLOCKED if has_blocked_release else AuditVerdict.ACCEPTED,
                    summary="代码已通过 QA，等待生产审批" if has_blocked_release else "代码验收与受控发布均已完成",
                    criteria_statuses=[
                        CriterionStatus(criterion_id="AC1", status="verified", evidence_ids=fresh_ids)
                    ],
                    blocking_reasons=[o["blocked_reason"] for o in payload["work_orders"]
                                      if o["role_id"] == "devops" and o["status"] == "blocked"],
                    code_accepted=True,
                    deployed_to_production=not has_blocked_release,
                ).model_dump()
            )

        raise AssertionError(f"Unexpected schema {name}")

    def chat_with_tools(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        *,
        model: str | None = None,
        temperature: float = 0.2,
    ) -> LLMChatResponse:
        context = json.loads(messages[1]["content"])
        order = context["work_order"]
        key = f"{order['order_id']}:{len(context.get('approved_operations', []))}"
        turn = self.tool_turns.get(key, 0)
        self.tool_turns[key] = turn + 1
        if turn > 0:
            return LLMChatResponse(content="done")

        if order["instance_id"] == "implementer-backend":
            return LLMChatResponse(
                tool_calls=[
                    ToolCallRequest(
                        id="c-be",
                        name="write_file",
                        arguments={"relative_path": "backend/service.py", "content": "OK = True\n"},
                    )
                ]
            )
        if order["instance_id"] == "implementer-frontend":
            return LLMChatResponse(
                tool_calls=[
                    ToolCallRequest(
                        id="c-fe",
                        name="write_file",
                        arguments={"relative_path": "frontend/app.py", "content": "READY = True\n"},
                    )
                ]
            )
        if order["role_id"] == "qa":
            py = sys.executable
            return LLMChatResponse(
                tool_calls=[
                    ToolCallRequest(
                        id="c-qa",
                        name="run_command",
                        arguments={
                            "command": f'"{py}" -c "from backend.service import OK; from frontend.app import READY; assert OK and READY"',
                            "target_environment": "isolated",
                        },
                    )
                ]
            )
        if order["role_id"] == "devops":
            return LLMChatResponse(
                tool_calls=[
                    ToolCallRequest(
                        id="c-deploy",
                        name="deploy_release",
                        arguments={
                            "operation": "deploy prod service",
                            "target_environment": "production",
                            "artifact_version": context["base_snapshot"],
                            "diff_summary": "发布后端与前端服务",
                            "impact": "滚动更新生产实例",
                            "rollback_plan": "kubectl rollout undo",
                        },
                    )
                ]
            )
        return LLMChatResponse(content="done")


def test_full_stack_contract_negotiation_and_real_qa_execution(tmp_path: Path) -> None:
    orch = create_orchestrator(tmp_path, harness_config=SCRIPTED_MODELS, llm=_ContractScenarioLLM())
    view = orch.start_project("跨前后端新增按 tag 查询条目接口与展示页", project_id="proj-e2e-contract")

    assert view.status == "completed"
    assert view.current_spec_version == 2
    assert view.code_accepted is True
    assert view.deployed_to_production is False
    assert (tmp_path / "backend" / "api.py").is_file()
    assert (tmp_path / "frontend" / "view.py").is_file()
    assert (tmp_path / ".pm-agent" / "state.db").is_file()

    spec = orch.store.get_latest_spec("proj-e2e-contract")
    assert spec is not None and spec.status == SpecStatus.LOCKED
    fresh_ev = orch.store.list_evidence("proj-e2e-contract", only_fresh=True, snapshot_hash=view.current_snapshot)
    assert any(ev.role_id == "qa" and ev.passed and "QA_OK" in ev.commands[0].stdout_excerpt for ev in fresh_ev)


def test_full_stack_midrun_devops_help_and_production_approval_resume(tmp_path: Path) -> None:
    release_calls: list[dict[str, Any]] = []

    def release_executor(**kwargs: Any) -> CommandExecutionRecord:
        release_calls.append(kwargs)
        return CommandExecutionRecord(
            command=kwargs["operation"],
            exit_code=0,
            stdout_excerpt=f"release-id-001:{kwargs['artifact_version'][:8]}",
            environment=kwargs["target_environment"],
        )

    orch = create_orchestrator(tmp_path, harness_config=SCRIPTED_MODELS, llm=_DevOpsApprovalScenarioLLM(), release_executor=release_executor)
    paused = orch.start_project("实现服务并发布上线", project_id="proj-e2e-devops")

    assert paused.status == "waiting_approval"
    assert paused.code_accepted is True
    assert paused.deployed_to_production is False
    assert len(paused.pending_approvals) == 1
    assert release_calls == []
    # Frontend work was not blocked when DevOps stopped for approval
    assert (tmp_path / "frontend" / "app.py").is_file()
    assert (tmp_path / "backend" / "service.py").is_file()

    # Simulate process restart with a brand new orchestrator pointing to the same workspace & SQLite DB
    restarted = create_orchestrator(tmp_path, harness_config=SCRIPTED_MODELS, llm=_DevOpsApprovalScenarioLLM(), release_executor=release_executor)
    approval = paused.pending_approvals[0]
    resumed = restarted.approve_and_resume(
        "proj-e2e-devops",
        approval.approval_id,
        approved=True,
        approver="release-owner",
        reason="已核对变更与回滚预案",
    )

    assert resumed.status == "completed"
    assert resumed.code_accepted is True
    assert resumed.deployed_to_production is True
    assert len(release_calls) == 1
    ops = restarted.store.list_external_operations("proj-e2e-devops")
    assert len(ops) == 1 and ops[0].status == ExternalOpStatus.CONFIRMED_SUCCEEDED


class _BrownfieldLLM(_ContractScenarioLLM):
    def __init__(self, *, pause=False, drift=None):
        super().__init__()
        self.pause = pause
        self.drift = drift
        self.explored = set()
        self.reviews = []

    def complete_json(self, messages, schema, **kwargs):
        payload = json.loads(messages[-1]["content"])
        assert "DO_NOT_SEND" not in str(messages)
        if schema in (RequirementBrief, Proposal) and "exploration_transcript" in payload:
            transcript = payload["exploration_transcript"]
            assert "query_items" in transcript[0]["content"] and "Sensitive" in transcript[1]["content"]
            assert "Python" in payload["repository_context"]["detected_stack"]
            self.explored.add(payload.get("assignment", {}).get("instance_id", "pm"))
        if schema is ReviewReport:
            self.reviews.append(payload)
            if self.drift:
                self.drift.write_text("drift")
        result = super().complete_json(messages, schema, **kwargs)
        if schema is ReviewReport:
            result.review_id += str(len(self.reviews))
        return result

    def chat_with_tools(self, messages, tools=None, **kwargs):
        context = json.loads(messages[1]["content"])
        names = {t["function"]["name"] for t in tools}
        if len(messages) > 2:
            return LLMChatResponse(content="done")
        if "work_order" not in context:
            assert names <= {"list_files", "read_file", "search_files", "diff_file"}
            calls = [ToolCallRequest(id="find", name="search_files", arguments={"query": "query_items"}),
                     ToolCallRequest(id="deny", name="read_file", arguments={"relative_path": ".env"})]
        elif context["work_order"]["instance_id"] == "implementer-backend":
            command = ToolCallRequest(id="check", name="run_command",
                arguments={"command": "echo approved", "target_environment": "production"})
            if context["approved_operations"]:
                calls = [command, ToolCallRequest(id="second", name="write_file",
                         arguments={"relative_path": "backend/note.txt", "content": "after approval\n"})]
            else:
                assert "edit_file" in names
                calls = [ToolCallRequest(id="fix", name="edit_file", arguments={
                    "relative_path": "backend/api.py", "edits": [{"target": "return 404", "replacement": "return 200"}]}),
                    ToolCallRequest(id="diff", name="diff_file", arguments={"relative_path": "backend/api.py"})]
                if self.pause:
                    calls.append(command)
        elif context["work_order"]["role_id"] == "qa":
            calls = [ToolCallRequest(id="test", name="run_command",
                     arguments={"command": f'"{sys.executable}" -m pytest -q tests'})]
        else:
            calls = []
        return LLMChatResponse(tool_calls=calls)


def _seed_package(root):
    (root / "backend").mkdir()
    (root / "backend/__init__.py").write_text("from .api import query_items\n")
    (root / "backend/api.py").write_text("def query_items():\n    return 404\n")
    (root / ".env").write_text("TOKEN=DO_NOT_SEND")
    (root / "tests").mkdir()
    (root / "tests/test_api.py").write_text(
        "from backend import query_items\n\ndef test_query():\n    assert query_items() == 200\n")


def test_brownfield_explore_edit_real_pytest_and_patch(tmp_path):
    _seed_package(tmp_path)
    llm = _BrownfieldLLM()
    orch = create_orchestrator(tmp_path, harness_config=SCRIPTED_MODELS, llm=llm)
    view = orch.start_project("修复已有查询接口的空列表状态码", project_id="brown")
    assert view.code_accepted and view.status == "completed"
    assert llm.explored == {"pm", "implementer-backend", "implementer-frontend"}
    review = llm.reviews[-1]
    assert "exploration_transcript" not in review
    assert "1 passed" in review["evidence"][0]["commands"][0]["stdout_excerpt"]
    assert review["changeset"]["result_snapshot"] == view.current_snapshot
    assert "-    return 404\n+    return 200" in review["changeset"]["patches"][0]["unified_diff"]
    assert all(order.phase for order in orch.store.list_work_orders("brown"))


def test_brownfield_restart_restores_first_attempt(tmp_path):
    _seed_package(tmp_path)
    llm = _BrownfieldLLM(pause=True)
    orch = create_orchestrator(tmp_path, harness_config=SCRIPTED_MODELS, llm=llm)
    initial = orch.workspace.compute_snapshot()
    paused = orch.start_project("修复已有查询接口", project_id="resume")
    assert paused.status == "waiting_approval"
    restarted = create_orchestrator(tmp_path, harness_config=SCRIPTED_MODELS, llm=llm)
    view = restarted.approve_and_resume("resume", paused.pending_approvals[0].approval_id,
                                       approved=True, approver="owner")
    assert view.status == "completed"
    review = llm.reviews[-1]
    assert review["changeset"]["base_snapshot"] == initial
    changes = review["changeset"]["patches"]
    assert "-    return 404" in changes[0]["unified_diff"] and "+after approval" in changes[1]["unified_diff"]
    item = next(d for d in review["deliverables"] if d["instance_id"] == "implementer-backend")
    assert item["base_snapshot"] == initial and item["changed_files"] == ["backend/api.py", "backend/note.txt"]


def test_drift_during_final_review_blocks_acceptance(tmp_path):
    _seed_package(tmp_path)
    orch = create_orchestrator(tmp_path, harness_config=SCRIPTED_MODELS, llm=_BrownfieldLLM(drift=tmp_path / "concurrent"))
    view = orch.start_project("修复已有查询接口", project_id="drift")
    assert view.status == "blocked" and not view.code_accepted
    assert view.current_snapshot == orch.workspace.compute_snapshot()
    assert not orch.store.list_evidence("drift", only_fresh=True)


def test_truncated_review_explores_only_with_bounded_read_tools(tmp_path):
    class LargeReview(_BrownfieldLLM):
        def chat_with_tools(self, messages, tools=None, **kwargs):
            context = json.loads(messages[1]["content"])
            if "changeset" in context and "work_order" not in context:
                assert {t["function"]["name"] for t in tools} == {
                    "diff_file", "search_files", "list_files", "read_file"}
                return LLMChatResponse(tool_calls=[
                    ToolCallRequest(id=str(i), name="diff_file", arguments={"relative_path": "backend/api.py"})
                    for i in range(12)])
            return super().chat_with_tools(messages, tools, **kwargs)

    _seed_package(tmp_path)
    (tmp_path / "backend/api.py").write_text("#" + "a" * 14000 + "\ndef query_items():\n    return 404\n")
    llm = LargeReview()
    view = create_orchestrator(tmp_path, harness_config=SCRIPTED_MODELS, llm=llm).start_project("修复查询", project_id="large")
    assert view.status == "completed"
    review = llm.reviews[-1]
    assert review["changeset"]["truncated"]
    transcript = review["exploration_transcript"]
    assert 0 < len(transcript) <= 6 and "-    return 404" in transcript[0]["content"]
    assert sum(len(t["content"].encode()) for t in transcript) <= 32768
