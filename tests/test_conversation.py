import base64
import json
from threading import Barrier, Event

import pytest
from fastapi.testclient import TestClient

from pm_orchestrator.cancellation import checkpoint, stop_signal
from pm_orchestrator.harnesses import RoutingAgentRunner
from pm_orchestrator.interfaces import PolicyViolationError
from pm_orchestrator.server import create_app
from pm_orchestrator.workspace import WorkspaceManager


@pytest.fixture
def history(monkeypatch):
    calls = []
    barrier = Barrier(2, timeout=4)
    monkeypatch.setenv("OPENAI_API_KEY", "offline")

    def reply(self, pid, role, actor, messages, schema, images, session):
        data = json.loads(messages[-1]["content"])
        calls.append((pid, role, data, session))
        if role != "pm":
            barrier.wait()
            return schema(reply=role + " suggestion", memory=role + " notes")
        if data["message"] == "consult" and "advice" not in data:
            return schema(reply="check layout", consult=["ui", "implementer", "pm"])
        if data["message"] == "read" and "chunks" not in data:
            return schema(reply="", reads=[dict(path=p) for p in ("src.txt", ".env", "../test", "alias")])
        return schema(reply="OK", plan="change a label", write_scope=["src/**"], memory="PM notes")

    monkeypatch.setattr(RoutingAgentRunner, "discussion", reply)
    return calls


def start(client, text="hello", **kwargs):
    response = client.post("/api/projects", json=dict(mode="live", user_request=text, sync=True, **kwargs))
    response.raise_for_status()
    return response.json()


def test_read_only_even_with_noninteractive_and_legacy_answer(tmp_path, history):
    (tmp_path / ".env").write_text("SECRET=hidden")
    (tmp_path / "src.txt").write_text("example")
    (tmp_path / "alias").symlink_to(tmp_path / ".env")
    with TestClient(create_app(tmp_path)) as client:
        result = start(client, "read", interactive=False, project_id="one", workflow="chat",
            attachments=[dict(name="notes.md", mime="text/plain", data=base64.b64encode(b"note").decode())])
        assert result["workflow"]["mode"] == "chat" and not result["workflow"]["plan"]
        assert not result["specs"] and not result["brief"] and not result["view"]["work_orders"]
        assert history[-1][2]["attachments"][0]["text"] == "note"
        assert not (tmp_path / "notes.md").exists()
        chunks = history[-1][2]["chunks"]
        assert "example" in chunks[0]["numbered_content"] and all("error" in c for c in chunks[1:])
        assert "hidden" not in str(history)
        for answer in ("好的", "继续", "开始实施"):
            r = client.post("/api/projects/one/answer", json=dict(sync=True, answer=answer))
            assert r.json()["view"]["status"] == "chat" and not r.json()["view"]["work_orders"]


def test_consultation_excerpts_exclude_private_context(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "offline")

    def reply(self, pid, role, actor, messages, schema, images, session):
        if role == "pm":
            return schema(reply="check token=private123", consult=["ui"], memory="private notes")
        return schema(reply="password=hidden " + "x" * 1300, memory="private notes")

    monkeypatch.setattr(RoutingAgentRunner, "discussion", reply)
    with TestClient(create_app(tmp_path)) as client:
        first = start(client, project_id="one")
        question, answer = [e["payload"] for e in first["events"] if e["event_type"].startswith("consult.")]
        assert question == {"excerpt": "check [已隐藏]"}
        assert answer == {"excerpt": ("[已隐藏] " + "x" * 1300)[:1200] + "…"}
        attached = start(client, project_id="two", attachments=[
            dict(name="note", mime="text/plain", data=base64.b64encode(b"private").decode())])
        assert [e["payload"] for e in attached["events"] if e["event_type"].startswith("consult.")] == [
            {"excerpt_omitted": "attachments"}] * 2


def test_consultation_isolation_restart_and_model_handoff(tmp_path, history):
    with TestClient(create_app(tmp_path)) as client:
        first = start(client, "consult", project_id="one")
        assert set(first["workflow"]["consultants"]) == {"ui", "implementer"}
        assert len({c[3] for c in history}) == 3
        assert history[-1][2]["advice"]["ui"] == "ui suggestion"
        exchanges = {(e["event_type"], e["actor"]): e["payload"] for e in first["events"]
                     if e["event_type"].startswith("consult.")}
        for role in ("ui", "implementer"):
            assert exchanges["consult.started", role] == {"excerpt": "check layout"}
            assert exchanges["consult.completed", role] == {"excerpt": f"{role} suggestion"}
        start(client, project_id="two")
        assert history[-1][2]["memory"] == "" and history[-1][3] != history[0][3]
    with TestClient(create_app(tmp_path)) as client:
        url = "/api/projects/one"
        client.post(url + "/turn", json=dict(sync=True, text="consult")).raise_for_status()
        assert history[-1][3] == history[0][3]
        assert {c[2]["memory"] for c in history[-4:]} == {"PM notes", "ui notes", "implementer notes"}
        row = next(p for p in client.get("/api/projects").json()["projects"] if p["project_id"] == "one")
        client.post(url + "/harness", json=dict(workspace=str(tmp_path), created_at=row["created_at"],
                    config=dict(default_backend="custom_api", default_model="other"))).raise_for_status()
        client.post(url + "/turn", json=dict(sync=True, text="go")).raise_for_status()
        assert history[-1][3] != history[0][3] and history[-1][2]["memory"] == "PM notes"


