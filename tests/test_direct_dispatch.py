"""Confirmed, independent work reaches implementation without another design round."""

from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from pm_orchestrator import conversation, models as m, server
from pm_orchestrator.cli import DEMO_REQUESTS, DemoRunner
from pm_orchestrator.workspace import WorkspaceManager


REQUEST = DEMO_REQUESTS["button"]
URL = "/api/projects/simple"


@pytest.fixture
def team(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "offline")
    monkeypatch.delenv("PM_AUTH_TOKEN", raising=False)
    calls = []

    class Team(DemoRunner):
        def __init__(self, policy, workspace, harness_config, **kwargs):
            super().__init__("button", workspace, policy)
            self.harness_config = harness_config

        def close(self):
            pass

        def discussion(self, pid, role, actor, messages, schema, images, session):
            return schema(reply="计划", plan=REQUEST, write_scope=["frontend/result.txt"])

        def run_pm_intake(self, **kwargs):
            calls.append("intake")
            brief = super().run_pm_intake(**kwargs)
            brief.acceptance_criteria[0].description = REQUEST
            brief.summary = REQUEST
            return brief

        def run_pm_synthesize_spec(self, **kwargs):
            calls.append("synthesize")
            return super().run_pm_synthesize_spec(**kwargs)

        def run_member_spec_review(self, **kwargs):
            calls.append("sign")
            return super().run_member_spec_review(**kwargs)

        def run_member_execution(self, **kwargs):
            order = kwargs["work_order"]
            calls.append(order.role_id)
            if order.role_id != "qa":
                return super().run_member_execution(**kwargs)
            assert self.workspace.read_file("frontend/result.txt") == "保存"
            snapshot = self.workspace.compute_snapshot()
            delivery = m.Deliverable(order_id=order.order_id, instance_id=order.instance_id, role_id="qa",
                spec_version=order.spec_version, base_snapshot=snapshot, result_snapshot=snapshot,
                criteria_claimed=order.criteria_ids, summary="已核对")
            evidence = m.VerificationEvidence(evidence_id="qa-check", produced_by=order.instance_id,
                project_id=order.project_id, role_id="qa", snapshot_hash=snapshot, artifact_version=snapshot,
                criteria_ids=order.criteria_ids, passed=True, summary="文案正确", check_kind="static_inspection")
            # The next plan deliberately provides no independent evidence on the same files.
            return delivery, [evidence] if order.spec_version == 1 else []

        def run_pm_review(self, **kwargs):
            calls.append("final")
            return super().run_pm_review(**kwargs)

    monkeypatch.setattr(server, "RoutingAgentRunner", Team)
    with TestClient(server.create_app(tmp_path)) as client:
        response = client.post("/api/projects", json=dict(
            project_id="simple", mode="live", user_request=REQUEST, sync=True))
        response.raise_for_status()
        assert not (tmp_path / "frontend/result.txt").exists()
        yield client, response.json()["workflow"]["plan"], calls, Team


def execute(client, plan):
    response = client.post(URL + "/execute", json=dict(plan=plan, sync=True))
    response.raise_for_status()
    return response.json()


def test_direct_dispatch_keeps_qa_and_demands_new_evidence(team):
    client, plan, calls, _ = team
    first = execute(client, plan)
    assert calls == ["intake", "implementer", "qa", "final"]
    assert first["view"]["code_accepted"] and not first["spec_reviews"]["1"]
    assert any(e["event_type"] == "spec.locked" and e["payload"]["direct"] for e in first["events"])
    writer, qa = first["view"]["work_orders"]
    assert qa["dependencies"] == [writer["order_id"]]
    assert first["specs"][0]["clauses"][0]["details"] == plan["content"]
    assert client.post(URL + "/execute", json=dict(plan=plan)).status_code == 409

    next_plan = client.post(URL + "/turn", json=dict(text=REQUEST, mode="plan", sync=True)).json()
    second = execute(client, next_plan["workflow"]["plan"])
    assert second["view"]["current_spec_version"] == 2
    assert second["view"]["current_snapshot"] == first["view"]["current_snapshot"]
    assert second["view"]["status"] == "blocked" and not second["view"]["code_accepted"]
    assert next(e for e in second["evidence"] if e["evidence_id"] == "qa-check")["stale"]


