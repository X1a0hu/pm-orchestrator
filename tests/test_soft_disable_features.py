"""Tests for soft-disabling devops, qa, and work_orders with lightweight direct execution."""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from pm_orchestrator import conversation, models as m, server
from pm_orchestrator.cli import DemoRunner, main
from pm_orchestrator.features import FeatureSettings
from pm_orchestrator.interfaces import ApprovalRequiredError
from pm_orchestrator.harnesses import CodexHarnessRunner
from pm_orchestrator.orchestrator import create_orchestrator
from pm_orchestrator.registry import RoleRegistry


pytestmark = pytest.mark.default_features


def test_default_features_disable_devops_qa_and_work_orders(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("PM_AUTH_TOKEN", raising=False)
    defaults = FeatureSettings()
    assert defaults.devops_enabled is False
    assert defaults.qa_enabled is False
    assert defaults.security_enabled is False
    assert defaults.docs_enabled is False
    assert defaults.work_orders_enabled is False
    assert defaults.disabled_roles == frozenset({"devops", "qa", "security", "docs"})
    assert defaults.lightweight_execution is True

    with TestClient(server.create_app(tmp_path)) as client:
        cfg = client.get("/api/config").json()
        assert cfg["features"] == {
            "devops_enabled": False,
            "qa_enabled": False,
            "security_enabled": False,
            "docs_enabled": False,
            "work_orders_enabled": False,
        }
        feat = client.get("/api/features").json()
        assert feat["settings"] == cfg["features"]
        role_ids = {r["id"] for r in client.get("/api/roles").json()["roles"]}
        assert role_ids == {"pm", "implementer", "ui", "architect"}

    assert main(["roles", "--workspace", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    listed = {line.split("\t")[0] for line in out.strip().splitlines() if line.strip()}
    assert listed == {"pm", "implementer", "ui", "architect"}


def test_put_features_persists_and_restores_roles(tmp_path, monkeypatch):
    monkeypatch.delenv("PM_AUTH_TOKEN", raising=False)
    with TestClient(server.create_app(tmp_path)) as client:
        res = client.put("/api/features", json={
            "devops_enabled": True,
            "qa_enabled": True,
            "security_enabled": True,
            "docs_enabled": True,
            "work_orders_enabled": True,
        })
        assert res.status_code == 200
        assert res.json()["settings"] == {
            "devops_enabled": True,
            "qa_enabled": True,
            "security_enabled": True,
            "docs_enabled": True,
            "work_orders_enabled": True,
        }
        role_ids = {r["id"] for r in client.get("/api/roles").json()["roles"]}
        assert {"devops", "qa", "security", "docs"} <= role_ids

    # Restart app: saved features.json must persist.
    assert (tmp_path / ".pm-agent" / "features.json").is_file()
    with TestClient(server.create_app(tmp_path)) as client:
        assert client.get("/api/features").json()["settings"]["work_orders_enabled"] is True
        assert {"devops", "qa", "security", "docs"} <= {r["id"] for r in client.get("/api/roles").json()["roles"]}

        # Soft-disable again.
        res = client.put("/api/features", json={
            "devops_enabled": False,
            "qa_enabled": False,
            "security_enabled": False,
            "docs_enabled": False,
            "work_orders_enabled": False,
        })
        assert res.status_code == 200
        role_ids = {r["id"] for r in client.get("/api/roles").json()["roles"]}
        assert role_ids == {"pm", "implementer", "ui", "architect"}

    # Backward compatibility: legacy 3-key features.json defaults new flags to False.
    (tmp_path / ".pm-agent" / "features.json").write_text(
        json.dumps({"devops_enabled": False, "qa_enabled": False, "work_orders_enabled": False}),
        encoding="utf-8",
    )
    with TestClient(server.create_app(tmp_path)) as client:
        settings = client.get("/api/features").json()["settings"]
        assert settings["security_enabled"] is False
        assert settings["docs_enabled"] is False


def test_lightweight_direct_execution_skips_qa_devops_negotiation_and_rework(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "offline")
    monkeypatch.delenv("PM_AUTH_TOKEN", raising=False)
    calls: list[str] = []
    seen_roles: dict[str, set[str]] = {}

    class LightweightTeam:
        def __init__(self, policy, workspace, harness_config, **kwargs):
            self.policy = policy
            self.workspace = workspace
            self.harness_config = harness_config

        def close(self):
            pass

        def discussion(self, pid, role, actor, messages, schema, images, session):
            payload = json.loads(messages[-1]["content"])
            seen_roles["discussion"] = {r["id"] for r in payload["available_roles"]}
            return schema(reply="已整理计划", plan="更新接口、鉴权、文档和部署文件",
                          write_scope=["api/**", "auth/**", "Dockerfile", "README.md"])

        def run_pm_intake(self, *, project_id, user_request, available_roles, workspace_files):
            calls.append("intake")
            seen_roles["intake"] = {r.id for r in available_roles}
            return m.RequirementBrief(
                project_id=project_id,
                user_request=user_request,
                summary="更新接口与容器配置",
                acceptance_criteria=[
                    m.AcceptanceCriterion(id="AC1", description="更新 api/routes.py、auth/rbac.py 与 Dockerfile", verifiable_by="qa"),
                ],
                risk_signals=[m.RiskCategory.CORE_FLOW, m.RiskCategory.SHARED_CONTRACT, m.RiskCategory.SECURITY_AUTH],
                selected_members=[
                    m.RoleAssignment(
                        instance_id="backend",
                        role_id="implementer",
                        deliverable_owner_for=["AC1"],
                        write_scope=["api/**", "auth/**", "Dockerfile", "README.md"],
                        rationale="实现接口、鉴权与镜像配置改动",
                    )
                ],
            )

        def run_pm_synthesize_spec(self, **kwargs):
            calls.append("synthesize")
            raise AssertionError("lightweight direct execution must skip spec synthesis")

        def run_member_spec_review(self, **kwargs):
            calls.append("sign")
            raise AssertionError("lightweight direct execution must skip spec review")

        def run_member_execution(self, *, spec, work_order, role, approvals=None, approval_requests=None, **kwargs):
            calls.append(work_order.role_id)
            assert work_order.max_reworks == 0
            base = self.workspace.capture_file_hashes()
            self.workspace.write_file("api/routes.py", "def ok(): return 200\n",
                                      write_scope=work_order.write_scope, instance_id=work_order.instance_id)
            self.workspace.write_file("auth/rbac.py", "ALLOW = True\n",
                                      write_scope=work_order.write_scope, instance_id=work_order.instance_id)
            self.workspace.write_file("Dockerfile", "FROM python:3.12\n",
                                      write_scope=work_order.write_scope, instance_id=work_order.instance_id)
            snap = self.workspace.compute_snapshot()
            delivery = m.Deliverable(
                order_id=work_order.order_id,
                instance_id=work_order.instance_id,
                role_id=role.id,
                spec_version=spec.version,
                base_snapshot=work_order.base_snapshot,
                result_snapshot=snap,
                changed_files=self.workspace.diff_since_snapshot(base),
                summary="已完成接口和 Dockerfile 更新",
                criteria_claimed=work_order.criteria_ids,
                help_requests=[
                    m.HelpRequest(
                        request_id="verify-1",
                        from_instance_id=work_order.instance_id,
                        work_order_id=work_order.order_id,
                        discovered_dependency="建议独立 QA 复验",
                        needed_capability="independent_verification",
                        suggested_role_id="qa",
                        blocks_current_order=False,
                    )
                ],
            )
            return delivery, []

        def run_pm_review(self, **kwargs):
            calls.append("final")
            raise AssertionError("lightweight direct execution completes directly without QA review gate")

    monkeypatch.setattr(server, "RoutingAgentRunner", LightweightTeam)
    with TestClient(server.create_app(tmp_path)) as client:
        created = client.post("/api/projects", json=dict(
            project_id="lite", mode="live", user_request="改接口和 Dockerfile", sync=True))
        created.raise_for_status()
        plan = created.json()["workflow"]["plan"]
        assert not ({"devops", "qa", "security", "docs"} & seen_roles["discussion"])

        executed = client.post("/api/projects/lite/execute", json=dict(plan=plan, sync=True))
        executed.raise_for_status()
        detail = executed.json()

        assert calls == ["intake", "implementer"]
        assert not ({"devops", "qa", "security", "docs"} & seen_roles["intake"])
        assert detail["view"]["status"] == "blocked"
        assert not detail["view"]["code_accepted"]
        assert detail["view"]["latest_review"]["execution_complete"]
        assert detail["view"]["latest_review"]["criteria_statuses"][0]["status"] == "unverified"
        assert detail["extra_rework_order_ids"] == []
        assert [o["role_id"] for o in detail["view"]["work_orders"]] == ["implementer"]
        assert detail["view"]["work_orders"][0]["status"] == "awaiting_review"
        assert (tmp_path / "api/routes.py").read_text(encoding="utf-8") == "def ok(): return 200\n"
        assert (tmp_path / "Dockerfile").read_text(encoding="utf-8") == "FROM python:3.12\n"


def test_lightweight_execution_blocks_without_rework_and_rejects_rework_resume(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "offline")
    monkeypatch.delenv("PM_AUTH_TOKEN", raising=False)
    exec_count = 0

    class FailingTeam:
        def __init__(self, policy, workspace, harness_config, **kwargs):
            self.workspace = workspace
            self.harness_config = harness_config

        def close(self):
            pass

        def discussion(self, pid, role, actor, messages, schema, images, session):
            return schema(reply="计划", plan="修改 app.py", write_scope=["app.py"])

        def run_pm_intake(self, *, project_id, user_request, available_roles, workspace_files):
            return m.RequirementBrief(
                project_id=project_id,
                user_request=user_request,
                summary="修改 app.py",
                acceptance_criteria=[m.AcceptanceCriterion(id="AC1", description="修改 app.py", verifiable_by="implementer")],
                selected_members=[m.RoleAssignment(
                    instance_id="dev", role_id="implementer", deliverable_owner_for=["AC1"],
                    write_scope=["app.py"], rationale="修改 app.py",
                )],
            )

        def run_member_execution(self, *, spec, work_order, role, **kwargs):
            nonlocal exec_count
            exec_count += 1
            snap = self.workspace.compute_snapshot()
            return m.Deliverable(
                order_id=work_order.order_id, instance_id=work_order.instance_id, role_id=role.id,
                spec_version=spec.version, base_snapshot=work_order.base_snapshot, result_snapshot=snap,
                summary="发现阻断", criteria_claimed=[], unresolved_issues=["缺少上游接口文档"],
            ), []

    monkeypatch.setattr(server, "RoutingAgentRunner", FailingTeam)
    with TestClient(server.create_app(tmp_path)) as client:
        plan = client.post("/api/projects", json=dict(
            project_id="fail-lite", mode="live", user_request="改 app.py", sync=True)).json()["workflow"]["plan"]
        detail = client.post("/api/projects/fail-lite/execute", json=dict(plan=plan, sync=True)).json()

        assert exec_count == 1
        assert detail["view"]["status"] == "blocked"
        assert detail["view"]["code_accepted"] is False
        assert detail["extra_rework_order_ids"] == []
        assert detail["resume_available"] is False

        order_id = detail["view"]["work_orders"][0]["order_id"]
        review = detail["view"]["latest_review"]
        rework_res = client.post("/api/projects/fail-lite/resume", json={
            "sync": True,
            "extra_rework": {
                "review_id": review["review_id"],
                "snapshot_hash": review["snapshot_hash"],
                "order_ids": [order_id],
                "attempts": 1,
            },
        })
        assert rework_res.status_code == 409
        assert "工单系统" in rework_res.json()["detail"]

        qa_res = client.post("/api/projects/fail-lite/resume", json={
            "sync": True,
            "qa_recheck": {
                "project_id": "fail-lite",
                "batch_seq": 1,
                "review_id": review["review_id"],
                "order_id": order_id,
                "previous_snapshot": review["snapshot_hash"],
                "snapshot_hash": review["snapshot_hash"],
                "previous_tests": {"tests/test_app.py": "0" * 64},
                "observations": "test",
            },
        })
        assert qa_res.status_code == 409
        assert "QA" in qa_res.json()["detail"]


@pytest.mark.parametrize("with_check", [True, False])
def test_lightweight_execution_preserves_high_risk_approval_gate(tmp_path, monkeypatch, with_check):
    monkeypatch.setenv("OPENAI_API_KEY", "offline")
    monkeypatch.delenv("PM_AUTH_TOKEN", raising=False)

    class RiskyTeam:
        def __init__(self, policy, workspace, harness_config, **kwargs):
            self.policy = policy
            self.workspace = workspace
            self.harness_config = harness_config

        def close(self):
            pass

        def discussion(self, pid, role, actor, messages, schema, images, session):
            return schema(reply="计划", plan="执行敏感脚本", write_scope=["app.py"])

        def run_pm_intake(self, *, project_id, user_request, available_roles, workspace_files):
            return m.RequirementBrief(
                project_id=project_id,
                user_request=user_request,
                summary="执行敏感脚本",
                acceptance_criteria=[m.AcceptanceCriterion(id="AC1", description="更新 app.py", verifiable_by="implementer")],
                selected_members=[m.RoleAssignment(
                    instance_id="dev", role_id="implementer", deliverable_owner_for=["AC1"],
                    write_scope=["app.py"], rationale="修改并运行命令",
                )],
            )

        def run_member_execution(self, *, spec, work_order, role, approvals=None, approval_requests=None, **kwargs):
            snapshot = self.workspace.compute_snapshot()
            self.policy.check_operation(
                project_id=spec.project_id, work_order=work_order, role=role,
                tool_name="run_command", operation="rm -rf build_cache",
                target_environment="isolated", artifact_version=snapshot,
                approvals=approvals, approval_requests=approval_requests,
            )
            self.workspace.write_file("app.py", "ok = True\n", write_scope=work_order.write_scope,
                                      instance_id=work_order.instance_id)
            after = self.workspace.compute_snapshot()
            return m.Deliverable(
                order_id=work_order.order_id, instance_id=work_order.instance_id, role_id=role.id,
                spec_version=spec.version, base_snapshot=work_order.base_snapshot, result_snapshot=after,
                changed_files=["app.py"], summary="已完成", criteria_claimed=["AC1"],
                self_check_commands=[m.CommandExecutionRecord(
                    command="rm -rf build_cache", environment="isolated", exit_code=0, stdout_excerpt="done"
                )] + ([self.workspace.run_command("grep -qx 'ok = True' app.py", project_id=spec.project_id,
                        work_order=work_order, role=role, policy=self.policy, artifact_version=after,
                        approvals=approvals, approval_requests=approval_requests)] if with_check else []),
            ), []

    monkeypatch.setattr(server, "RoutingAgentRunner", RiskyTeam)
    with TestClient(server.create_app(tmp_path)) as client:
        plan = client.post("/api/projects", json=dict(
            project_id="risk-lite", mode="live", user_request="清理缓存并更新", sync=True)).json()["workflow"]["plan"]
        paused = client.post("/api/projects/risk-lite/execute", json=dict(plan=plan, sync=True)).json()
        assert paused["view"]["status"] == "waiting_approval"
        assert len(paused["view"]["pending_approvals"]) == 1
        approval_id = paused["view"]["pending_approvals"][0]["approval_id"]

        flags = client.get("/api/features").json()["settings"]
        client.put("/api/features", json={**flags, "work_orders_enabled": True}).raise_for_status()
        changed = client.post(f"/api/projects/risk-lite/approvals/{approval_id}",
                              json={"approved": True, "approver": "admin", "sync": True})
        assert changed.status_code == 409 and "工单系统" in changed.json()["detail"]
        assert not (tmp_path / "app.py").exists()
        client.put("/api/features", json=flags).raise_for_status()
        resumed = client.post(
            f"/api/projects/risk-lite/approvals/{approval_id}",
            json={"approved": True, "approver": "admin", "reason": "确认安全", "sync": True},
        )
        resumed.raise_for_status()
        assert resumed.json()["view"]["status"] == ("completed" if with_check else "blocked")
        assert resumed.json()["view"]["code_accepted"] is with_check
        assert not resumed.json()["deliverables"][-1]["self_check_commands"][0]["verification_eligible"]


def test_partial_toggle_work_orders_enabled_without_qa(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "offline")
    monkeypatch.delenv("PM_AUTH_TOKEN", raising=False)
    calls: list[str] = []

    class NoQATeam:
        def __init__(self, policy, workspace, harness_config, **kwargs):
            self.workspace = workspace
            self.harness_config = harness_config

        def close(self):
            pass

        def discussion(self, pid, role, actor, messages, schema, images, session):
            return schema(reply="计划", plan="更新文案", write_scope=["frontend/text.txt"])

        def run_pm_intake(self, *, project_id, user_request, available_roles, workspace_files):
            calls.append("intake")
            assert all(r.id not in {"qa", "devops"} for r in available_roles)
            return m.RequirementBrief(
                project_id=project_id, user_request=user_request, summary="更新文案",
                acceptance_criteria=[m.AcceptanceCriterion(id="AC1", description="更新文案", verifiable_by="implementer")],
                selected_members=[m.RoleAssignment(
                    instance_id="frontend", role_id="implementer", deliverable_owner_for=["AC1"],
                    write_scope=["frontend/text.txt"], rationale="修改文案",
                )],
            )

        def run_member_execution(self, *, spec, work_order, role, **kwargs):
            calls.append(work_order.role_id)
            self.workspace.write_file("frontend/text.txt", "保存", write_scope=work_order.write_scope,
                                      instance_id=work_order.instance_id)
            snap = self.workspace.compute_snapshot()
            return m.Deliverable(
                order_id=work_order.order_id, instance_id=work_order.instance_id, role_id=role.id,
                spec_version=spec.version, base_snapshot=work_order.base_snapshot, result_snapshot=snap,
                changed_files=["frontend/text.txt"], summary="完成", criteria_claimed=["AC1"],
                self_check_commands=[m.CommandExecutionRecord(command="check", exit_code=0, stdout_excerpt="ok")],
            ), []

        def run_pm_review(self, *, brief, spec, work_orders, deliverables, evidence, diff_findings, current_snapshot, **kwargs):
            calls.append("final")
            return m.ReviewReport(
                review_id="rev-1", project_id=spec.project_id, spec_version=spec.version,
                snapshot_hash=current_snapshot, verdict=m.AuditVerdict.ACCEPTED, summary="开发自检通过",
                criteria_statuses=[m.CriterionStatus(criterion_id="AC1", status="verified", notes="自检通过")],
            )

    monkeypatch.setattr(server, "RoutingAgentRunner", NoQATeam)
    flags = FeatureSettings(devops_enabled=False, qa_enabled=False, work_orders_enabled=True)
    with TestClient(server.create_app(tmp_path, features=flags)) as client:
        plan = client.post("/api/projects", json=dict(
            project_id="no-qa", mode="live", user_request="改文案", sync=True)).json()["workflow"]["plan"]
        detail = client.post("/api/projects/no-qa/execute", json=dict(plan=plan, sync=True)).json()
        assert calls == ["intake", "implementer", "final"]
        assert detail["view"]["status"] == "completed"
        assert detail["view"]["code_accepted"] is True


def test_offline_demo_remains_functional_when_live_features_disabled(tmp_path, monkeypatch):
    monkeypatch.delenv("PM_AUTH_TOKEN", raising=False)
    with TestClient(server.create_app(tmp_path)) as client:
        res = client.post("/api/projects", json=dict(
            project_id="demo-btn", mode="demo", demo_scenario="button", sync=True))
        res.raise_for_status()
        assert res.json()["view"]["status"] == "completed"
        assert res.json()["view"]["code_accepted"] is True


def test_role_registry_soft_disable_preserves_builtin_definitions():
    registry = RoleRegistry.load_default(disabled_roles={"devops", "qa", "security", "docs"})
    for role_id in ("devops", "qa", "security", "docs"):
        assert not registry.has(role_id)
        assert registry.has(role_id, include_disabled=True)
    assert len(registry.list_roles(include_disabled=True)) == 8
    assert {r.id for r in registry.list_roles()} == {"pm", "implementer", "ui", "architect"}


def test_promotion_gate_allows_safe_binary_web_assets_and_rejects_unknown_binaries(tmp_path):
    from pm_orchestrator import harnesses as h
    from pm_orchestrator.interfaces import PolicyViolationError
    from pm_orchestrator.workspace import WorkspaceManager

    ws = WorkspaceManager(tmp_path)
    (tmp_path / "static").mkdir()
    (tmp_path / "static/index.html").write_text("<h1>old</h1>\n", encoding="utf-8")
    base = ws.capture_file_hashes()
    spec = m.UnifiedSpec(
        project_id="p", version=1, status=m.SpecStatus.LOCKED, summary="assets",
        clauses=[m.SpecClause(clause_id="S1", title="assets", owner_instance_id="implementer-web", details="static")],
        acceptance_criteria=[m.AcceptanceCriterion(id="AC1", description="assets", verifiable_by="implementer")],
    )
    order = m.WorkOrder(
        order_id="o1", project_id="p", instance_id="implementer-web", role_id="implementer",
        title="web", goal="rebuild", spec_version=1, base_snapshot=ws.snapshot_for(base),
        write_scope=["static/**"],
    )
    webp_bytes = b"RIFF\x18\x00\x00\x00WEBPVP8 \x0c\x00\x00\x00\x00\x00\x00\x00\xff\xfe"

    with h.StagingWorkspace(ws) as stage:
        (stage.root / "static/index.html").write_text("<h1>new</h1>\n", encoding="utf-8")
        asset = stage.root / "static/peak.webp"
        asset.write_bytes(webp_bytes)
        asset.chmod(0o755)
        changed = h.PromotionGate.promote(
            stage.root, stage.staging_before, ws, base, order, spec, m.Phase.EXECUTION
        )
        assert changed == ["static/index.html", "static/peak.webp"]
        promoted = tmp_path / "static/peak.webp"
        assert promoted.read_bytes() == webp_bytes
        assert (promoted.stat().st_mode & 0o111) == 0
        cs = ws.build_changeset(base)
        assert {p.path for p in cs.patches} == {"static/index.html", "static/peak.webp"}

    base2 = ws.capture_file_hashes()
    with h.StagingWorkspace(ws) as stage:
        (stage.root / "static/payload.so").write_bytes(b"\x7fELF\x02\x01\x01\x00\xff")
        with pytest.raises(PolicyViolationError, match="Only UTF-8 edits can be promoted"):
            h.PromotionGate.promote(
                stage.root, stage.staging_before, ws, base2, order, spec, m.Phase.EXECUTION
            )
    assert not (tmp_path / "static/payload.so").exists()


def test_lightweight_mode_merges_disguised_parallel_test_implementer_into_primary(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "offline")
    monkeypatch.delenv("PM_AUTH_TOKEN", raising=False)
    executed_orders: list[tuple[str, list[str], list[str]]] = []

    class SplitTestTeam:
        def __init__(self, policy, workspace, harness_config, **kwargs):
            self.workspace = workspace
            self.harness_config = harness_config

        def close(self):
            pass

        def discussion(self, pid, role, actor, messages, schema, images, session):
            return schema(
                reply="计划",
                plan="重构静态页面并更新测试",
                write_scope=["src/static", "tests/test_web.py", "tests/test_workbench.py"],
            )

        def run_pm_intake(self, *, project_id, user_request, available_roles, workspace_files):
            return m.RequirementBrief(
                project_id=project_id,
                user_request=user_request,
                summary="重构静态页面并更新测试",
                acceptance_criteria=[
                    m.AcceptanceCriterion(id="AC-01", description="重建前端页面", verifiable_by="implementer-web"),
                    m.AcceptanceCriterion(id="AC-02", description="更新前端测试", verifiable_by="implementer-tests"),
                ],
                selected_members=[
                    m.RoleAssignment(
                        instance_id="implementer-web",
                        role_id="implementer",
                        deliverable_owner_for=["AC-01"],
                        write_scope=["src/static"],
                        rationale="实现新版前端",
                    ),
                    m.RoleAssignment(
                        instance_id="implementer-tests",
                        role_id="implementer",
                        deliverable_owner_for=["AC-02"],
                        write_scope=["tests/test_web.py", "tests/test_workbench.py"],
                        rationale="独立回归测试与验收",
                    ),
                ],
            )

        def run_member_execution(self, *, spec, work_order, role, **kwargs):
            executed_orders.append((work_order.instance_id, list(work_order.write_scope), list(work_order.criteria_ids)))
            self.workspace.write_file("src/static/index.html", "<div>v2</div>\n",
                                      write_scope=work_order.write_scope, instance_id=work_order.instance_id)
            self.workspace.write_file("tests/test_web.py", "assert True\n",
                                      write_scope=work_order.write_scope, instance_id=work_order.instance_id)
            snap = self.workspace.compute_snapshot()
            return m.Deliverable(
                order_id=work_order.order_id, instance_id=work_order.instance_id, role_id=role.id,
                spec_version=spec.version, base_snapshot=work_order.base_snapshot, result_snapshot=snap,
                changed_files=["src/static/index.html", "tests/test_web.py"],
                summary="已完成页面与测试同步更新", criteria_claimed=work_order.criteria_ids,
                self_check_commands=[m.CommandExecutionRecord(command="check", exit_code=0, snapshot_hash=snap)],
            ), []

    monkeypatch.setattr(server, "RoutingAgentRunner", SplitTestTeam)
    with TestClient(server.create_app(tmp_path)) as client:
        plan = client.post("/api/projects", json=dict(
            project_id="merge-test", mode="live", user_request="重构前端", sync=True)).json()["workflow"]["plan"]
        detail = client.post("/api/projects/merge-test/execute", json=dict(plan=plan, sync=True)).json()

        assert detail["view"]["status"] == "completed"
        assert detail["view"]["code_accepted"] is True
        assert len(executed_orders) == 1
        instance_id, scopes, criteria = executed_orders[0]
        assert instance_id == "implementer-web"
        assert scopes == ["src/static", "tests/test_web.py", "tests/test_workbench.py"]
        assert criteria == ["AC-01", "AC-02"]
        assert detail["brief"]["acceptance_criteria"][1]["verifiable_by"] == "implementer-web"


@pytest.mark.parametrize("work_orders", [True, False])
def test_merging_tests_preserves_default_source_scope(work_orders):
    flags = FeatureSettings(work_orders_enabled=work_orders)
    registry = RoleRegistry.load_default(disabled_roles=flags.disabled_roles)
    brief = m.RequirementBrief(project_id="p", user_request="edit", summary="edit",
        acceptance_criteria=[dict(id="A", description="update", verifiable_by="test-writer")],
        selected_members=[
            dict(instance_id="test-writer", role_id="implementer", rationale="tests", write_scope=["tests/**"]),
            dict(instance_id="dev", role_id="implementer", rationale="code", deliverable_owner_for=["A"]),
        ])
    assert conversation._prepare_team(registry, brief, flags)
    owner, = brief.selected_members
    assert owner.write_scope == [*registry.get("implementer").default_write_scope, "tests/**"]
    assert brief.acceptance_criteria[0].verifiable_by == "dev"


def test_test_writer_with_two_source_owners_waits_for_both_copies(tmp_path, monkeypatch):
    pm = create_orchestrator(tmp_path, harness_config=m.ProjectHarnessConfig(default_backend="codex"))
    actors = ["tests", "backend", "frontend"]
    snapshot = pm.workspace.compute_snapshot()
    plan = m.DraftPlan(revision=1, token="plan", snapshot=snapshot, content="edit", write_scope=actors)
    brief = m.RequirementBrief(project_id="p", user_request="edit", summary="edit",
        acceptance_criteria=[dict(id=a, description=a, verifiable_by=a) for a in actors],
        selected_members=[dict(instance_id=a, role_id="implementer", rationale=a, deliverable_owner_for=[a],
                               write_scope=[a]) for a in actors])
    assert conversation._prepare_team(pm.registry, brief, pm.features)
    spec = conversation._direct_spec(brief, plan, None, pm.features)
    spec.status = m.SpecStatus.LOCKED

    def invoke(self, root, messages, schema, writable):
        assert writable and root != tmp_path
        if self.actor == "tests":
            assert (root / "frontend/peak.webp").read_bytes() == b"RIFF\0\0\0\0WEBPVP8 "
            assert (root / "backend/main.py").read_text() == "ok = True"
        (root / self.actor).mkdir()
        if self.actor == "frontend":
            (root / "frontend/peak.webp").write_bytes(b"RIFF\0\0\0\0WEBPVP8 ")
        else:
            (root / self.actor / "main.py").write_text("ok = True")
        return schema(summary="done", criteria_claimed=[self.actor])

    monkeypatch.setattr(CodexHarnessRunner, "_invoke", invoke)
    with pm.store:
        pm.store.create_project("p", "edit", snapshot)
        pm.store.save_brief(brief)
        pm.store.save_spec(spec)
        pm.workspace.authorized_scope = plan.write_scope
        pm._create_orders(brief, spec, brief.selected_members)
        pm._advance(brief, spec)
        orders = pm.store.list_work_orders("p")
        assert pm.get_status("p").status == "blocked"  # All three delivered, none ran a check.
        assert pm.get_status("p").latest_review.execution_complete
        assert not pm.get_status("p").code_accepted
        assert orders[-1].instance_id == "tests"
        assert orders[-1].dependencies == [o.order_id for o in orders[:2]]
    pm.runner.close()

