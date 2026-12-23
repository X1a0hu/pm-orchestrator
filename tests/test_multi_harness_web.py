from fastapi.testclient import TestClient

from pm_orchestrator.harnesses import RoutingAgentRunner
from pm_orchestrator.server import create_app
from test_multi_harness_stage_a import fakes


def test_custom_api(fakes):
    path = "/api/harnesses/custom-api"
    with TestClient(create_app(fakes, auth_token="token")) as client:
        assert client.get("/api/harnesses").status_code == 401
        assert client.post(path, json={}).status_code == 401
        client.headers["Authorization"] = "Bearer token"
        data = client.get("/api/harnesses").json()
        assert {p["id"] for p in data["presets"]} == {"deepseek", "gemini", "openrouter", "siliconflow", "openai", "custom"}
        assert not data["custom_api"]["configured"]
        response = client.post(path, json={"preset": "deepseek", "api_key": "sk-sensitive-1234"})
        assert "sensitive" not in response.text
        view = response.json()["custom_api"]
        assert view["masked_api_key"] == "sk-****1234"
        assert view["base_url"] == "https://api.deepseek.com/v1" and view["model"] == "deepseek-chat"
        updated = client.post(path, json={"model": "deepseek-reasoner"}).json()["custom_api"]
        assert updated["masked_api_key"] == view["masked_api_key"]
        assert client.get("/api/config").json()["llm"]["model"] == "deepseek-reasoner"
        for url in ("file:///tmp", "https://user:pass@example.org", "https://:pass@example.org"):
            assert client.post(path, json={"base_url": url}).status_code == 400


def test_mixed_web(fakes, monkeypatch):
    monkeypatch.delenv("PM_AUTH_TOKEN")
    intake = RoutingAgentRunner.run_pm_intake

    def undecided_preferences(self, **kwargs):
        brief = intake(self, **kwargs)
        brief.open_questions = ["Button color?", "Spacing?"]
        brief.selected_members = [a for a in brief.selected_members if a.role_id != "qa"]
        return brief

    monkeypatch.setattr(RoutingAgentRunner, "run_pm_intake", undecided_preferences)
    (fakes.parent / "skip-release").touch()
    cfg = {"default_backend": "codex", "default_model": "reviewer", "role_bindings": {
        "implementer": {"backend": "codex", "model": "writer"},
        **{name: {"backend": "antigravity", "model": "designer"} for name in ("ui", "implementer-frontend")}}}
    with TestClient(create_app(fakes)) as client:
        response = client.post("/api/projects", json=dict(mode="live", user_request="build", project_id="p",
            harness_config=cfg, sync=True, workflow="plan", change_intent="refactor"))
        assert response.status_code == 201, response.text[:500]
        assert not response.json()["view"]["work_orders"]
        confirm = dict(plan=response.json()["workflow"]["plan"], sync=True)
        response = client.post("/api/projects/p/execute", json=confirm)
        assert response.status_code == 200, response.text[:500]
        assert client.post("/api/projects/p/execute", json=confirm).status_code == 409
        detail = response.json()
        assert detail["current_step"] == 5 and detail["view"]["status"] == "completed", detail["events"][-2:]
        assert not detail["brief"]["open_questions"] and detail["workflow"]["mode"] == "execute"
        assert sum(o["role_id"] == "qa" for o in detail["view"]["work_orders"]) == 1
        assert (fakes / "backend/new").read_text() == "ok"
        assert client.get("/api/projects").json()["projects"][0]["harness_config"] == cfg
        assert client.get("/api/projects/p").json()["harness_config"] == cfg
        stream = client.get("/api/projects/p/events/stream?once=true").text
        assert "harness.activity" in stream and "write_to_file" in stream and "never-publish-secret" not in stream
        result = client.post("/api/projects/p/iterate", json=dict(feedback="check", sync=True))
        assert result.status_code == 200 and result.json()["view"]["status"] == "completed", result.text[:500]
        assert result.json()["messages"][-1]["kind"] == "chat"
        assert result.json()["workflow"]["plan"] == confirm["plan"]


def test_preflight(fakes, monkeypatch):
    monkeypatch.delenv("PM_AUTH_TOKEN")
    monkeypatch.setenv("PM_CODEX_HOME", "/missing")
    with TestClient(create_app(fakes)) as client:
        for backend, message in (("codex", "Codex"), ("custom_api", "OPENAI_API_KEY")):
            response = client.post("/api/projects", json=dict(mode="live", user_request="build",
                harness_config={"default_backend": backend}))
            assert response.status_code == 400 and message in response.json()["detail"]
        assert not client.get("/api/projects").json()["projects"]