def test_busy_workspace_preserves_unconsumed_plan(team, tmp_path):
    client, plan, calls, _ = team
    with ThreadPoolExecutor() as pool, WorkspaceManager(tmp_path).lock:
        result = pool.submit(client.post, URL + "/execute", json={"plan": plan}).result(timeout=3)
        assert result.status_code == 409 and "已保留" in result.json()["detail"]
        detail = client.get(URL).json()
        assert detail["workspace_busy"] and not detail["running"] and not calls
        assert detail["workflow"]["mode"] == "plan" and detail["workflow"]["plan"] == plan
    assert not client.get(URL).json()["workspace_busy"]
    assert execute(client, plan)["view"]["code_accepted"]


def test_risky_plan_still_requires_review(team, monkeypatch):
    client, plan, calls, runner = team
    intake = runner.run_pm_intake

    def risky(self, **kwargs):
        brief = intake(self, **kwargs)
        brief.risk_signals.append(m.RiskCategory.CORE_FLOW)
        return brief

    monkeypatch.setattr(runner, "run_pm_intake", risky)
    result = execute(client, plan)
    assert calls == ["intake", "synthesize", "sign", "implementer", "qa", "final"]
    assert result["view"]["code_accepted"] and result["spec_reviews"]["1"]


def test_new_plan_must_match_snapshot_at_dispatch(team, monkeypatch, tmp_path):
    client, plan, calls, runner = team
    intake = runner.run_pm_intake

    def drift(self, **kwargs):
        brief = intake(self, **kwargs)
        (tmp_path / "other").write_text("edited")
        return brief

    monkeypatch.setattr(runner, "run_pm_intake", drift)
    response = client.post(URL + "/execute", json=dict(plan=plan, sync=True))
    assert response.status_code == 409
    assert calls == ["intake"] and not (tmp_path / "frontend/result.txt").exists()


@pytest.fixture
def independent():
    members = [m.RoleAssignment(instance_id=name, role_id="implementer",
                  write_scope=[f"src/{name}"], rationale=name, deliverable_owner_for=[name])
               for name in ("one", "two")]
    brief = m.RequirementBrief(project_id="simple", user_request="edit", summary="two independent edits",
        selected_members=members + [m.RoleAssignment(instance_id="qa", role_id="qa", rationale="check")],
        acceptance_criteria=[m.AcceptanceCriterion(id=name, description=name, verifiable_by="qa")
                             for name in ("one", "two")])
    plan = m.DraftPlan(revision=1, token="test", snapshot="v", content="edit", write_scope=["src"])
    return brief, plan


def test_disjoint_ownership_reuses_the_confirmed_plan(independent):
    brief, plan = independent
    spec = conversation._direct_spec(brief, plan, None)
    assert [(c.owner_instance_id, c.related_criteria_ids) for c in spec.clauses] == [
        ("one", ["one"]), ("two", ["two"])]
    assert spec.acceptance_criteria == brief.acceptance_criteria
    spec.status = m.SpecStatus.LOCKED
    spec.shared_file_owners = {"src/shared": "one"}
    assert conversation._direct_spec(brief, plan, spec) is None


@pytest.mark.parametrize("path", ["api/v1", "src/auth.ts", "deploy", ".github/workflows", "src/types.ts", "migrations"])
def test_planned_sensitive_paths_require_review_even_if_intake_missed_risk(independent, path):
    brief, plan = independent
    plan.write_scope.append(path)
    assert conversation._direct_spec(brief, plan, None) is None


@pytest.mark.parametrize("risk", set(m.RiskCategory) - {m.RiskCategory.UI_CHANGE})
def test_risk_signals_require_review(independent, risk):
    brief, plan = independent
    brief.risk_signals = [risk]
    assert conversation._direct_spec(brief, plan, None) is None


def test_ambiguous_ownership_refactors_and_open_decisions_require_review(independent):
    brief, plan = independent
    for fields in ({"change_intent": m.ChangeIntent.REFACTOR}, {"open_questions": ["Which contract?"]}):
        assert conversation._direct_spec(brief.model_copy(update=fields), plan, None) is None
    for fields in ({"write_scope": ["src/one/**"]}, {"deliverable_owner_for": ["one"]},
                   {"review_focus": ["two"]}, {"role_id": "devops"}, {"read_only": True}):
        changed = brief.model_copy(deep=True)
        changed.selected_members[1] = changed.selected_members[1].model_copy(update=fields)
        assert conversation._direct_spec(changed, plan, None) is None
    brief.acceptance_criteria[0].verifiable_by = "security"
    assert conversation._direct_spec(brief, plan, None) is None
