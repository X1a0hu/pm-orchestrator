"""Exercise delivery authorization through HTTP without a model, Git or a live service."""

import json
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from pm_orchestrator import models as m, server


pytestmark = pytest.mark.default_features
URL = "/api/projects/trip"
TARGET = "src/travel_agent/label.txt"
CREATE = dict(mode="live", project_id="trip", workflow="plan", user_request="Save button", sync=True)


@pytest.fixture
def site(tmp_path, monkeypatch):
    from pm_orchestrator import delivery

    repo = tmp_path / "repo"
    other = tmp_path / "other"
    releases = tmp_path / "releases"
    for folder in (repo, other, releases):
        folder.mkdir(mode=0o700)
    path = tmp_path / "delivery.json"
    path.write_text(json.dumps(dict(workspace=str(repo), releases=str(releases),
                                   remote="git@private.example.invalid:team/trip.git")))
    path.chmod(0o600)
    monkeypatch.setenv("PM_DELIVERY_CONFIG", str(path))
    monkeypatch.delenv("PM_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("PM_AUTH_TOKEN_FILE", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "offline")
    monkeypatch.setattr(server, "OpenAICompatibleClient",
                        lambda config: SimpleNamespace(client=SimpleNamespace(close=lambda: None)))
    calls = []

    class Team:
        def __init__(self, policy, workspace, harness_config, **kwargs):
            self.workspace = workspace
            self.harness_config = harness_config

        def close(self):
            pass

        def discussion(self, pid, role, actor, messages, schema, images, session):
            text = json.loads(messages[-1]["content"])["message"]
            # Even a reply containing a complete-looking plan must respect the user's mode and questions.
            return schema(reply="OK", plan=text, write_scope=["scripts/deploy.py" if text == "outside" else TARGET],
                          blocking_questions=["Which button?"] if text == "unclear" else [])

        def run_pm_intake(self, *, project_id, user_request, **kwargs):
            return m.RequirementBrief(project_id=project_id, user_request=user_request, summary="label",
                acceptance_criteria=[dict(id="A", description="Save", verifiable_by="dev")],
                selected_members=[dict(instance_id="dev", role_id="implementer", write_scope=[TARGET],
                                       deliverable_owner_for=["A"], rationale="label")])

        def run_member_execution(self, *, spec, work_order, **kwargs):
            self.workspace.write_file(TARGET, "保存", write_scope=work_order.write_scope, instance_id="dev")
            return m.Deliverable(order_id=work_order.order_id, instance_id="dev", role_id="implementer",
                spec_version=spec.version, base_snapshot=work_order.base_snapshot, summary="Changed",
                result_snapshot=self.workspace.compute_snapshot(), changed_files=[TARGET], criteria_claimed=["A"],
                self_check_commands=[m.CommandExecutionRecord(command="compare label",
                    exit_code=int(self.workspace.read_file(TARGET) != "保存"), snapshot_hash=self.workspace.compute_snapshot())],
                unresolved_issues=["Required verification failed"] if "blocked" in work_order.goal else []), []

    def deliver(store, pid, workspace, config):
        view = store.get_project_view(pid)
        calls.append((pid, Path(workspace.root_path), view.status, view.code_accepted))

    monkeypatch.setattr(server, "RoutingAgentRunner", Team)
    monkeypatch.setattr(delivery, "deliver", deliver)

    def client(auth_token="test-token"):
        app = server.create_app(repo, auth_token=auth_token, allowed_workspace_roots=[repo, other])
        return TestClient(app, headers={"X-PM-Token": "test-token"})

    return SimpleNamespace(repo=repo, other=other, config=path, calls=calls, client=client)


def test_auto_execute_confirms_and_delivers_once_after_acceptance(site):
    with site.client() as client:
        config = client.get("/api/config")
        assert config.json()["auto_delivery_enabled"] is True
        assert "private.example.invalid" not in config.text
        response = client.post("/api/projects", json=dict(CREATE, auto_execute=True))
        response.raise_for_status()
        detail = response.json()
        assert detail["auto_delivery_enabled"] and detail["workflow"]["mode"] == "execute"
        assert (site.repo / TARGET).read_text() == "保存"
        confirmed, = [event for event in detail["events"] if event["event_type"] == "plan.confirmed"]
        assert confirmed["payload"]["scope"] == [TARGET]
        assert client.get(URL).json()["auto_delivery_enabled"]
        client.post(URL + "/turn", json=dict(text="progress?", mode="chat", sync=True)).raise_for_status()
        assert site.calls == [("trip", site.repo, "completed", True)]


def test_blocked_model_retry_waits_for_manual_delivery_even_in_authorized_workspace(site, monkeypatch):
    from pm_orchestrator.harnesses import RoutingAgentRunner
    from test_cross_review import Team, config, project

    monkeypatch.setenv("PM_FEATURES_PRESET", "full")
    pm = project(site.repo, config())
    with pm.store:
        assert pm.store.get_project_view("p").status == "blocked"
        pm.store.set_project_meta("p", harness_config=config(qa="reader"))
    team = Team()
    team.client = SimpleNamespace(close=lambda: None)
    monkeypatch.setattr(server, "RoutingAgentRunner", RoutingAgentRunner)
    monkeypatch.setattr(server, "OpenAICompatibleClient", lambda config: team)
    with site.client() as client:
        response = client.post("/api/projects/p/resume", json={"sync": True})
        response.raise_for_status()
        detail = response.json()
        assert detail["view"]["code_accepted"] and detail["auto_delivery_enabled"] and detail["delivery_ready"]
        completed, = [e for e in detail["events"] if e["event_type"] == "project.completed"]
        assert completed["payload"]["review_only"] is True
        assert team.calls == [("qa", "reader"), ("final", "reader")]
        assert not site.calls
        client.post("/api/projects/p/deliver", json={"sync": True}).raise_for_status()
        assert site.calls == [("p", site.repo, "completed", True)]


@pytest.mark.parametrize("restriction", [dict(phase="cross_review"), dict(phase="qa_recheck"),
                                          dict(phase="rework", extra_rework_ids=["dev"])])
def test_restricted_resumption_is_not_publication_permission_even_after_interruption(restriction):
    from pm_orchestrator.delivery import automatic_completion

    def event(seq, name, **payload):
        return m.ProjectEvent(project_id="trip", actor="pm", event_type=name, seq=seq, payload=payload)

    events = [event(1, "batch.started"), event(2, "project.resumed", **restriction),
              event(3, "project.stopped"), event(4, "project.resumed"), event(5, "project.completed")]
    assert not automatic_completion(events, 3)
    events.extend([event(6, "plan.confirmed"), event(7, "batch.started"), event(8, "project.completed")])
    assert automatic_completion(events, 5)
    assert not automatic_completion(events, 8)
    events[-1].payload["review_only"] = True
    assert not automatic_completion(events, 5)


@pytest.mark.parametrize("automatic", [False, True])
def test_question_consumes_auto_permission_and_only_a_new_plan_can_start(site, automatic):
    with site.client() as client:
        response = client.post("/api/projects", json=dict(CREATE, user_request="unclear", auto_execute=True))
        response.raise_for_status()
        question = response.json()
        assert question["workflow"]["plan"] is None and not question["view"]["work_orders"]
        assert not site.calls and not (site.repo / TARGET).exists()
        assert client.post(URL + "/deliver", json={"sync": True}).status_code == 409
        turn = dict(mode="plan", text="Use the header", sync=True)
        if automatic:
            turn["auto_execute"] = True
        response = client.post(URL + "/turn", json=turn)
        response.raise_for_status()
        detail = response.json()
        assert detail["workflow"]["plan"]["content"] == "Use the header"
        if not automatic:
            assert detail["view"]["status"] == "plan" and not site.calls
            assert not (site.repo / TARGET).exists()
            response = client.post(URL + "/execute", json=dict(plan=detail["workflow"]["plan"], sync=True))
            response.raise_for_status()
            detail = response.json()
        assert detail["view"]["code_accepted"]
        assert site.calls == [("trip", site.repo, "completed", True)]


def test_unaccepted_execution_never_delivers(site):
    with site.client() as client:
        response = client.post("/api/projects", json=dict(CREATE, user_request="blocked", auto_execute=True))
        response.raise_for_status()
        assert response.json()["view"]["status"] == "blocked"
        assert client.post(URL + "/deliver", json={"sync": True}).status_code == 409
        assert not site.calls


def test_out_of_scope_automatic_plan_stays_a_draft(site):
    with site.client() as client:
        response = client.post("/api/projects", json=dict(CREATE, user_request="outside", auto_execute=True))
        assert response.status_code == 409
        detail = client.get(URL).json()
        assert detail["workflow"]["mode"] == "plan"
        assert detail["workflow"]["plan"]["write_scope"] == ["scripts/deploy.py"]
        assert not any(event["event_type"] == "plan.confirmed" for event in detail["events"])
        assert not detail["view"]["work_orders"] and not site.calls
        assert not (site.repo / TARGET).exists() and not (site.repo / "scripts/deploy.py").exists()


@pytest.mark.parametrize("value", ["true", "yes", 1])
def test_automatic_execution_requires_explicit_json_boolean(site, value):
    with site.client() as client:
        response = client.post("/api/projects", json=dict(CREATE, auto_execute=value))
        assert response.status_code == 422
        assert client.get(URL).status_code == 404
        draft = client.post("/api/projects", json=CREATE).json()
        response = client.post(URL + "/turn", json=dict(text="new", mode="plan", auto_execute=value, sync=True))
        assert response.status_code == 422
        assert client.get(URL).json()["workflow"] == draft["workflow"]
        assert not site.calls and not (site.repo / TARGET).exists()


def test_retry_rejects_changes_since_acceptance(site):
    with site.client() as client:
        response = client.post("/api/projects", json=dict(CREATE, auto_execute=True))
        response.raise_for_status()
        (site.repo / TARGET).write_text("external edit")
        assert not client.get(URL).json()["delivery_ready"]
        response = client.post(URL + "/deliver", json={"sync": True})
        assert response.status_code == 409 and "工作区已变化" in response.json()["detail"]
        assert (site.repo / TARGET).read_text() == "external edit"
        assert site.calls == [("trip", site.repo, "completed", True)]


def test_delivery_admission_pauses_the_queue_only_after_validation(site, monkeypatch):
    emit = server.PMOrchestrator._event

    def add_after_build(pm, pid, event, *args, **kwargs):
        emit(pm, pid, event, *args, **kwargs)
        if event == "project.completed":
            item = m.QueuedTurn(queued_id="a" * 16, mode="chat", text="while building")
            pm.store.queue_turn(pid, pm.store.get_project_meta(pid)["created_at"], item.queued_id, item)

    monkeypatch.setattr(server.PMOrchestrator, "_event", add_after_build)
    with site.client() as client:
        detail = client.post("/api/projects", json=dict(CREATE, auto_execute=True)).raise_for_status().json()
        assert [q["paused"] for q in detail["pending_turns"]] == [True]
        body = dict(queue_action="add", mode="chat", text="before retry", queued_id="b" * 16,
                    workspace=detail["workspace_path"], created_at=detail["created_at"])
        client.post(URL + "/queue", json=body).raise_for_status()
        (site.repo / TARGET).write_text("external edit")
        assert client.post(URL + "/deliver", json={"sync": True}).status_code == 409
        assert [q["paused"] for q in client.get(URL).json()["pending_turns"]] == [True, False]
        (site.repo / TARGET).write_text("保存")
        result = client.post(URL + "/deliver", json={"sync": True}).raise_for_status().json()
        assert [q["paused"] for q in result["pending_turns"]] == [True, True]
        assert [e["payload"]["action"] for e in result["events"] if e["event_type"] == "queue.changed"] == [
            "add", "pause", "add", "pause"]
        assert site.calls == [("trip", site.repo, "completed", True)] * 2


@pytest.mark.parametrize("auth_token", [None, "test-token"])
def test_delivery_requires_authentication_and_private_config(site, auth_token):
    if auth_token:
        site.config.chmod(0o644)
    with site.client(auth_token) as client:
        assert client.get("/api/config").json()["auto_delivery_enabled"] is False
        response = client.post("/api/projects", json=dict(CREATE, auto_execute=True))
        assert response.status_code == 403
        assert not site.calls and not (site.repo / TARGET).exists()


def test_chat_demo_and_unauthenticated_requests_cannot_enable_automatic_execution(site):
    with site.client() as client:
        client.headers.pop("X-PM-Token")
        assert client.post("/api/projects", json=dict(CREATE, auto_execute=True)).status_code == 401
        assert client.post(URL + "/deliver", json={"sync": True}).status_code == 401
        client.headers["X-PM-Token"] = "test-token"
        for override in ({"workflow": "chat"}, {"mode": "demo", "demo_scenario": "button"}):
            response = client.post("/api/projects", json=dict(CREATE, auto_execute=True, **override))
            assert response.status_code == 400
        client.post("/api/projects", json=dict(CREATE, workflow="chat")).raise_for_status()
        response = client.post(URL + "/turn", json=dict(text="do it", mode="chat", auto_execute=True, sync=True))
        assert response.status_code == 400
        assert not client.get(URL).json()["view"]["work_orders"]
        demo = client.post("/api/projects", json=dict(mode="demo", demo_scenario="button", sync=True)).json()
        assert demo["view"]["code_accepted"] and not demo["auto_delivery_enabled"]
        assert not site.calls and not (site.repo / TARGET).exists()


@pytest.mark.parametrize("configured", [False, True])
def test_other_workspace_or_missing_configuration_allows_only_manual_execution(site, monkeypatch, configured):
    if not configured:
        monkeypatch.delenv("PM_DELIVERY_CONFIG")
    target = site.other if configured else site.repo
    create = dict(CREATE, workspace_path=str(target))
    with site.client() as client:
        assert client.get("/api/config").json()["auto_delivery_enabled"] is configured
        response = client.post("/api/projects", json=dict(create, auto_execute=True))
        assert response.status_code == 403
        draft = client.post("/api/projects", json=create).json()
        assert not draft["auto_delivery_enabled"] and not client.get(URL).json()["auto_delivery_enabled"]
        response = client.post(URL + "/turn", json=dict(mode="plan", text="new", auto_execute=True, sync=True))
        assert response.status_code == 403
        assert not (target / TARGET).exists()
        result = client.post(URL + "/execute", json=dict(plan=draft["workflow"]["plan"], sync=True))
        assert result.json()["view"]["code_accepted"] and not site.calls
        assert (target / TARGET).read_text() == "保存"
        assert client.post(URL + "/deliver", json={"sync": True}).status_code == 403
        assert not site.calls


def test_delivery_cannot_be_started_twice_while_async_job_is_running(site, monkeypatch):
    from pm_orchestrator import delivery

    started, release = Event(), Event()
    deliver = delivery.deliver

    def wait_for_release(store, pid, workspace, config):
        deliver(store, pid, workspace, config)
        store.append_event(m.ProjectEvent(project_id=pid, actor="system", event_type="delivery.progress",
            payload=dict(status="running", stage="tests", summary="Testing")))
        started.set()
        assert release.wait(5)

    monkeypatch.setattr(delivery, "deliver", wait_for_release)
    with site.client() as client:
        try:
            response = client.post("/api/projects", json=dict(CREATE, auto_execute=True, sync=False))
            assert response.status_code == 202 and response.json()["running"]
            assert started.wait(5)
            detail = client.get(URL).json()
            assert detail["executing"] and detail["delivery"]["status"] == "running"
            assert client.post(URL + "/deliver", json={"sync": False}).status_code == 409
        finally:
            release.set()
    assert site.calls == [("trip", site.repo, "completed", True)]

    def complete(store, pid, workspace, config):
        deliver(store, pid, workspace, config)
        store.update_project_status(pid, deployed_to_production=True)
        store.append_event(m.ProjectEvent(project_id=pid, actor="system", event_type="delivery.completed",
            payload=dict(status="completed", stage="completed", summary="Live")))

    monkeypatch.setattr(delivery, "deliver", complete)
    with site.client() as client:
        # A progress event without a terminal outcome must not look live after a restart.
        interrupted = client.get(URL).json()["delivery"]
        assert interrupted["status"] == "failed" and interrupted["retryable"]
        retry = client.post(URL + "/deliver", json={"sync": True})
        assert retry.status_code == 200 and retry.json()["delivery"]["status"] == "completed"
        assert client.post(URL + "/deliver", json={"sync": True}).status_code == 409
        assert site.calls == [("trip", site.repo, "completed", True)] * 2