def test_plan_stale_scope_and_revision(tmp_path, history):
    with TestClient(create_app(tmp_path)) as client:
        first = start(client, workflow="plan", project_id="p")["workflow"]["plan"]
        url = "/api/projects/p"
        def rejected(plan):
            assert client.post(url + "/execute", json=dict(sync=True, plan=plan)).status_code == 409
        rejected(dict(first, write_scope=["."]))
        second = client.post(url + "/turn", json=dict(text="revise", mode="plan", sync=True)).json()["workflow"]["plan"]
        assert second["revision"] == 2
        rejected(first)
        (tmp_path / "file").write_text("new content")
        rejected(second)
        client.post(url + "/turn", json=dict(text="继续", sync=True)).raise_for_status()
        assert history[-1][2]["changed"]
        assert not client.get(url).json()["workflow"]["plan"]
        assert client.post(url + "/turn", json=dict(text="yes", mode="execute")).status_code == 422
        workspace = WorkspaceManager(tmp_path)
        workspace.authorized_scope = first["write_scope"]
        with pytest.raises(PolicyViolationError):
            workspace.write_file("other", "forbidden", write_scope=["."])


def test_plan_from_chat_repairs_prose_without_another_user_turn(tmp_path, history, monkeypatch):
    with TestClient(create_app(tmp_path)) as client:
        start(client, "build the smallest version", project_id="p", workflow="chat")
        calls = []

        def reply(self, pid, role, actor, messages, schema, images, session):
            data = json.loads(messages[-1]["content"])
            calls.append(data)
            if "incomplete_reply" not in data:
                return schema(reply="Let's build the skeleton.")
            return schema(reply="Ready", plan="Add entry point", write_scope=["src/main.py"],
                          choices=["More options?"])

        monkeypatch.setattr(RoutingAgentRunner, "discussion", reply)
        result = client.post("/api/projects/p/turn", json=dict(text="plan", mode="plan", sync=True)).json()
        assert len(calls) == 2 and calls[1]["original_request"] == "build the smallest version"
        assert calls[1]["incomplete_reply"] == "Let's build the skeleton."
        assert result["workflow"]["plan"]["write_scope"] == ["src/main.py"]
        assert len(result["messages"]) == 4 and not result["messages"][-1]["metadata"]["choices"]
        assert not result["view"]["work_orders"] and not (tmp_path / "src").exists()


def test_blockers_shown_together_prevent_authorization(tmp_path, history, monkeypatch):
    def reply(self, pid, role, actor, messages, schema, images, session):
        history.append(session)
        return schema(reply="Missing information", blocking_questions=["Which source?", "Which target?"],
                      plan="Incomplete", write_scope=["src"], choices=["A", "B"])

    monkeypatch.setattr(RoutingAgentRunner, "discussion", reply)
    with TestClient(create_app(tmp_path)) as client:
        result = start(client, workflow="plan")
        assert len(history) == 1 and result["workflow"]["plan"] is None
        msg = result["messages"][-1]
        assert "1. Which source?\n2. Which target?" in msg["content"] and not msg["metadata"]["choices"]


def test_stop_discards_result(tmp_path, monkeypatch, history):
    started = Event()
    def block(self, *args):
        started.set()
        assert stop_signal.get().wait(4)
        checkpoint()
    monkeypatch.setattr(RoutingAgentRunner, "discussion", block)
    with TestClient(create_app(tmp_path)) as client:
        client.post("/api/projects", json=dict(mode="live", project_id="p", user_request="test")).raise_for_status()
        assert started.wait(4)
        assert client.post("/api/projects/p/stop").json()["stopping"]
    with TestClient(create_app(tmp_path)) as client:
        detail = client.get("/api/projects/p").json()
        assert not detail["running"] and detail["view"]["status"] == "stopped"
        assert detail["events"][-1]["event_type"] == "project.stopped"
