"""Review admission must fail before spending a checkpoint or an attachment grant."""

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from pm_orchestrator import cli, cross_review, harnesses as h, models as m, recovery, server
from pm_orchestrator.features import FeatureSettings
from pm_orchestrator.orchestrator import create_orchestrator
from pm_orchestrator.state import StateStore
from test_cross_review import Team, config, project
from test_qa_recheck import (
    URL, blocked as blocked, host_manifest as host_manifest, missing_attachments as missing_attachments,
)


def unexpected(*args, **kwargs):
    pytest.fail("unselected channel or premature reviewer invocation")


@pytest.mark.parametrize("backend,reason", [("custom_api", "OPENAI_API_KEY"), ("antigravity", "Antigravity"),
                                             ("codex", "Codex")])
@pytest.mark.parametrize("pm_only", [False, True])
def test_cli_unavailable_review_route_leaves_every_checkpoint_unchanged(
        tmp_path, monkeypatch, capsys, backend, reason, pm_only):
    team = Team(actual={"final": "writer"} if pm_only else None)
    pm = project(tmp_path, config(qa="reader" if pm_only else "writer"), team, native=True)
    with pm.store:
        before = pm.store.get_project_detail("p")
        assert len(recovery.pending_model_review(before, before.view.current_snapshot, native=True)) == int(not pm_only)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setattr(h, "_binary", lambda name: None)
    monkeypatch.setattr(h, "_sdk_available", lambda: False)
    monkeypatch.setattr(h, "codex_sandbox", (lambda: True) if backend == "codex" else unexpected)
    monkeypatch.setattr(h, "probe_codex", (lambda: m.HarnessStatus(backend="codex", display_name="Codex",
                        available=True, authenticated=False, detail="login required")) if backend == "codex" else unexpected)
    if backend != "antigravity":
        monkeypatch.setattr(h, "probe_antigravity", unexpected)
    if backend != "custom_api":
        monkeypatch.setattr(h.CustomAPIConfigStore, "resolve", unexpected)
    monkeypatch.setattr(h.RoutingAgentRunner, "run_member_execution", unexpected)
    monkeypatch.setattr(h.RoutingAgentRunner, "run_pm_review", unexpected)
    with pytest.raises(SystemExit):
        cli.main(["review", "p", "--workspace", str(tmp_path), "--review-backend", backend, "--review-model", "other"])
    assert reason in capsys.readouterr().err
    with StateStore(tmp_path / ".pm-agent/state.db") as store:
        assert store.get_project_detail("p") == before


def test_injected_client_needs_no_key_and_unused_channels_are_not_probed(tmp_path, monkeypatch):
    team = Team()
    pm = project(tmp_path, config(), team, native=True)
    with pm.store:
        before = pm.store.get_project_detail("p")
        orders = recovery.pending_model_review(before, before.view.current_snapshot, native=True)
        settings = config(qa="reader", review="reader")
        settings.role_bindings["pm"] = m.RoleHarnessBinding(backend="antigravity", model="unused")
        settings.default_backend = m.HarnessBackend.CODEX
        pm.runner.harness_config = settings
        monkeypatch.setattr(h, "codex_sandbox", unexpected)
        monkeypatch.setattr(h, "probe_codex", unexpected)
        monkeypatch.setattr(h, "probe_antigravity", unexpected)
        monkeypatch.setattr(pm.runner.config_store, "resolve", unexpected)
        recovery.retry_model_review(pm, before, orders, save_config=True)
        assert pm.get_status("p").code_accepted
        assert team.calls[-2:] == [("qa", "reader"), ("final", "reader")]


def test_cli_checks_and_reuses_the_same_selected_api_configuration(tmp_path, monkeypatch):
    pm = project(tmp_path, config(), native=True)
    pm.store.close()
    team = Team()
    opened, closed = [], []
    team.client = SimpleNamespace(close=lambda: closed.append(True))

    def connect(settings):
        opened.append(settings.api_key)
        return team

    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setattr(h, "OpenAICompatibleClient", connect)
    monkeypatch.setattr(h, "probe_codex", unexpected)
    monkeypatch.setattr(h, "probe_antigravity", unexpected)
    env = tmp_path / ".pm-agent/review.env"
    env.write_text("OPENAI_API_KEY=local-fixture\n")
    assert cli.main(["review", "p", "--workspace", str(tmp_path), "--review-model", "reader",
                     "--env-file", str(env)]) == 0
    assert opened == ["local-fixture"] and closed == [True]
    assert team.calls == [("qa", "reader"), ("final", "reader")]


