from types import SimpleNamespace

import httpx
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
        role_bindings={"ui": {"backend": "antigravity", "model": "designer"}})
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
        entry, = client.get("/api/projects").json()["projects"]
        body = {"workspace":workspace, "created_at":entry["created_at"],
                "config":dict(default_backend="codex", default_model="session-only")}
        url = "/api/projects/one/harness"
        assert client.post(url, json={**body, "created_at":"stale"}).status_code == 409
        client.post(url, json=body).raise_for_status()
        assert client.get("/api/projects/one").json()["harness_config"]["default_model"] == "session-only"
        assert client.get("/api/harnesses").json()["defaults"]["default_model"] == "primary"
        client.post("/api/workspace", json={"workspace":"other","create_if_missing":True}).raise_for_status()
        assert client.get("/api/harnesses").json()["defaults"] is None
        assert client.post(url, json=body).status_code == 409
