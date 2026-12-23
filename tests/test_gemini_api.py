"""Exercise real SDK serialization and role routing using only in-memory HTTP responses."""

import json
from threading import Barrier

import httpx
import openai
import pytest
from fastapi.testclient import TestClient

from pm_orchestrator import harnesses as h
from pm_orchestrator import models as m
from pm_orchestrator import server
from pm_orchestrator.agent_runner import AgentRunner
from pm_orchestrator.cross_review import ReviewSession
from pm_orchestrator.interfaces import OrchestratorError
from pm_orchestrator.llm import OpenAICompatibleClient, OpenAIConfig
from pm_orchestrator.policy import PolicyEngine
from pm_orchestrator.registry import RoleRegistry
from pm_orchestrator.workspace import WorkspaceManager

KEY = "offline-gemini-example-7890"
URL = "https://generativelanguage.googleapis.com/v1beta/openai/"


def offline(config, handler):
    sdk = openai.OpenAI(api_key=config.api_key, base_url=config.base_url, max_retries=0,
                        http_client=httpx.Client(transport=httpx.MockTransport(handler)))
    return OpenAICompatibleClient(config, client=sdk)


def completion(content="", calls=None, model="gemini-4-neon"):
    message = {"role": "assistant", "content": content}
    if calls:
        message["tool_calls"] = calls
    return httpx.Response(200, json={"id": "test", "object": "chat.completion", "created": 1000, "model": model,
        "choices": [{"index": 0, "message": message, "finish_reason": "tool_calls" if calls else "stop"}]})