@pytest.mark.parametrize("route", ["selected", "same_author", "sdk"])
def test_antigravity_sdk_only_needs_cli_for_selected_effort(tmp_path, monkeypatch, route):
    pm = project(tmp_path, config(), native=True)
    with pm.store:
        before = pm.store.get_project_detail("p")
        orders = recovery.pending_model_review(before, before.view.current_snapshot, native=True)
        settings = config(qa="reader")
        settings.role_bindings["review"] = m.RoleHarnessBinding(backend="antigravity",
            model="writer" if route == "same_author" else "final", effort=None if route == "sdk" else "high")
        pm.runner.harness_config = settings
        monkeypatch.setattr(h, "_binary", unexpected if route == "same_author" else lambda name: None)
        monkeypatch.setattr(h, "_sdk_available", lambda: True)
        monkeypatch.setenv("GEMINI_API_KEY", "local-fixture")
        monkeypatch.setattr(h, "probe_codex", unexpected)
        if route == "selected":
            monkeypatch.setattr(pm.runner, "run_member_execution", unexpected)
            with pytest.raises(cross_review.ReviewBlocked, match="agy CLI"):
                recovery.retry_model_review(pm, before, orders, save_config=True)
            assert pm.store.get_project_detail("p") == before
        else:
            monkeypatch.setattr(h.AntigravityHarnessRunner, "_invoke", lambda self, root, messages, schema, writable:
                                pm.runner.llm.complete_json(messages, schema, model=self.model))
            recovery.retry_model_review(pm, before, orders, save_config=True)
            assert pm.get_status("p").code_accepted
            assert pm.runner.llm.calls[-1] == ("final", "final" if route == "sdk" else "reader")


