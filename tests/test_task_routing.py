"""Task-specific presets stay subordinate to host settings, grants and review identity."""

import json
from threading import Barrier

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from pm_orchestrator import cross_review, harnesses as h, models as m, recovery
from pm_orchestrator.cli import DemoRunner
from pm_orchestrator.concurrency import ConcurrencySettings
from pm_orchestrator.features import FeatureSettings
from pm_orchestrator.interfaces import LLMChatResponse, PolicyViolationError, ToolCallRequest
from pm_orchestrator.orchestrator import create_orchestrator
from pm_orchestrator.registry import RoleRegistry
from pm_orchestrator.server import create_app
from pm_orchestrator.verification import plan_warnings


def settings(**overrides):
    return m.ProjectHarnessConfig(default_backend="custom_api", default_model="base", tier_bindings={
        "fast": dict(backend="antigravity", model="quick", effort="low"),
        "deep": dict(backend="codex", model="expert", effort="xhigh", service_tier="priority"),
    }, **overrides)


def test_role_and_instance_precede_tiers_and_unconfigured_falls_back():
    config = settings(role_bindings={
        "architect": dict(backend="custom_api", model="design"),
        "designer": dict(backend="custom_api", model="specific"),
        "fast": dict(backend="custom_api", model="custom-role"),
    })
    for role, actor, tier, source, model in [
        ("architect", "designer", "deep", "instance", "specific"),
        ("architect", "other", "fast", "role", "design"),
        ("fast", "fast", "fast", "role", "custom-role"),
        ("docs", "writer", "fast", "tier", "quick"),
        ("docs", "writer", "balanced", "default", "base"),
        ("docs", "writer", None, "default", "base"),
    ]:
        assert config.resolve(role, actor, tier).model == model
        assert config.route_source(role, actor, tier) == source
    legacy = m.ProjectHarnessConfig.model_validate_json('{"role_bindings":{}}')
    assert not legacy.tier_bindings and "tier_bindings" not in legacy.model_dump()
    assert legacy.resolve("ui", "ui", "deep") == legacy.default_binding()


@pytest.mark.parametrize("extra", [dict(model="other"), dict(backend="codex"), dict(effort="high"),
                                    dict(routing_tier="other"), dict(routing_reason="x" * 241),
                                    dict(task_guidance="x" * 1201)])
def test_pm_cannot_supply_engine_options_or_arbitrary_tiers(extra):
    with pytest.raises(ValidationError):
        m.RoleAssignment(role_id="implementer", instance_id="dev", rationale="edit", **extra)


def test_an_execution_instance_cannot_select_a_read_only_consultant_route(tmp_path):
    config = settings(role_bindings={"consult:ui": {"backend": "antigravity", "model": "advisor"}})
    runner = h.RoutingAgentRunner(None, h.WorkspaceManager(tmp_path), config)
    assignment = m.RoleAssignment(role_id="ui", instance_id="consult:ui", rationale="design")
    assert runner._runner("p", assignment, usage_phase="consult").model == "advisor"
    with pytest.raises(PolicyViolationError, match="只读咨询"):
        runner._runner("p", assignment)
    with pytest.raises(PolicyViolationError, match="只读咨询"):
        runner._runner("p", assignment.model_copy(update={"role_id": "architect"}), usage_phase="consult")


def test_saved_tiers_have_the_same_binding_validation_as_roles(tmp_path):
    with TestClient(create_app(tmp_path)) as client:
        url = "/api/harnesses/defaults"
        for invalid in [{"new": {"backend": "codex"}}, {"deep": {"backend": "custom_api", "service_tier": "priority"}}]:
            assert client.post(url, json={"workspace": str(tmp_path), "config": {"tier_bindings": invalid}}).status_code == 422
        client.post(url, json={"workspace": str(tmp_path), "config": settings().model_dump(mode="json")}).raise_for_status()
    from pm_orchestrator.state import StateStore

    with StateStore(tmp_path / ".pm-agent/state.db") as store:
        assert store.harness_defaults(str(tmp_path)) == settings()