@pytest.fixture
def web(tmp_path, monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    for backend in ("codex", "antigravity"):
        monkeypatch.setattr(server, "probe_" + backend, lambda b=backend: m.HarnessStatus(
            backend=b, display_name=b, authenticated=True, available=True))
    with TestClient(server.create_app(tmp_path, auth_token="test"), headers={"Authorization": "Bearer test"}) as client:
        yield client


def test_preset_key_scope_and_catalog(web, tmp_path, monkeypatch):
    path = "/api/harnesses/custom-api"
    invalid = web.post(path, json={"preset": "gemini", "api_key": [KEY]})
    assert invalid.status_code == 422 and KEY not in invalid.text and invalid.headers["cache-control"] == "no-store"
    response = web.post(path, json={"preset": "gemini", "api_key": KEY}).raise_for_status()
    assert KEY not in response.text
    view = response.json()["custom_api"]
    assert view["stored_key"] and view["masked_api_key"] == "****7890"
    assert view["base_url"] == URL and view["model"] == "gemini-helium"
    preset = next(p for p in response.json()["presets"] if p["id"] == "gemini")
    assert view["model"] in preset["suggested_models"] and preset["base_url"] == URL
    store = h.CustomAPIConfigStore(tmp_path)
    assert store.path.stat().st_mode & 0o777 == 0o600
    initial = store.path.read_bytes()
    for change in [{"preset": "deepseek"}, {"preset": "custom", "base_url": URL}, {"preset": "openai", "api_key": " "},
                   {"model": KEY}, {"preset": "custom", "base_url": "https://example.invalid/" + KEY, "api_key": KEY},
                   {"base_url": "https://elsewhere.invalid/v1", "api_key": "fresh"}]:
        result = web.post(path, json=change)
        assert result.status_code == 400 and KEY not in result.text
        assert store.path.read_bytes() == initial
    web.post(path, json={"model": "gemini-4-neon", "api_key": ""}).raise_for_status()
    cfg = store.resolve()
    assert (cfg.api_key, cfg.base_url, cfg.model) == (KEY, URL, "gemini-4-neon")

    def catalog(request):
        assert str(request.url) == URL + "models" and request.headers["Authorization"] == "Bearer " + KEY
        names = ["models/gemini-4-neon", "gemini-4-neon", "gemini-4-carbon", KEY]
        return httpx.Response(200, json={"object": "list", "data": [{"id": name} for name in names]})

    monkeypatch.setattr(h, "OpenAICompatibleClient", lambda cfg: offline(cfg, catalog))
    result = web.get("/api/harnesses/custom_api/models").raise_for_status().json()
    assert result["models"] == ["gemini-4-neon", "gemini-4-carbon"]
    assert "xhigh" in result["options"]["gemini-4-neon"]["efforts"]
    assert "xhigh" not in result["options"]["gemini-4-carbon"]["efforts"]
    assert "xhigh" in result["options"]["gemini-4-hydrogen"]["efforts"]
    store.path.write_text(json.dumps({**json.loads(initial), "base_url": "https://other.invalid"}))
    with pytest.raises(OrchestratorError, match="Google"):
        store.resolve()


def test_api_secret_echoed_as_runtime_model_cannot_enter_author_history():
    client = offline(OpenAIConfig(api_key=KEY, base_url=URL), lambda request: completion("ok", model=KEY))
    session = ReviewSession(m.RoleHarnessBinding(backend="custom_api", model="gemini-4-neon"))
    with client.client, session.active():
        assert not client.chat_with_tools([]).model
    assert session.identity.source == "unknown" and KEY not in session.identity.model_dump_json()


def test_switching_custom_address_never_reuses_saved_or_process_key(web, tmp_path, monkeypatch):
    path = "/api/harnesses/custom-api"
    store = h.CustomAPIConfigStore(tmp_path)
    monkeypatch.setenv("OPENAI_API_KEY", KEY)
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    (tmp_path / ".env").write_text("OPENAI_BASE_URL=" + URL)
    other = tmp_path / "elsewhere"
    other.mkdir()
    (other / ".env").write_text("OPENAI_BASE_URL=https://other.invalid/v1")
    assert store.resolve(other).base_url == URL and not store.view(other).stored_key
    assert web.post(path, json={"preset": "gemini"}).status_code == 400
    assert not store.path.exists()
    store.update(preset="custom", base_url="https://gateway.invalid/first", api_key="gateway-key")
    for url in ["http://gateway.invalid/first", "https://other.invalid/first", "https://gateway.invalid/second", None]:
        assert web.post(path, json={"base_url": url}).status_code == 400
        assert store.resolve().base_url == "https://gateway.invalid/first"
    store.update(base_url="https://gateway.invalid/first/", model="another")
    assert store.resolve().api_key == "gateway-key"
    store.update(preset="gemini", api_key=KEY)
    assert store.resolve().api_key == KEY and store.resolve().base_url == URL


def test_codex_pm_synthesizes_concurrent_gemini_and_antigravity_advice(web, monkeypatch):
    web.post("/api/harnesses/custom-api", json={"preset": "gemini", "api_key": KEY}).raise_for_status()
    barrier = Barrier(2, timeout=5)

    def gemini(request):
        assert str(request.url) == URL + "chat/completions"
        assert request.headers["Authorization"] == "Bearer " + KEY
        body = json.loads(request.content)
        assert body["model"] == "gemini-4-neon" and body["reasoning_effort"] == "high"
        assert not body.get("tools")
        assert json.loads(body["messages"][-1]["content"])["question"] == "如何保存？"
        barrier.wait()
        return completion(json.dumps({"reply": "保留焦点"}))

    def local(self, root, messages, schema, writable, **kwargs):
        assert not writable and KEY not in json.dumps(messages)
        if self.backend == "antigravity":
            barrier.wait()
            return schema(reply="避免重复提交")
        assert json.loads(messages[-1]["content"])["advice"] == {"ui": "保留焦点", "architect": "避免重复提交"}
        return schema(reply="操作防重，保留焦点")

    monkeypatch.setattr(h, "OpenAICompatibleClient", lambda cfg: offline(cfg, gemini))
    monkeypatch.setattr(h.CodexHarnessRunner, "_invoke", local)
    monkeypatch.setattr(h.AntigravityHarnessRunner, "_invoke", local)
    cfg = {"default_backend": "codex", "role_bindings": {
        "consult:ui": {"backend": "custom_api", "model": "gemini-4-neon", "effort": "high"},
        "architect": {"backend": "antigravity"}
    }}
    response = web.post("/api/projects", json={"mode": "live", "project_id": "team", "workflow": "assistant", "sync": True,
        "consultants": ["ui", "architect"], "user_request": "如何保存？", "harness_config": cfg}).raise_for_status()
    assert response.json()["messages"][-1]["content"] == "操作防重，保留焦点"
    assert KEY not in response.text and KEY not in web.get("/api/projects/team/events/stream?once=true").text


@pytest.mark.parametrize("explore", [True, False])
def test_google_tool_signatures_follow_only_the_original_call_in_its_tool_loop(tmp_path, explore):
    sent = []

    def tool(identifier, extra):
        return {"id": identifier, "type": "function", "function": {"name": "list_files", "arguments": "{}"},
                "extra_content": extra}

    def receive(request):
        sent.append(json.loads(request.content))
        i = len(sent)
        if i == 1:
            signed = {"google": {"thought_signature": "opaque-first", "other": "ignore"}, "extra": "ignore"}
            return completion(calls=[tool("one", signed), tool("two", {"google": {"thought_signature": {"bad": True}}})])
        if i == 2:
            return completion(calls=[tool("three", {"google": {"thought_signature": "opaque-next"}})])
        return completion("Done" if i == 3 else json.dumps({"summary": "Done"}))

    client = offline(OpenAIConfig(api_key=KEY, base_url=URL, model="gemini-4-neon"), receive)
    with client.client:
        runner = AgentRunner(client, PolicyEngine(), WorkspaceManager(tmp_path))
        role = RoleRegistry.load_default().get("implementer")
        if explore:
            report = runner._explore_readonly(role, m.Phase.PLANNING, {}, {}, 4)
            assert len(sent) == 3 and len(report) == 3
        else:
            spec = m.UnifiedSpec(project_id="p", version=1, status="locked", summary="list files",
                clauses=[m.SpecClause(clause_id="c", title="list", owner_instance_id="writer", details="list files")],
                acceptance_criteria=[m.AcceptanceCriterion(id="a", description="files listed", verifiable_by="writer")])
            order = m.WorkOrder(project_id="p", order_id="order", instance_id="writer", role_id=role.id,
                title="list", goal="list files", spec_version=1, base_snapshot=runner.workspace.compute_snapshot(),
                status="in_progress", allowed_tools=["list_files"], criteria_ids=["a"])
            runner.policy.issue(order)
            delivery, _ = runner.run_member_execution(spec=spec, work_order=order, role=role)
            report = delivery.model_dump()
            assert len(sent) == 4 and "opaque-" not in json.dumps(sent[3])
            assert "extra_content" not in json.dumps(sent[3])
        assert "opaque-" not in json.dumps(report)
    for i in [1, 2]:
        calls = [c for msg in sent[i]["messages"] for c in msg.get("tool_calls", [])]
        assert calls[0]["extra_content"] == {"google": {"thought_signature": "opaque-first"}}
        assert "extra_content" not in calls[1]
        if i == 2:
            assert calls[2]["extra_content"] == {"google": {"thought_signature": "opaque-next"}}
