"""Live workflow checkpoint tests with an offline team and a private workspace."""

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from pm_orchestrator import models as m, recovery, server
from pm_orchestrator.cancellation import Stopped
from pm_orchestrator.cli import DemoRunner
from pm_orchestrator.features import FeatureSettings
from pm_orchestrator.harness_rpc import HarnessInterrupted, HarnessRateLimit, HarnessTimeout
from pm_orchestrator.interfaces import OrchestratorError
from pm_orchestrator.orchestrator import create_orchestrator


URL = "/api/projects/planning"


@pytest.mark.default_features
@pytest.mark.parametrize("failure", [HarnessRateLimit(), HarnessInterrupted("codex"),
                                     HarnessTimeout("codex", "idle", True), Stopped()])
def test_resume_only_the_interrupted_read_only_dispatch(tmp_path, monkeypatch, failure):
    class Team(DemoRunner):
        attempts = 0

        def __init__(self, policy, workspace, harness_config, **kwargs):
            super().__init__("button", workspace, policy)
            self.harness_config = harness_config

        def close(self):
            pass

        def discussion(self, pid, role, actor, messages, schema, images, session):
            return schema(reply="计划", plan="保存按钮", write_scope=["frontend/result.txt"])

        def run_pm_intake(self, **kwargs):
            Team.attempts += 1
            if Team.attempts == 1:
                raise failure
            return super().run_pm_intake(**kwargs)

    monkeypatch.delenv("PM_AUTH_TOKEN", raising=False)
    monkeypatch.setattr(server, "probe_codex", lambda: SimpleNamespace(available=True, authenticated=True))
    monkeypatch.setattr(server, "codex_sandbox", lambda: True)
    monkeypatch.setattr("pm_orchestrator.harnesses.codex_sandbox", lambda: True)
    monkeypatch.setattr(server, "RoutingAgentRunner", Team)
    with TestClient(server.create_app(tmp_path)) as client:
        plan = client.post("/api/projects", json=dict(mode="live", project_id="planning",
            user_request="更新按钮", harness_config=dict(default_backend="codex"), sync=True)).json()["workflow"]["plan"]
        result = client.post(URL + "/execute", json=dict(plan=plan, sync=True))
        assert result.status_code == (200 if isinstance(failure, Stopped) else 500)
        detail = m.ProjectDetailResponse.model_validate(client.get(URL).json())
        assert detail.resume_available and not detail.view.work_orders and not detail.brief
        queued = dict(queue_action="add", mode="chat", text="before resume", queued_id="r" * 16,
                      workspace=detail.workspace_path, created_at=detail.created_at)
        added = client.post(URL + "/queue", json=queued).raise_for_status().json()
        assert added["resume_available"] and not added["pending_turns"][0]["paused"]
        assert not recovery._can_resume_dispatch(detail, plan["snapshot"], FeatureSettings.full())
        for change in (lambda d: d.workflow.plan.write_scope.append("extra"),
                       lambda d: setattr(d.workflow.plan, "token", "changed"),
                       lambda d: setattr(d, "running", True),
                       lambda d: setattr(d, "session_state", "archived")):
            changed = detail.model_copy(deep=True)
            change(changed)
            assert not recovery._can_resume_dispatch(changed, plan["snapshot"], FeatureSettings())
        (tmp_path / "external.txt").touch()
        assert not client.get(URL).json()["resume_available"]
        assert client.post(URL + "/resume", json={"sync": True}).status_code == 409
        assert not client.get(URL).json()["pending_turns"][0]["paused"]
        (tmp_path / "external.txt").unlink()
    with TestClient(server.create_app(tmp_path)) as client:
        assert Team.attempts == 1 and client.get(URL).json()["resume_available"]
        after = client.post(URL + "/resume", json={"sync": True})
        after.raise_for_status()
        data = after.json()
        assert data["view"]["status"] == "completed" and Team.attempts == 2
        assert data["pending_turns"][0]["paused"]
        assert client.post(URL + "/queue", json=dict(queued, queue_action="send", automatic=True)).status_code == 409
        assert sum(e["event_type"] == "plan.confirmed" for e in data["events"]) == 1
        assert sum(msg["kind"] == "confirmation" for msg in data["messages"]) == 1
        assert (tmp_path / "frontend/result.txt").read_text() == "保存"
        assert client.post(URL + "/resume", json={"sync": True}).status_code == 409