def test_intake_exposes_only_presets_and_hints_not_model_ids(tmp_path):
    class Intake:
        def complete_json(self, messages, schema, **kwargs):
            data = json.loads(messages[1]["content"])
            assert data["available_tiers"] == ["deep", "fast"]
            assert any(r.get("cost_preference") for r in data["available_roles"])
            assert "routing_tier" in messages[0]["content"] and "expert" not in str(data)
            return schema(project_id="p", summary="trial", user_request="test",
                acceptance_criteria=[dict(id="A", description="edit", verifiable_by="qa")],
                selected_members=[dict(instance_id="worker", role_id="implementer", rationale="edit",
                    routing_tier="fast", routing_reason="small edit token=hidden123", task_guidance="Use local defaults")])

    runner = h.RoutingAgentRunner(None, h.WorkspaceManager(tmp_path), settings(), llm=Intake())
    brief = runner.run_pm_intake(project_id="p", user_request="test",
                                available_roles=RoleRegistry.load_default().list_roles(), workspace_files=[])
    assignment, = brief.selected_members
    assert assignment.routing_tier == "fast" and assignment.routing_reason == "small edit [已隐藏]"
    assert assignment.task_guidance == "Use local defaults"


def test_preset_effort_is_explicit_and_parallel_capacity_uses_chosen_backend(tmp_path, monkeypatch):
    config = settings()
    config.default_backend = m.HarnessBackend.CODEX
    config.default_effort = "xhigh"
    monkeypatch.setattr(h, "codex_catalog", lambda _: {})
    runner = h.RoutingAgentRunner(None, h.WorkspaceManager(tmp_path), config)
    runner.concurrency.update(ConcurrencySettings(global_limit=5, codex=3, antigravity=1, adaptive=False))
    fast = m.RoleAssignment(instance_id="w", role_id="docs", rationale="docs", routing_tier="fast")
    deep = fast.model_copy(update={"routing_tier": "deep"})
    assert runner.effective_binding("docs", "w").effort == "medium"
    assert runner.effective_binding("docs", "w", "balanced").effort == "medium"
    assert runner._runner("p", deep).effort == "xhigh"
    assert runner._runner("p", deep).service_tier == "priority"
    assert runner._runner("p", fast).effort == "low"
    assert runner.can_schedule(deep, [fast]) and not runner.can_schedule(fast, [fast])
    assert runner.can_stage(fast)
    config.tier_bindings["fast"] = m.RoleHarnessBinding(backend="custom_api", model="cheap")
    assert not runner.can_stage(fast)


def test_custom_api_keeps_preset_through_tool_and_report_calls_and_attributes_runtime_model(tmp_path):
    class Writer:
        def chat_with_tools(self, messages, tools, **kwargs):
            assert kwargs == {"model": "requested", "reasoning_effort": "medium"}
            assert [tool["function"]["name"] for tool in tools] == ["write_file"]
            if len(messages) > 2:
                return LLMChatResponse(model="runtime")
            action = ToolCallRequest("w", "write_file", {"relative_path": "frontend/result.txt", "content": "保存"})
            return LLMChatResponse(model="runtime", tool_calls=[action])

        def complete_json(self, messages, schema, **kwargs):
            assert kwargs == {"model": "requested", "reasoning_effort": "medium"}
            return schema(summary="done", criteria_claimed=["AC1"])

    config = settings()
    config.tier_bindings["balanced"] = m.RoleHarnessBinding(backend="custom_api", model="requested", effort="medium")
    pm = create_orchestrator(tmp_path, llm=Writer(), harness_config=config, features=FeatureSettings())
    with pm.store:
        pm.store.create_project("p", "edit", pm.workspace.compute_snapshot(), harness_config=config)
        demo = DemoRunner("button", pm.workspace, pm.policy)
        brief = demo.run_pm_intake(project_id="p", user_request="edit", available_roles=[], workspace_files=[])
        member, = brief.selected_members
        member.routing_tier, member.allowed_tools = "balanced", ["write_file"]
        spec = demo.run_pm_synthesize_spec(brief=brief, proposals=[])
        spec.status = m.SpecStatus.LOCKED
        pm.store.save_brief(brief)
        pm.store.save_spec(spec)
        pm._create_orders(brief, spec, brief.selected_members)
        with pm.workspace.lock:
            pm._dispatch_ready(spec)
        events = pm.store.list_events("p")
        route, = [e.payload for e in events if e.event_type == "work.routed"]
        observed, = [e.payload for e in events if e.event_type == "model.observed"]
        assert route["model"] == "requested" and route["effort"] == "medium"
        assert observed["model_identity"]["model"] == "runtime" and observed["attempt_id"] == route["attempt_id"]
        assert cross_review.authors_for(pm.store, "p").keys == {"requested", "runtime"}


