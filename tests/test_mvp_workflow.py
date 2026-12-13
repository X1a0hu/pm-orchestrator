"""Exercise the live HTTP workflow with a deterministic, local-only team."""

import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest
from fastapi.testclient import TestClient

from pm_orchestrator import server
from pm_orchestrator.cancellation import checkpoint, stop_signal
from pm_orchestrator.cli import DemoRunner


URL = "/api/projects/mvp"
IDEA = "Export the list as CSV"


@pytest.fixture
def team(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "offline")
    monkeypatch.delenv("PM_AUTH_TOKEN", raising=False)

    class Team(DemoRunner):
        scenario_name = "contract"
        building = Event()
        release = Event()
        discussing = Event()
        finish_chat = Event()
        prompts = []

        def __init__(self, policy, workspace, harness_config, **kwargs):
            super().__init__(self.scenario_name, workspace, policy)
            self.harness_config = harness_config

        def close(self):
            pass

        def discussion(self, pid, role, actor, messages, schema, images, session):
            prompt = json.loads(messages[-1]["content"])
            self.prompts.append(prompt)
            if prompt["mode"] == "plan":
                if IDEA in prompt.get("follow_up", ""):
                    return schema(reply="Next version", plan=IDEA, write_scope=["export"])
                return schema(reply="MVP", plan="Show a list", write_scope=["backend", "frontend"])
            if prompt["message"] == "fail":
                raise RuntimeError("offline model failure")
            if prompt["message"] == "late":
                self.discussing.set()
                assert self.finish_chat.wait(8)
            if prompt["message"] == "wait":
                self.discussing.set()
                assert stop_signal.get().wait(8)
                checkpoint()
            # Even a model returning a new plan in chat cannot expand the approved scope.
            return schema(reply="Noted", follow_up=IDEA, plan="Change everything", write_scope=["export"])

        def run_pm_intake(self, **kwargs):
            self.building.set()
            assert self.release.wait(8)
            checkpoint()
            return super().run_pm_intake(**kwargs)

    monkeypatch.setattr(server, "RoutingAgentRunner", Team)
    return Team


def start_mvp(client):
    response = client.post("/api/projects", json=dict(
        mode="live", project_id="mvp", user_request="Show a list", sync=True))
    response.raise_for_status()
    detail = response.json()
    assert detail["workflow"]["mode"] == "plan"
    assert not detail["view"]["work_orders"] and not detail["brief"]
    plan = detail["workflow"]["plan"]
    assert plan["content"] == "Show a list"
    return plan


def test_mvp_chat_preserves_execution_and_carries_ideas_to_next_plan(tmp_path, team):
    with TestClient(server.create_app(tmp_path)) as client, ThreadPoolExecutor() as pool:
        plan = start_mvp(client)
        execution = pool.submit(client.post, URL + "/execute", json=dict(plan=plan, sync=True))
        try:
            assert team.building.wait(5)
            assert client.post(URL + "/execute", json=dict(plan=plan)).status_code == 409
            assert client.post(URL + "/turn", json=dict(mode="plan", text="replace MVP")).status_code == 409
            chat = client.post(URL + "/turn", json=dict(mode="chat", text=IDEA, sync=True))
            chat.raise_for_status()
            assert not execution.done()
            assert chat.json()["messages"][-1]["content"] == "Noted"
            current = client.get(URL).json()
            assert current["running"] and current["executing"] and not current["discussing"]
            assert current["workflow"]["mode"] == "execute" and current["workflow"]["plan"] == plan
            assert IDEA in current["workflow"]["follow_up"]
        finally:
            team.release.set()
        execution.result(timeout=5).raise_for_status()
        done = client.get(URL).json()
        assert done["view"]["status"] == "completed" and not done["running"]
        assert (tmp_path / "frontend/result.txt").exists() and not (tmp_path / "export").exists()
        assert IDEA not in done["brief"]["user_request"]

    with TestClient(server.create_app(tmp_path)) as client:
        assert IDEA in client.get(URL).json()["workflow"]["follow_up"]
        more = client.post(URL + "/turn", json=dict(text="How should that work?", mode="chat", sync=True))
        more.raise_for_status()
        assert IDEA in team.prompts[-1]["follow_up"]
        assert more.json()["view"]["status"] == "completed"
        assert more.json()["view"]["work_orders"] == done["view"]["work_orders"]
        assert more.json()["view"]["code_accepted"] and more.json()["workflow"]["plan"] == plan
        next_turn = client.post(URL + "/turn", json=dict(text="Plan the next version", mode="plan", sync=True))
        next_turn.raise_for_status()
        draft = next_turn.json()["workflow"]["plan"]
        assert IDEA in team.prompts[-1]["follow_up"] and draft["content"] == IDEA
        assert draft["revision"] > plan["revision"] and draft["token"] != plan["token"]
        assert not (tmp_path / "export").exists()


