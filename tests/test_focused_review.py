"""End-to-end tests for confirmed MVP amendments without real agent calls."""

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from pm_orchestrator import models as m, server
from pm_orchestrator.cli import DemoRunner
from pm_orchestrator.resolution import Resolution


URL = "/api/projects/focus"


@pytest.fixture
def team(monkeypatch):
    class Team(DemoRunner):
        rounds = []
        pause = False
        ask = False

        def __init__(self, policy, workspace, harness_config, **kwargs):
            super().__init__("contract", workspace, policy)
            self.harness_config = harness_config

        def close(self):
            pass

        def discussion(self, pid, role, actor, messages, schema, images, session):
            return schema(reply="MVP", plan="Show the list", write_scope=["frontend", "backend"])

        def run_pm_synthesize_spec(self, **kwargs):
            spec = super().run_pm_synthesize_spec(**kwargs)
            spec.clauses[0].details = "items regular and empty results"
            spec.clauses.append(m.SpecClause(clause_id="unchanged", title="static",
                owner_instance_id="frontend", details="keep title", required_reviewers=["qa"]))
            return spec

        def run_member_spec_review(self, **kwargs):
            spec, member = kwargs["spec"], kwargs["assignment"]
            self.rounds.append((spec.version, member.instance_id, [c.clause_id for c in spec.clauses]))
            review = super().run_member_spec_review(**kwargs)
            if self.pause and member.instance_id == "frontend":
                review.clause_feedbacks = [m.ClauseFeedback(clause_id="S1", decision="object",
                    basis_or_conflict="duplicate result", consequence="twice", resolution_condition="one result")]
            if spec.version == 1 and member.role_id == "qa":
                review.clause_feedbacks.append(m.ClauseFeedback(clause_id="unchanged",
                    decision="approve", basis_or_conflict="OK"))
            return review

        def run_pm_resolve_review(self, *, spec, brief, reviews):
            assert any(f.decision == "object" for r in reviews for f in r.clause_feedbacks)
            if self.ask:
                return Resolution(summary="scope", user_decisions_needed=["Change the approved scope?"])
            return Resolution(summary="Only one result", clauses=[dict(
                clause_id="S1", details=f"items single result v{spec.version + 1}")])

    monkeypatch.delenv("PM_AUTH_TOKEN", raising=False)
    monkeypatch.setattr(server, "RoutingAgentRunner", Team)
    monkeypatch.setattr(server, "probe_codex", lambda: SimpleNamespace(available=True, authenticated=True))
    monkeypatch.setattr(server, "codex_sandbox", lambda: True)
    monkeypatch.setattr("pm_orchestrator.harnesses.codex_sandbox", lambda: True)
    return Team


def start(client):
    created = client.post("/api/projects", json=dict(project_id="focus", user_request="list",
        mode="live", harness_config={"default_backend": "codex"}, sync=True))
    plan = created.json()["workflow"]["plan"]
    result = client.post(URL + "/execute", json=dict(plan=plan, sync=True))
    result.raise_for_status()
    return result.json()


def test_automatic_local_amendment_keeps_other_signatures(tmp_path, team):
    with TestClient(server.create_app(tmp_path)) as client:
        done = start(client)
    assert done["view"]["status"] == "completed"
    assert done["specs"][-1]["version"] == 2
    assert [ids for v, _, ids in team.rounds if v == 2] == [["S1"]] * 3
    qa = next(r for r in done["spec_reviews"]["2"] if r["role_id"] == "qa")
    assert {f["clause_id"] for f in qa["clause_feedbacks"]} == {"S1", "unchanged"}
    assert any(e["event_type"] == "spec.signature_reused" for e in done["events"])


def test_product_decision_cannot_be_auto_resolved(tmp_path, team):
    team.ask = True
    with TestClient(server.create_app(tmp_path)) as client:
        result = start(client)
        assert result["view"]["status"] == "waiting_user"
        assert result["awaiting_input"]["questions"] == ["Change the approved scope?"]
        assert not result["resume_available"] and not result["view"]["work_orders"]
        assert client.post(URL + "/turn", json={"text": "继续评审", "mode": "chat"}).status_code == 409


@pytest.mark.parametrize("via_chat", [False, True])
def test_blocked_revision_recovers_after_restart(tmp_path, team, via_chat):
    team.pause = True
    with TestClient(server.create_app(tmp_path)) as client:
        blocked = start(client)
        assert blocked["view"]["status"] == "blocked" and blocked["resume_available"]
        assert len(blocked["specs"]) == 3 and not blocked["view"]["work_orders"]
    team.pause = False
    with TestClient(server.create_app(tmp_path)) as client:
        question = client.post(URL + "/turn", json={"text": "为什么暂停评审？", "mode": "chat", "sync": True})
        assert question.json()["view"]["status"] == "blocked"
        command = {"text": "你检查一下 没问题后保持继续评审", "mode": "chat", "sync": True}
        result = (client.post(URL + "/turn", json=command) if via_chat else
                  client.post(URL + "/resume", json={"sync": True}))
        result.raise_for_status()
        updated = result.json()
        assert updated["view"]["status"] == "completed"
        assert updated["specs"][:-1] == blocked["specs"]
        assert updated["specs"][-1]["version"] == 4
        assert updated["workflow"]["plan"] == blocked["workflow"]["plan"]
        assert client.post(URL + "/turn", json=command).status_code == 409


def test_changed_snapshot_forbids_chat_resume(tmp_path, team):
    team.pause = True
    with TestClient(server.create_app(tmp_path)) as client:
        start(client)
        (tmp_path / "user.txt").write_text("new edit")
        assert not client.get(URL).json()["resume_available"]
        assert client.post(URL + "/turn", json={"text": "继续评审", "mode": "chat"}).status_code == 409


def test_disputed_clauses_are_persisted_and_still_require_signatures(tmp_path, team):
    from pm_orchestrator.recovery import can_resume_review

    team.pause = True
    with TestClient(server.create_app(tmp_path)) as client:
        detail = m.ProjectDetailResponse.model_validate(start(client))
    snapshot = detail.view.current_snapshot
    block = detail.events[-1]
    assert block.event_type == "spec.blocked" and block.payload["disputed_clauses"] == ["S1"]
    legacy = detail.model_copy(deep=True)
    del legacy.events[-1].payload["disputed_clauses"]
    assert can_resume_review(legacy, snapshot)
    legacy.specs[-1].blocked_reason += "\nPM veto"
    assert not can_resume_review(legacy, snapshot)

    detail.specs[-1].blocked_reason = "translated message"
    assert can_resume_review(detail, snapshot)
    block.payload["disputed_clauses"] = []
    assert not can_resume_review(detail, snapshot)
    block.payload["disputed_clauses"] = ["S1"]
    detail.spec_reviews[str(detail.specs[-1].version)].pop()
    assert not can_resume_review(detail, snapshot)


def test_pm_veto_prevents_focused_amendment(tmp_path, team, monkeypatch):
    original = team.run_pm_synthesize_spec

    def veto(self, **kwargs):
        spec = original(self, **kwargs)
        spec.blocked_reason = "PM veto"
        return spec

    monkeypatch.setattr(team, "run_pm_synthesize_spec", veto)
    team.pause = True
    with TestClient(server.create_app(tmp_path)) as client:
        blocked = start(client)
        assert not blocked["resume_available"]
        assert blocked["events"][-1]["payload"]["disputed_clauses"] == []
        assert not any(e["event_type"] == "spec.resolving" for e in blocked["events"])
        assert client.post(URL + "/resume", json={"sync": True}).status_code == 409
