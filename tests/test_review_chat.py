"""Review follow-ups use durable state while the workspace may be busy."""

import json

import pytest

from pm_orchestrator import conversation, models as m
from pm_orchestrator.cli import DemoRunner
from pm_orchestrator.orchestrator import create_orchestrator


@pytest.mark.parametrize("text", [
    "继续评审", " 请继续方案评审！", "你检查一下 没问题后保持继续评审",
    "检查一下，没问题后继续评审", "恢复本轮评审吧", "请继续复审。",
])
def test_review_resume_commands(text):
    assert conversation.is_review_resume(conversation.Turn(text=text))


@pytest.mark.parametrize("text", [
    "继续", "先不要继续评审", "继续评审吗", "继续评审？", "能否继续评审", "继续评审，顺便改界面",
    "没问题", "请解释“继续评审”", "继续审批", "如果你觉得没问题就继续评审", "继续评审但别施工",
])
def test_follow_up_stays_read_only(text):
    assert not conversation.is_review_resume(conversation.Turn(text=text))


def test_no_command_in_plan_or_attachment():
    assert not conversation.is_review_resume(conversation.Turn(mode="plan", text="继续评审"))
    attachment = conversation.Attachment(name="note.txt", mime="text/plain", data="YQ==")
    assert not conversation.is_review_resume(conversation.Turn(text="继续评审", attachments=[attachment]))


@pytest.fixture
def review_pm(tmp_path):
    pm = create_orchestrator(tmp_path, harness_config=m.ProjectHarnessConfig(default_backend="codex"))
    demo = DemoRunner("contract", pm.workspace, pm.policy)
    brief = demo.run_pm_intake(project_id="p", user_request="build", available_roles=[], workspace_files=[])
    pm.store.create_project("p", "build", "snapshot")
    pm.store.save_workflow("p", m.Workflow(mode="execute", revision=1,
        plan=m.DraftPlan(revision=1, token="PRIVATE_PLAN_TOKEN", snapshot="snapshot", content="MVP", write_scope=["src"])))
    for version in (1, 2):
        spec = demo.run_pm_synthesize_spec(brief=brief, proposals=[], version=version)
        spec.status = m.SpecStatus.BLOCKED
        spec.blocked_reason = "disagreement sk-SECRETKEY " + "x" * 2000
        pm.store.save_spec(spec)
        for i in range(8):
            conflict = "obsolete" if version == 1 else "THREAD_RESET conflicts with STALE_RESULT"
            feedback = m.ClauseFeedback(clause_id="S1", decision="object" if i < 7 else "approve",
                basis_or_conflict=conflict, consequence="two terminal events",
                resolution_condition="prefer THREAD_RESET, api_key=SECRETKEY")
            pm.store.save_spec_review("p", m.SpecReview(reviewer_instance_id=f"member-{i}", role_id="qa",
                spec_version=version, round_number=version, clause_feedbacks=[feedback]))
    pm.store.update_project_status("p", status="blocked")
    yield pm
    pm.runner.close()
    pm.store.close()


def test_review_context_includes_objections_for_pm_and_consultants(review_pm, monkeypatch):
    calls = []

    def discussion(pid, role, actor, messages, schema, images, session):
        prompt = json.loads(messages[-1]["content"])
        calls.append(actor)
        assert prompt["revision"] == 1 and prompt["execution_status"] == "blocked"
        review = prompt["review_context"]
        assert review["spec_version"] == 2 and review["spec_status"] == "blocked"
        assert review["review_count"] == 8 and review["objector_count"] == 7
        assert review["disputed_clause_count"] == 1 and review["work_order_count"] == 0
        assert not review["user_decisions_needed"] and not review["pending_approval_count"]
        group, = review["objections"]
        assert group["clause_id"] == "S1" and len(group["reviewers"]) == 7
        issue, = group["issues"]
        assert "STALE_RESULT" in issue["conflict"] and "prefer THREAD_RESET" in issue["resolution"]
        assert len(review["blocked_reason"]) <= 640
        assert all(s not in str(messages) for s in ("SECRETKEY", "PRIVATE_PLAN_TOKEN", "obsolete"))
        if actor == "pm" and "advice" not in prompt:
            return schema(reply="Check the conflict", consult=["qa"])
        return schema(reply="Confirm just one terminal event")

    monkeypatch.setattr(review_pm.runner, "discussion", discussion)
    monkeypatch.setattr(review_pm.workspace, "compute_snapshot", lambda: pytest.fail("read workspace"))
    conversation.discuss(review_pm, "p", conversation.Turn(text="评审出现了什么问题"), follow_up=True)
    assert calls == ["pm", "consult:qa", "pm"]
    assert review_pm.get_status("p").status == "blocked"
    assert not review_pm.store.list_work_orders("p")


def test_replan_uses_redacted_objections_and_current_workspace_without_replaying(review_pm, monkeypatch):
    def discussion(pid, role, actor, messages, schema, images, session):
        prompt = json.loads(messages[-1]["content"])
        assert prompt["previous_scope"] == ["src"] and prompt["previous_plan"] == "MVP"
        assert prompt["workspace_changed"] is True
        assert prompt["execution_status"] == "blocked" and prompt["review_context"]["objector_count"] == 7
        assert all(s not in str(messages) for s in ("SECRETKEY", "PRIVATE_PLAN_TOKEN", "obsolete"))
        return schema(reply="保留已交付部分", plan="更新剩余实现", write_scope=["src/new.py"])

    monkeypatch.setattr(review_pm.runner, "discussion", discussion)
    conversation.discuss(review_pm, "p", conversation.Turn(mode="plan", text="重新规划"))
    flow = review_pm.store.workflow("p")
    assert flow.mode == "plan" and flow.plan.revision == 2 and flow.plan.write_scope == ["src/new.py"]
    assert not review_pm.store.list_work_orders("p")


def test_distinguish_product_decisions_and_approvals_from_internal_issues(review_pm):
    spec = review_pm.store.get_latest_spec("p")
    spec.user_decisions_needed = ["Keep offline mode?"]
    review_pm.store.save_spec(spec)
    view = review_pm.get_status("p")
    view.pending_approvals = [m.ApprovalRequest(approval_id="a", project_id="p", work_order_id="w",
        requested_by="release", operation="release PRIVATE_OP", target_environment="production",
        artifact_version="v", diff_summary="x", impact="x", rollback_plan="x", expires_at="later")]
    view.work_orders = [m.WorkOrder(order_id="w", project_id="p", instance_id="worker", role_id="qa",
        title="tests", goal="tests", spec_version=2, base_snapshot="snap", status="blocked",
        blocked_reason="Network timeout, Authorization: Bearer PRIVATE_AUTH")]
    context = conversation._review_context(review_pm.store, view)
    assert context["user_decisions_needed"] == ["Keep offline mode?"]
    assert context["pending_approvals"] == [dict(requested_by="release", environment="production")]
    assert "Network timeout" in context["work_orders"][0]["blocked_reason"]
    assert "PRIVATE_" not in str(context)