@pytest.fixture
def interrupted(tmp_path, monkeypatch, request):
    class Team(DemoRunner):
        syntheses = []
        reviews = []

        def __init__(self, policy, workspace, harness_config, *, event_sink, **kwargs):
            super().__init__("contract", workspace, policy)
            self.harness_config = harness_config
            self.emit = event_sink

        def close(self):
            pass

        def discussion(self, pid, role, actor, messages, schema, images, session):
            return schema(reply="MVP", plan="List items", write_scope=["frontend", "backend"])

        def run_pm_synthesize_spec(self, **kwargs):
            self.syntheses.append(kwargs)
            self.emit(m.ProjectEvent(project_id="planning", actor="pm", event_type="harness.activity",
                                     payload={"backend": "codex", "summary": "turn.started"}))
            if len(self.syntheses) == 2:
                if hasattr(request, "param"):
                    raise request.param
                raise OrchestratorError("codex 主通道中断或超时，任务已发送，未自动重试")
            return super().run_pm_synthesize_spec(**kwargs)

        def run_member_spec_review(self, **kwargs):
            self.reviews.append((kwargs["round_number"], kwargs["assignment"].instance_id))
            return super().run_member_spec_review(**kwargs)

    monkeypatch.delenv("PM_AUTH_TOKEN", raising=False)
    monkeypatch.setattr(server, "probe_codex", lambda: SimpleNamespace(available=True, authenticated=True))
    monkeypatch.setattr(server, "codex_sandbox", lambda: True)
    monkeypatch.setattr("pm_orchestrator.harnesses.codex_sandbox", lambda: True)
    monkeypatch.setattr(server, "RoutingAgentRunner", Team)
    with TestClient(server.create_app(tmp_path)) as client:
        plan = client.post("/api/projects", json=dict(mode="live", project_id="planning",
            user_request="List items", harness_config=dict(default_backend="codex"), sync=True)).json()["workflow"]["plan"]
        result = client.post(URL + "/execute", json=dict(plan=plan, sync=True))
        assert result.status_code == 500
        detail = m.ProjectDetailResponse.model_validate(client.get(URL).json())
        assert detail.view.status == "blocked" and not detail.view.work_orders
        assert recovery.can_resume_planning(detail, plan["snapshot"])
    return Team, detail


def test_resume_replays_feedback_without_repeating_review(tmp_path, interrupted):
    team, before = interrupted
    first_round = team.reviews.copy()
    with TestClient(server.create_app(tmp_path)) as client:
        assert client.get(URL).json()["resume_available"]
        result = client.post(URL + "/resume", json={"sync": True})
        result.raise_for_status()
        after = m.ProjectDetailResponse.model_validate(client.get(URL).json())
        assert after.view.status == "completed" and not after.resume_available
        assert after.spec_reviews["1"] == before.spec_reviews["1"]
        assert after.workflow == before.workflow
        assert len(team.syntheses) == 3
        assert team.syntheses[-1]["version"] == 2
        assert team.syntheses[-1]["prior_reviews"] == before.spec_reviews["1"]
        assert team.syntheses[-1]["prior_spec"].blocked_reason == team.syntheses[-2]["prior_spec"].blocked_reason
        assert team.reviews == first_round + [(2, actor) for _, actor in first_round]
        assert client.post(URL + "/resume", json={}).status_code == 409