def test_parallel_dispatch_keeps_scopes_and_audits_the_pinned_reviewer(tmp_path, monkeypatch):
    config = settings(role_bindings={"review": dict(backend="codex", model="independent", effort="high")})
    pm = create_orchestrator(tmp_path, harness_config=config, features=FeatureSettings.full())
    monkeypatch.setattr(h, "codex_sandbox", lambda: True)
    barrier = Barrier(2, timeout=8)
    called = {}

    def invoke(self, root, messages, schema, writable):
        context = json.loads(messages[1]["content"])
        order = context["work_order"]
        actor = self.actor
        called[actor] = (self.backend.value, self.model, self.effort)
        assert order["task_guidance"] == "focus-" + actor and "focus-" not in messages[0]["content"]
        assert "run_command" not in context["effective_tools"]
        if actor == "qa":
            assert not writable and not order["write_scope"]
            assert set(context["effective_tools"]) == {"read_file"}
        else:
            assert writable and order["write_scope"] == [actor + "/**"]
            (root / actor).mkdir()
            (root / actor / "new.txt").write_text("ready")
            barrier.wait()
        cross_review.observe_model(self.model)
        return schema(summary="done", criteria_claimed=["AC1"])

    monkeypatch.setattr(h.CodexHarnessRunner, "_invoke", invoke)
    monkeypatch.setattr(h.AntigravityHarnessRunner, "_invoke", invoke)
    with pm.store:
        pm.store.create_project("p", "build", pm.workspace.compute_snapshot(), harness_config=config)
        demo = DemoRunner("contract", pm.workspace, pm.policy)
        brief = demo.run_pm_intake(project_id="p", user_request="build", available_roles=[], workspace_files=[])
        for member in brief.selected_members:
            member.routing_tier = "fast" if member.instance_id == "frontend" else "deep"
            member.task_guidance = "focus-" + member.instance_id
            member.routing_reason = "动因 password=not-public"
            member.allowed_tools = ["read_file", "write_file"]
            member.read_only = member.role_id == "qa"
        spec = demo.run_pm_synthesize_spec(brief=brief, proposals=[])
        spec.status = m.SpecStatus.LOCKED
        pm.store.save_brief(brief)
        pm.store.save_spec(spec)
        pm.workspace.authorized_scope = ["frontend", "backend"]
        pm._create_orders(brief, spec, brief.selected_members)
        with pm.workspace.lock:
            orders = pm._dispatch_ready(spec)
        assert {o.status for o in orders} == {m.WorkOrderStatus.AWAITING_REVIEW}
        assert called == {"backend": ("codex", "expert", "xhigh"), "frontend": ("antigravity", "quick", "low"),
                          "qa": ("codex", "independent", "high")}
        routes = [e for e in pm.store.list_events("p") if e.event_type == "work.routed"]
        assert len(routes) == 3
        assert "not-public" not in str(routes) and "focus-" not in str(routes)
        by_actor = {e.actor: e.payload for e in routes}
        assert by_actor["qa"]["source"] == "independent" and by_actor["qa"]["requested_tier"] == "deep"
        assert by_actor["frontend"]["source"] == by_actor["backend"]["source"] == "tier"
        for order in orders:
            entry = by_actor[order.instance_id]
            assert (entry["order_id"], entry["attempt_id"]) == (order.order_id, order.attempt_id)
            assert (entry["backend"], entry["model"], entry["effort"]) == called[order.instance_id]
        assert cross_review.authors_for(pm.store, "p").keys == {"quick", "expert"}
        assert all(g.revoked_at and "run_command" not in g.allowed_tools for g in pm.store.list_grants("p"))
        detail = pm.store.get_project_detail("p")
        scheduled = [o for o in orders if o.instance_id == "frontend"]
        assert recovery.resume_backends(pm.store, pm.runner, detail, recovery.ResumePlan("orders", scheduled)) == {
            m.HarnessBackend.ANTIGRAVITY}


