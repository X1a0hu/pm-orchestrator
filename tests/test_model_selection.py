from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from pm_orchestrator import harnesses as h, models as m
from pm_orchestrator.orchestrator import PMOrchestrator
from pm_orchestrator.server import create_app
from test_multi_harness_stage_a import fakes


def test_model_catalog_is_authenticated_and_uses_provider(tmp_path, monkeypatch):
    monkeypatch.setenv("PM_CODEX_HOME", str(tmp_path))
    def run(args, **kwargs):
        if args[1:] == ["debug", "models"]:
            return SimpleNamespace(returncode=0, stdout='{"models":[{"slug":"custom-a"},{"slug":"custom-b"},'
                                   '{"slug":"custom-a"},{"slug":"hidden","visibility":"hide"}]}')
        assert args[1:] == ["models"]
        return SimpleNamespace(returncode=0, stdout="Available models:\n  gemini-a\n* gemini-b (default)\n")

    monkeypatch.setattr(h, "_binary", lambda backend: backend)
    monkeypatch.setattr(h.subprocess, "run", run)
    with TestClient(create_app(tmp_path, auth_token="test")) as client:
        assert client.get("/api/harnesses/codex/models").status_code == 401
        client.headers["Authorization"] = "Bearer test"
        assert client.get("/api/harnesses/codex/models").json()["models"] == ["custom-a", "custom-b"]
        assert client.get("/api/harnesses/antigravity/models").json()["models"] == ["gemini-a", "gemini-b"]


def test_codex_capabilities_only_enrich_available_models(monkeypatch):
    monkeypatch.setattr(h, "_binary", lambda backend: "codex")
    monkeypatch.setattr(h.subprocess, "run", lambda *a, **kw: SimpleNamespace(stdout=(
        '{"models":[{"slug":"active","supported_reasoning_levels":[{"effort":"ultra"},{"effort":"unknown"}],'
        '"service_tiers":[{"id":"priority"}]},{"slug":"removed","service_tiers":[]}]}')))
    result = h.codex_catalog({"models": ["active", "other"], "source": "sub2api"})
    assert result["models"] == ["active", "other"]
    assert result["options"] == {"active": {"efforts": ["ultra"], "fast": True}}


@pytest.mark.parametrize('name,level', [('gemini-4-neon-xhigh', 'xhigh'), ('gemini-4-carbon-medium', 'medium'),
    ('claude-sonnet-5-5-low', 'low'), ('gemini-pro-orchestrator', None), ('custom-high', None)])
def test_antigravity_variant_pins_actual_effort_without_editing_saved_settings(tmp_path, monkeypatch, name, level):
    monkeypatch.setattr('pm_orchestrator.server.list_harness_models', lambda *args: [name])
    with TestClient(create_app(tmp_path, auth_token='test'), headers={'Authorization': 'Bearer test'}) as client:
        result = client.get('/api/harnesses/antigravity/models').raise_for_status().json()
        assert result['models'] == [name]
        assert result['options'] == ({name: {'efforts': [level], 'fast': False}} if level else {})
    binding = m.RoleHarnessBinding(backend='antigravity', model=name, effort='max')
    settings = m.ProjectHarnessConfig(default_backend='antigravity', default_model=name, default_effort='max',
        role_bindings={'qa': binding, 'review': binding}, tier_bindings={'deep': binding})
    expected = level or 'max'
    router = h.RoutingAgentRunner(None, h.WorkspaceManager(tmp_path), settings)
    try:
        assert router.effective_binding('pm', 'pm').effort == expected
        assert router.effective_binding('qa', 'qa').effort == expected
        assert router.effective_binding('ui', 'writer', 'deep').effort == expected
        assert next(router.model_bindings()).effort == expected
        assert router._runner('p', review=True).effort == expected
        assert settings.default_effort == settings.role_bindings['review'].effort == 'max'
        assert h.preset_effort('custom_api', name) is None and h.preset_effort('codex', name) is None
    finally:
        router.close()


def test_reasoning_settings_validation_and_routing(tmp_path):
    with pytest.raises(ValueError):
        m.ProjectHarnessConfig(default_backend="antigravity", default_service_tier="priority")
    with pytest.raises(ValueError):
        m.ProjectHarnessConfig(default_effort="unknown")
    config = m.ProjectHarnessConfig(default_backend="codex", default_effort="xhigh", default_service_tier="priority",
        role_bindings={"dev": {"backend": "codex", "effort": "medium", "service_tier": "default"}})
    runner = h.RoutingAgentRunner(None, h.WorkspaceManager(tmp_path), config)
    pm = runner._runner("p")
    dev = runner._runner("p", SimpleNamespace(instance_id="dev", role_id="implementer"))
    assert (pm.effort, pm.service_tier) == ("xhigh", "priority")
    assert (dev.effort, dev.service_tier) == ("medium", "default")