def test_confirmed_next_plan_hides_prior_batch_before_and_after_dispatch(tmp_path, team):
    team.release.set()
    with TestClient(server.create_app(tmp_path)) as client:
        first = client.post(URL + "/execute", json=dict(plan=start_mvp(client), sync=True)).json()
        assert first["current_order_ids"]
        plan = client.post(URL + "/turn", json=dict(mode="plan", text="Adjust list", sync=True)).json()
        team.release.clear()
        team.building.clear()
        try:
            admitted = client.post(URL + "/execute", json=dict(plan=plan["workflow"]["plan"])).json()
            assert admitted["current_order_ids"] == []
            assert team.building.wait(5)
            planning = client.get(URL).json()
            assert planning["current_order_ids"] == []
            assert planning["view"]["work_orders"] == first["view"]["work_orders"]
        finally:
            team.release.set()
    with TestClient(server.create_app(tmp_path)) as client:
        done = client.get(URL).json()
        assert done["current_order_ids"]
        assert set(done["current_order_ids"]).isdisjoint(first["current_order_ids"])


def test_stop_discussion_does_not_cancel_confirmed_work(tmp_path, team):
    with TestClient(server.create_app(tmp_path)) as client, ThreadPoolExecutor() as pool:
        plan = start_mvp(client)
        execution = pool.submit(client.post, URL + "/execute", json=dict(plan=plan, sync=True))
        try:
            assert team.building.wait(5)
            chat = pool.submit(client.post, URL + "/turn", json=dict(text="wait", mode="chat", sync=True))
            assert team.discussing.wait(5)
            current = client.get(URL).json()
            assert current["executing"] and current["discussing"] and current["running"]
            assert client.post(URL + "/turn", json=dict(text="duplicate", mode="chat")).status_code == 409
            assert client.post(URL + "/stop?lane=discussion").json()["stopping"]
            chat.result(timeout=5).raise_for_status()
            current = client.get(URL).json()
            assert current["executing"] and not current["discussing"]
            assert current["workflow"]["plan"] == plan and not current["workflow"]["follow_up"]
        finally:
            team.release.set()
        execution.result(timeout=5).raise_for_status()
        assert client.get(URL).json()["view"]["status"] == "completed"


def test_discussion_failure_does_not_block_execution(tmp_path, team):
    with TestClient(server.create_app(tmp_path)) as client, ThreadPoolExecutor() as pool:
        plan = start_mvp(client)
        execution = pool.submit(client.post, URL + "/execute", json=dict(plan=plan, sync=True))
        try:
            assert team.building.wait(5)
            before = client.get(URL).json()
            failed = client.post(URL + "/turn", json=dict(mode="chat", text="fail", sync=True))
            assert failed.status_code == 500
            current = client.get(URL).json()
            assert current["executing"] and not current["discussing"]
            assert current["workflow"] == before["workflow"] and current["view"] == before["view"]
            assert current["events"][-1]["event_type"] == "conversation.error"
        finally:
            team.release.set()
        execution.result(timeout=5).raise_for_status()
        assert client.get(URL).json()["view"]["status"] == "completed"


def test_approval_is_independent_of_follow_up_chat(tmp_path, team):
    team.scenario_name = "devops"
    team.release.set()
    with TestClient(server.create_app(tmp_path)) as client, ThreadPoolExecutor() as pool:
        plan = start_mvp(client)
        started = client.post(URL + "/execute", json=dict(plan=plan, sync=True))
        started.raise_for_status()
        assert started.json()["view"]["status"] == "waiting_approval"
        pending, = started.json()["view"]["pending_approvals"]
        chat = client.post(URL + "/turn", json=dict(mode="chat", text="approved", sync=True))
        chat.raise_for_status()
        assert chat.json()["view"]["pending_approvals"] == [pending]
        assert not chat.json()["approval_decisions"]
        assert client.post(URL + "/turn", json=dict(mode="plan", text="next version")).status_code == 409

        late_reply = pool.submit(client.post, URL + "/turn", json=dict(mode="chat", text="late", sync=True))
        try:
            assert team.discussing.wait(5)
            decision = client.post(URL + "/approvals/" + pending["approval_id"],
                                   json=dict(approved=True, approver="release-owner", sync=True))
            decision.raise_for_status()
            assert decision.json()["view"]["status"] == "completed" and not late_reply.done()
        finally:
            team.finish_chat.set()
        late_reply.result(timeout=5).raise_for_status()
        done = client.get(URL).json()
        assert done["view"]["status"] == "completed" and not done["view"]["pending_approvals"]
        assert len(done["approval_decisions"]) == 1 and IDEA in done["workflow"]["follow_up"]