def test_unrelated_tier_never_becomes_an_implicit_independent_reviewer(tmp_path):
    config = settings()
    config.default_model = "expert"
    runner = h.RoutingAgentRunner(None, h.WorkspaceManager(tmp_path), config)
    order = m.WorkOrder(order_id="q", project_id="p", instance_id="qa", role_id="qa", phase="verification",
                        title="read", goal="read", spec_version=1, base_snapshot="abc", routing_tier="deep")
    authors = cross_review.Authors(keys={"expert"}, names=["expert"])
    with pytest.raises(cross_review.ReviewBlocked):
        cross_review.reviewer_session(runner, authors, [order], order)
    with pytest.raises(cross_review.ReviewBlocked):
        cross_review.reviewer_session(runner, authors, [order])


def test_default_review_fallback_keeps_qa_effort_cap_while_explicit_review_does_not(tmp_path, monkeypatch):
    monkeypatch.setattr(h, "codex_catalog", lambda _: {})
    config = settings()
    config.default_backend, config.default_effort = m.HarnessBackend.CODEX, "xhigh"
    runner = h.RoutingAgentRunner(None, h.WorkspaceManager(tmp_path), config)
    order = m.WorkOrder(order_id="q", project_id="p", instance_id="qa", role_id="qa", phase="verification",
                        title="read", goal="read", spec_version=1, base_snapshot="abc", routing_tier="deep")
    authors = cross_review.Authors(keys={"expert"}, names=["expert"])
    chosen = cross_review.reviewer_session(runner, authors, [order], order)
    assert chosen.alternate and chosen.binding.model == "base" and chosen.binding.effort == "high"
    config.role_bindings["review"] = config.default_binding()
    explicit = cross_review.reviewer_session(runner, authors, [order], order)
    assert explicit.alternate and explicit.binding.effort == "xhigh"


def test_preflight_compares_every_planned_writer_with_eligible_reviewers_only():
    config = settings()
    config.default_model = "expert"
    plan = m.DraftPlan(revision=1, token="t", snapshot="s", content="update", write_scope=["src"])
    detail = m.ProjectDetailResponse(harness_config=config, workflow=m.Workflow(mode="plan", plan=plan),
        view=m.ProjectSnapshotView(project_id="p", user_request="update", status="plan"))
    flags = FeatureSettings.full()
    # Without named assignments the preliminary model count includes available presets.
    assert not plan_warnings(detail, flags)
    assert plan_warnings(detail.model_copy(update={"harness_config": m.ProjectHarnessConfig()}), flags)
    members = [m.RoleAssignment(instance_id="front", role_id="ui", rationale="button", routing_tier="fast",
                                write_scope=["src/ui"]),
               m.RoleAssignment(instance_id="back", role_id="implementer", rationale="api", routing_tier="deep",
                                write_scope=["src/api"]),
               m.RoleAssignment(instance_id="tester", role_id="qa", rationale="inspect", read_only=True)]
    plan.dispatch_preview = m.DispatchPreview(context_key="test", proposal=m.DispatchProposal(summary="update",
        acceptance_criteria=[dict(id="A", description="button", verifiable_by="tester")], selected_members=members),
        routes=[m.DispatchRoute(instance_id=a.instance_id, source=config.route_source(a.role_id, a.instance_id, a.routing_tier),
                                binding=config.resolve(a.role_id, a.instance_id, a.routing_tier)) for a in members])
    config.role_bindings["unrelated"] = m.RoleHarnessBinding(backend="custom_api", model="spare")
    config.tier_bindings["balanced"] = config.role_bindings["unrelated"]
    assert "全部写入成员" in plan_warnings(detail, flags)[0]
    stale = detail.model_copy(update={"dispatch_issue": "模型已更改"})
    assert not plan_warnings(stale, flags)  # No warning based on the now-obsolete writer identities.
    assert not plan_warnings(detail, FeatureSettings())  # No independent gate in lightweight mode.
    config.role_bindings["review"] = m.RoleHarnessBinding(backend="codex", model="openai/quick-high")
    assert plan_warnings(detail, flags)  # Aliasing an author via a different backend is still a conflict.
    config.role_bindings["tester"] = m.RoleHarnessBinding(backend="codex", model="independent")
    assert not plan_warnings(detail, flags)
    plan.dispatch_preview.routes[1].binding = m.RoleHarnessBinding(backend="codex", model="auto")
    assert plan_warnings(detail, flags)  # Unknown author cannot establish independence at preview time.
    plan.dispatch_preview.proposal.selected_members.pop(1)
    config.role_bindings.clear()
    assert not plan_warnings(detail, flags)  # One writer on a tier can use the default as reviewer.