def test_sub2api_refresh_and_last_good_catalog(tmp_path, monkeypatch):
    monkeypatch.setenv("PM_CODEX_HOME", str(tmp_path))
    (tmp_path / "config.toml").write_text(
        'model_provider="custom"\nmodel="old"\n[model_providers.custom]\nname="sub2api"\n'
        'base_url="https://gateway.example/v1/"\nexperimental_bearer_token="private-credential"\n'
    )
    replies = iter([
        {"data": [{"id": "old"}, {"id": "old"}]},
        {"data": [{"id": "new"}]},
        {"error": "upstream failed"},
        {"data": [{"id": "private-credential"}]},
        None,
        {"data": []},
        None,
    ])

    def get(url, *, headers, timeout, follow_redirects):
        assert url == "https://gateway.example/v1/models"
        assert headers["Authorization"] == "Bearer private-credential"
        assert not follow_redirects and timeout > 0
        reply = next(replies)
        if reply is None:
            raise httpx.TimeoutException("timeout")
        return httpx.Response(200, json=reply, request=httpx.Request("GET", url))

    monkeypatch.setattr(h.httpx, "get", get)
    monkeypatch.setattr(h, "_binary", lambda _: None)
    url = "/api/harnesses/codex/models"
    with TestClient(create_app(tmp_path, auth_token="test")) as client:
        assert client.get(url).status_code == 401
        client.headers["Authorization"] = "Bearer test"
        for models, stale in [(["old"], False), (["new"], False), (["new"], True),
                              (["new"], True), (["new"], True), ([], False), ([], True)]:
            result = client.get(url)
            assert result.headers["cache-control"] == "no-store"
            assert result.json() == {"models": models, "source": "sub2api", "stale": stale}


def test_gateway_cache_is_scoped_to_credentials(tmp_path, monkeypatch):
    monkeypatch.setenv("PM_CODEX_HOME", str(tmp_path))
    (tmp_path / "config.toml").write_text(
        'model_provider="custom"\n[model_providers.custom]\nname="new-api"\n'
        'base_url="https://sub.example"\nenv_key="TEST_CATALOG_KEY"\n'
    )
    monkeypatch.setenv("TEST_CATALOG_KEY", "first-secret")

    def get(url, **kwargs):
        assert url == "https://sub.example/v1/models"
        request = httpx.Request("GET", url)
        if kwargs["headers"]["Authorization"] == "Bearer first-secret":
            return httpx.Response(200, json={"data": [{"id": "account-specific"}]}, request=request)
        return httpx.Response(403, text="second-secret", request=request)

    monkeypatch.setattr(h.httpx, "get", get)
    with TestClient(create_app(tmp_path)) as client:
        url = "/api/harnesses/codex/models"
        assert client.get(url).json()["models"] == ["account-specific"]
        monkeypatch.setenv("TEST_CATALOG_KEY", "second-secret")
        result = client.get(url)
        assert result.status_code == 502
        assert "account-specific" not in result.text and "second-secret" not in result.text


def test_saved_model_defaults_and_session_isolation(fakes, monkeypatch):
    config = m.ProjectHarnessConfig(default_backend="codex", default_model="primary",
        default_effort="ultra", default_service_tier="priority",
        role_bindings={"ui": {"backend": "antigravity", "model": "designer", "effort": "medium"}})
    workspace = str(fakes)
    monkeypatch.setattr("pm_orchestrator.conversation.discuss", lambda *args, **kwargs: None)
    headers = {"Authorization": "Bearer secret"}
    with TestClient(create_app(fakes), headers=headers) as client:
        client.post("/api/harnesses/defaults", json={"workspace": workspace, "config": config.model_dump()}).raise_for_status()
    with TestClient(create_app(fakes), headers=headers) as client:
        assert client.get("/api/harnesses").json()["defaults"] == config.model_dump(mode="json")
        created = client.post("/api/projects", json={"project_id":"one", "mode":"live", "sync":True, "user_request":"test"})
        created.raise_for_status()
        saved = m.ProjectHarnessConfig.model_validate(created.json()["harness_config"])
        assert saved.resolve("ui").model == "designer"
        assert saved.resolve("pm").model == "primary"
        assert saved.resolve("pm").effort == "ultra" and saved.resolve("pm").service_tier == "priority"
        assert saved.resolve("ui").effort == "medium" and saved.resolve("ui").service_tier is None
        entry, = client.get("/api/projects").json()["projects"]
        body = {"workspace":workspace, "created_at":entry["created_at"],
                "config":dict(default_backend="codex", default_model="session-only",
                              default_effort="low", default_service_tier="default")}
        url = "/api/projects/one/harness"
        assert client.post(url, json={**body, "created_at":"stale"}).status_code == 409
        client.post(url, json=body).raise_for_status()
        assert client.get("/api/projects/one").json()["harness_config"]["default_model"] == "session-only"
        assert client.get("/api/projects/one").json()["harness_config"]["default_service_tier"] == "default"
        assert client.get("/api/harnesses").json()["defaults"]["default_effort"] == "ultra"
        assert client.get("/api/harnesses").json()["defaults"]["default_model"] == "primary"
        client.post("/api/workspace", json={"workspace":"other","create_if_missing":True}).raise_for_status()
        assert client.get("/api/harnesses").json()["defaults"] is None
        assert client.post(url, json=body).status_code == 409