def test_resume_rejects_changed_workspace(tmp_path, interrupted):
    team, _ = interrupted
    (tmp_path / "external.txt").write_text("edited")
    with TestClient(server.create_app(tmp_path)) as client:
        assert not client.get(URL).json()["resume_available"]
        assert client.post(URL + "/resume", json={"sync": True}).status_code == 409
        assert len(team.syntheses) == 2


def test_legacy_proposals_forwarded_without_automatic_signoff(tmp_path, interrupted, monkeypatch):
    team, detail = interrupted
    detail.events = [event for event in detail.events if event.event_type != "spec.synthesizing"]
    detail.proposals = [
        m.Proposal(role_id=member.role_id, instance_id=member.instance_id, round_number=1, design_summary="prior")
        for member in detail.brief.selected_members
    ]
    assert recovery.can_resume_planning(detail, detail.view.current_snapshot)
    # If v2 drops the objected clause, a fresh review of other clauses cannot
    # count as approval of that unresolved item.
    pm = create_orchestrator(tmp_path, harness_config=detail.harness_config)
    pm.runner = team(pm.policy, pm.workspace, detail.harness_config, event_sink=pm.store.append_event)
    monkeypatch.setattr(pm.store, "get_project_detail", lambda pid: detail)
    original = pm.runner.run_pm_synthesize_spec

    def omit_clause(**kwargs):
        revised = original(**kwargs)
        revised.clauses[0].clause_id = "S2"
        return revised

    original_review = pm.runner.run_member_spec_review

    def approve_new_clause(**kwargs):
        review = original_review(**kwargs)
        review.clause_feedbacks[0].clause_id = "S2"
        return review

    monkeypatch.setattr(pm.runner, "run_pm_synthesize_spec", omit_clause)
    monkeypatch.setattr(pm.runner, "run_member_spec_review", approve_new_clause)
    recovery.resume(pm, "planning")
    assert team.syntheses[-1]["proposals"] == detail.proposals
    assert pm.get_status("planning").status == "blocked"
    assert not pm.store.list_work_orders("planning")
    assert "S1" in pm.store.get_latest_spec("planning").blocked_reason


def test_resume_requires_bound_authorization_and_complete_reviews(interrupted):
    _, detail = interrupted
    snapshot = detail.view.current_snapshot
    error = detail.events[-1]
    error.payload["error"] = str(HarnessTimeout("codex", "idle", True))
    assert recovery.can_resume_planning(detail, snapshot)
    for change in [
        lambda d: d.specs[-1].user_decisions_needed.append("ask first"),
        lambda d: d.workflow.plan.write_scope.append("additional"),
        lambda d: setattr(d.workflow, "revision", 2),
        lambda d: setattr(d.specs[-1], "version", 2),
        lambda d: setattr(d, "running", True),
        lambda d: d.spec_reviews["1"].pop(),
        lambda d: d.events[-1].payload.update(error="unrelated error"),
        lambda d: setattr(d.events[-2], "actor", "frontend"),
    ]:
        modified = detail.model_copy(deep=True)
        change(modified)
        assert not recovery.can_resume_planning(modified, snapshot)


@pytest.mark.parametrize("interrupted", [HarnessInterrupted("codex"), HarnessTimeout("codex", "idle", True)],
                         indirect=True)
def test_typed_interruption_survives_message_changes(interrupted):
    _, detail = interrupted
    snapshot = detail.view.current_snapshot
    failure = detail.events[-1].payload
    assert failure["backend"] == "codex" and failure["submitted"] is True
    assert failure["interruption"] in {"idle", "channel_closed"}
    failure["error"] = "new translated message"
    assert recovery.can_resume_planning(detail, snapshot)
    for key, value in (("submitted", False), ("backend", "antigravity"), ("interruption", "other")):
        modified = detail.model_copy(deep=True)
        modified.events[-1].payload[key] = value
        assert not recovery.can_resume_planning(modified, snapshot)