@pytest.mark.parametrize("backend", ["custom_api", "antigravity"])
def test_web_unavailable_review_route_fails_before_admission(tmp_path, monkeypatch, backend):
    pm = project(tmp_path, config())
    settings = m.ProjectHarnessConfig(default_backend=backend, default_model="reader")
    with pm.store:
        pm.store.set_project_meta("p", harness_config=settings)
        before = pm.store.get_project_detail("p")
    monkeypatch.delenv("PM_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setattr(server, "probe_codex", unexpected)
    monkeypatch.setattr(server, "codex_sandbox", unexpected)
    monkeypatch.setattr(server, "probe_antigravity", lambda: m.HarnessStatus(backend="antigravity",
                        display_name="Antigravity", available=False, authenticated=False, detail="unavailable"))
    monkeypatch.setattr(h.RoutingAgentRunner, "run_member_execution", unexpected)
    with TestClient(server.create_app(tmp_path)) as client:
        result = client.post("/api/projects/p/resume", json={"sync": True})
        assert result.status_code == 400
        assert client.get("/api/projects/p").json()["resume_available"]
    with StateStore(tmp_path / ".pm-agent/state.db") as store:
        assert store.get_project_detail("p") == before


@pytest.mark.parametrize("backend", ["codex", "antigravity"])
def test_lost_login_while_queued_does_not_consume_the_retry(tmp_path, monkeypatch, backend):
    pm = project(tmp_path, config())
    settings = m.ProjectHarnessConfig(default_backend=backend, default_model="reader")
    with pm.store:
        pm.store.set_project_meta("p", harness_config=settings)
        before = pm.store.get_project_detail("p")
    monkeypatch.delenv("PM_AUTH_TOKEN", raising=False)
    monkeypatch.setattr(server, "codex_sandbox", (lambda: True) if backend == "codex" else unexpected)
    monkeypatch.setattr(h, "codex_sandbox", server.codex_sandbox)
    monkeypatch.setattr(server, f"probe_{backend}", lambda: SimpleNamespace(available=True, authenticated=True))
    monkeypatch.setattr(h, f"probe_{backend}", lambda: m.HarnessStatus(backend=backend, display_name=backend,
                        available=True, authenticated=False, detail="login expired"))
    monkeypatch.setattr(h.RoutingAgentRunner, "run_member_execution", unexpected)
    with TestClient(server.create_app(tmp_path)) as client:
        result = client.post("/api/projects/p/resume", json={"sync": True}).raise_for_status().json()
        assert result["resume_available"] and "login expired" in result["messages"][-1]["content"]
    with StateStore(tmp_path / ".pm-agent/state.db") as store:
        after = store.get_project_detail("p")
        assert after.events == before.events and after.grants == before.grants and after.view == before.view


@pytest.mark.parametrize("variant", ["preview-06-05", "preview-05-20-high", "PREVIEW-0605 (Thinking)"])
def test_short_preview_dates_cannot_disguise_an_author(variant):
    assert cross_review.model_key("google/gemini-2.5-pro-" + variant) == cross_review.model_key("Gemini 2.5 Pro")
    assert cross_review.model_key("gemini-2.5-pro") != cross_review.model_key("gemini-2.0-pro")
    assert cross_review.model_key("model-06-05") != cross_review.model_key("model")


@pytest.fixture
def known_writers(monkeypatch):
    # The deterministic fixture supplies no transport metadata. Give its actual
    # writes an identity before saving, then use the live resolver for admission.
    save = StateStore.save_deliverable

    def signed(store, pid, delivery):
        if delivery.changed_files:
            delivery.model_identity = m.ModelIdentity(backend="custom_api", model="writer", source="runtime")
        return save(store, pid, delivery)

    monkeypatch.setattr(StateStore, "save_deliverable", signed)


@pytest.mark.usefixtures("known_writers")
def test_attachment_rejects_writer_only_codex_before_http_or_locked_resume(
        tmp_path, monkeypatch, blocked, missing_attachments):
    client, workspace, _, grant, calls, reviews, control = blocked
    _, _, _, authorize, _ = missing_attachments
    authorize()
    monkeypatch.setattr(server, "RoutingAgentRunner", h.RoutingAgentRunner)
    monkeypatch.setattr(server, "codex_sandbox", unexpected)
    monkeypatch.setattr(server, "probe_codex", unexpected)
    monkeypatch.setattr(h, "codex_sandbox", unexpected)
    monkeypatch.setattr(h.RoutingAgentRunner, "attach_review_evidence", unexpected)
    monkeypatch.setattr(h.CustomAPIConfigStore, "view", unexpected)
    config = m.ProjectHarnessConfig(default_backend="codex", default_model="writer",
        role_bindings={"review": {"backend": "custom_api", "model": "other"}})
    pid = grant.project_id
    with StateStore(tmp_path / ".pm-agent/state.db") as store:
        store.set_project_meta(pid, harness_config=config)
        before = store.get_project_detail(pid)
        assert cross_review.authors_for(store, pid).keys == {"writer"}
        assert recovery.pending_qa_recheck(before, workspace, grant)
        response = client.post(URL + "/resume", json={"sync": True, "qa_recheck": grant.model_dump()})
        assert response.status_code == 409 and "独立模型" in response.json()["detail"]
        assert store.get_project_detail(pid) == before
        pm = create_orchestrator(tmp_path, store=store, harness_config=config, features=FeatureSettings.full())
        recovery.resume(pm, pid, qa_recheck=grant)
        after = store.get_project_detail(pid)
        assert after.events == before.events and after.grants == before.grants and after.view == before.view
        assert recovery.pending_qa_recheck(after, workspace, grant)
        assert not calls and not reviews and not control.attachments


@pytest.mark.usefixtures("known_writers")
def test_attachment_preflight_matches_pinned_full_author_routes(tmp_path, monkeypatch, blocked, missing_attachments):
    _, workspace, _, grant, *_ = blocked
    _, _, _, authorize, _ = missing_attachments
    authorize()
    settings = m.ProjectHarnessConfig(default_backend="codex", default_model="writer", role_bindings={
        "review": {"backend": "custom_api"}, "pm": {"backend": "codex", "model": "reader"}})
    with StateStore(tmp_path / ".pm-agent/state.db") as store:
        store.set_project_meta(grant.project_id, harness_config=settings)
        detail = store.get_project_detail(grant.project_id)
        plan = recovery.resolve_resume(detail, workspace, qa_recheck=grant)
        pm = create_orchestrator(tmp_path, store=store, harness_config=settings, features=FeatureSettings.full())
        monkeypatch.setattr(pm.runner.config_store, "view", unexpected)
        monkeypatch.setattr(cross_review.Authors, "for_reviewer", unexpected)
        routes = []
        choose = recovery.reviewer_session

        def capture(*args, **kwargs):
            session = choose(*args, **kwargs)
            routes.append(session.binding)
            return session

        monkeypatch.setattr(recovery, "reviewer_session", capture)
        assert recovery.resume_backends(store, pm.runner, detail, plan) == {m.HarnessBackend.CODEX}
        assert pm.runner._review_attachment is None
        check = plan.recheck
        pm.runner.attach_review_evidence(check.order, grant.snapshot_hash, check.followup.bundle)
        authors = cross_review.authors_for(store, grant.project_id)
        _, active = detail.view.current_batch(detail.events)
        actual = [choose(pm.runner, authors, active, who).binding for who in (check.order, None)]
        assert routes == actual and [r.model for r in routes] == ["reader", "reader"]
        assert store.get_project_detail(grant.project_id) == detail
