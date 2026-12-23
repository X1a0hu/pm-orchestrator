"""Use real grants, staging, command isolation and review with an offline model."""

import json
import os
import shutil
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from pm_orchestrator import (
    conversation,
    cross_review,
    dispatch,
    harnesses,
    recovery,
    server,
    verification,
)
from pm_orchestrator import models as m
from pm_orchestrator.agent_runner import _role_catalog
from pm_orchestrator.features import FeatureSettings
from pm_orchestrator.harness_rpc import HarnessTimeout
from pm_orchestrator.interfaces import WorkspaceChangedError
from pm_orchestrator.orchestrator import create_orchestrator

SCRIPTS = [f"src/web/{name}.js" for name in ("app", "planner", "itinerary", "services", "icons")]
TESTS = ["tests/test_workbench.py", "tests/test_web.py"]
FILES = ["src/web/index.html", "src/web/styles.css", "src/web/credits.html", *SCRIPTS, *TESTS]
CHECKS = [*(f"node --check {p}" for p in SCRIPTS), *(f"python -m pytest -q {p}" for p in TESTS)]
WITH_QA = FeatureSettings(qa_enabled=True, work_orders_enabled=True)


def proposal(**changes):
    member = {
        "role_id": "implementer",
        "instance_id": "dev",
        "rationale": "edit",
        "read_scope": FILES,
        "write_scope": FILES,
        "allowed_tools": ["read_file", "apply_patch", "diff_file", "run_command"],
        "allowed_environments": ["local"],
        "allowed_commands": CHECKS,
        "deliverable_owner_for": ["A"],
    }
    return m.RequirementBrief(
        project_id="p",
        user_request="edit",
        summary="edit",
        selected_members=[member | changes],
        acceptance_criteria=[{"id": "A", "description": "label", "verifiable_by": "dev"}],
    )


@pytest.fixture
def sandbox(tmp_path, monkeypatch, request):
    for path in FILES:
        target = tmp_path / path
        target.parent.mkdir(exist_ok=True, parents=True)
        target.write_text(
            'export const label = "old";\n'
            if path in SCRIPTS
            else "from pathlib import Path\ndef test_label():\n"
            '    assert Path("src/web/index.html").read_text() == "new"\n'
            '    assert not Path("other.txt").exists()\n'
            if path in TESTS
            else "old"
        )
    (tmp_path / "other.txt").write_text("unchanged")
    (tmp_path / ".env").write_text("PRIVATE=hidden")
    config = m.ProjectHarnessConfig(default_backend="codex", default_model="writer")
    pm = create_orchestrator(tmp_path, harness_config=config, features=getattr(request, "param", FeatureSettings()))
    monkeypatch.setattr(harnesses, "codex_sandbox", lambda: True)
    plan = m.DraftPlan(
        revision=1, token="t", snapshot=pm.workspace.compute_snapshot(), content="edit", write_scope=FILES
    )
    with pm.store as store:
        store.create_project("p", "edit", plan.snapshot, workspace_path=str(tmp_path), harness_config=config)
        store.save_workflow("p", m.Workflow(mode="plan", revision=1, plan=plan))
        conversation.confirm_plan(store, "p", plan)
        yield pm, plan
    pm.runner.close()


@pytest.mark.skipif(not shutil.which("node"), reason="node needed for real ES module checks")
@pytest.mark.parametrize("repeated", [False, True])
def test_redispatch_before_execution_in_one_confirmed_batch(sandbox, tmp_path, monkeypatch, repeated):
    pm, plan = sandbox
    monkeypatch.setenv("PATH", str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"])
    calls = []
    module_checks = [*(f"node --input-type=module --check < {p}" for p in SCRIPTS), *CHECKS[-2:]]

    def invoke(self, root, messages, schema, writable):
        context = json.loads(messages[1]["content"])
        calls.append(self.actor)
        assert root != tmp_path and not (root / ".env").exists()
        if self.actor == "pm":
            assert not writable and not pm.store.list_work_orders("p") and not pm.store.list_grants("p")
            catalog = next(r for r in context["available_roles"] if r["id"] == "implementer")
            assert "edit_file" in catalog["tools_by_phase"]["execution"]
            if len(calls) == 1:
                return proposal()
            assert "edit_file" in context["user_request"] and "isolated" in context["user_request"]
            return (
                proposal()
                if repeated
                else proposal(
                    allowed_tools=["read_file", "edit_file", "run_command"],
                    allowed_commands=module_checks,
                    allowed_environments=["isolated"],
                )
            )
        assert self.actor == "dev" and writable and not (root / "other.txt").exists()
        order = context["work_order"]
        assert order["read_scope"] == order["write_scope"] == FILES
        assert set(context["effective_tools"]) & {"edit_file", "write_file", "delete_file", "move_file"} == {
            "edit_file"
        }
        assert order["allowed_environments"] == ["isolated"] and order["allowed_commands"] == module_checks
        (root / FILES[0]).write_text("new")
        return schema(
            summary="edited",
            criteria_claimed=["A"],
            requested_operations=[
                {
                    "tool_name": "run_command",
                    "operation": c,
                    "target_environment": "isolated",
                    "criteria_ids": ["A"],
                    "diff_summary": "edit",
                    "impact": "test",
                    "rollback_plan": "discard",
                }
                for c in module_checks
            ],
        )

    monkeypatch.setattr(harnesses.CodexHarnessRunner, "_invoke", invoke)
    conversation.execute(pm, "p", plan)
    detail = pm.store.get_project_detail("p")
    assert calls == ["pm", "pm", "dev"]
    kinds = [e.event_type for e in detail.events]
    assert kinds.count("plan.confirmed") == kinds.count("team.replanning") == kinds.count("work.started") == 1
    assert kinds.count("team.sandboxed") == int(repeated)
    assert (tmp_path / FILES[0]).read_text() == "new" and (tmp_path / "other.txt").read_text() == "unchanged"
    (grant,) = detail.grants
    assert grant.revoked_at and grant.allowed_commands == module_checks and grant.write_scope == FILES
    (delivery,) = detail.deliverables
    assert [c.exit_code for c in delivery.self_check_commands] == [0] * len(module_checks)
    assert all(
        c.snapshot_hash == detail.view.current_snapshot and c.sandboxed for c in delivery.self_check_commands
    )
    assert detail.view.status == "completed" and detail.view.code_accepted


@pytest.mark.parametrize("sandbox", [WITH_QA], indirect=True)
@pytest.mark.parametrize("qa_first", [False, True])
def test_one_writer_repaired_with_independent_qa_unchanged(sandbox, qa_first, monkeypatch):
    pm, plan = sandbox
    attempts, planned = [], []

    def intake(**kwargs):
        brief = proposal()
        brief.change_intent = m.ChangeIntent.REFACTOR
        brief.risk_signals = [m.RiskCategory.CORE_FLOW]
        if qa_first:
            assert conversation._prepare_team(pm.registry, brief, pm.features)
            brief.selected_members.reverse()
        attempts.append(brief)
        return brief

    def plan_team(brief, *, direct_spec, **kwargs):
        assert direct_spec is None
        planned.append(brief)

    monkeypatch.setattr(pm.runner, "run_pm_intake", intake)
    monkeypatch.setattr(pm, "_plan_and_execute", plan_team)
    conversation.execute(pm, "p", plan)
    assert len(attempts) == 2 and len(planned) == 1
    brief = planned[0]
    assert brief.change_intent == m.ChangeIntent.REFACTOR and brief.risk_signals == [m.RiskCategory.CORE_FLOW]
    assert [a.instance_id for a in brief.selected_members] == (["qa", "dev"] if qa_first else ["dev", "qa"])
    dev, qa = sorted(brief.selected_members, key=lambda member: member.role_id)
    assert qa == attempts[0].selected_members[0 if qa_first else 1] and qa.review_focus == ["A"]
    assert "edit_file" in dev.allowed_tools and "write_file" not in dev.allowed_tools
    assert dev.write_scope == FILES and dev.allowed_environments == ["isolated"]
    event, = [e for e in pm.store.list_events("p") if e.event_type == "team.sandboxed"]
    assert event.payload["files"] == len(FILES) and not pm.store.list_grants("p")


@pytest.mark.parametrize("sandbox", [WITH_QA], indirect=True)
@pytest.mark.parametrize("extra", [
    {"allowed_tools": None}, {"allowed_tools": ["read_file", "write_file"]}, {"write_scope": ["tests/**"]},
    {"allowed_environments": ["production"]}, {"role_id": "implementer"}, {"deliverable_owner_for": ["A"]},
])
def test_sandbox_repair_rejects_other_writers_and_ambiguous_qa(sandbox, extra):
    pm, plan = sandbox
    brief = proposal()
    assert conversation._prepare_team(pm.registry, brief, pm.features)
    brief.selected_members[1] = brief.selected_members[1].model_copy(update=extra)
    assert dispatch.sandbox_assignment(pm, brief, plan, set(FILES)) is None


@pytest.mark.skipif(not shutil.which("node"), reason="node needed for real ES module checks")
@pytest.mark.parametrize("reviewer,passing", [("reader", True), ("author", True), ("reader", False)])
def test_automatic_repair_still_requires_independent_passing_qa(tmp_path, monkeypatch, reviewer, passing):
    from test_cross_review import Team

    label, js = "src/label.txt", "src/app.js"
    (tmp_path / "src").mkdir()
    (tmp_path / label).write_text("submit\n")
    (tmp_path / js).write_text('export const title = "label";\n')
    config = m.ProjectHarnessConfig(default_backend="codex", default_model="author",
        role_bindings={"qa": {"backend": "custom_api", "model": reviewer}})
    team = Team(commands=["test -s src/label.txt" if passing else "test -s src/missing.txt"])
    pm = create_orchestrator(tmp_path, llm=team, harness_config=config, features=WITH_QA)
    plan = m.DraftPlan(revision=1, token="t", snapshot=pm.workspace.compute_snapshot(), content="edit",
                       write_scope=[label, js])

    def intake(**kwargs):
        brief = proposal(read_scope=[label, js], write_scope=[label, js], allowed_commands=[f"node --check {js}"])
        brief.acceptance_criteria[0].verifiable_by = "qa"
        return brief

    def invoke(self, root, messages, schema, writable):
        assert self.actor == "dev" and writable
        cross_review.observe_model("author")
        (root / label).write_text("save\n")
        return schema(summary="edited", criteria_claimed=["A"], requested_operations=[{
            "tool_name": "run_command", "operation": f"node --input-type=module --check < {js}",
            "target_environment": "isolated", "criteria_ids": ["A"], "diff_summary": "label",
            "impact": "test", "rollback_plan": "discard",
        }])

    monkeypatch.setattr(pm.runner, "run_pm_intake", intake)
    monkeypatch.setattr(harnesses, "codex_sandbox", lambda: True)
    monkeypatch.setattr(harnesses.CodexHarnessRunner, "_invoke", invoke)
    with pm.store as store:
        store.create_project("p", "edit", plan.snapshot, workspace_path=str(tmp_path), harness_config=config)
        store.save_workflow("p", m.Workflow(mode="plan", revision=1, plan=plan))
        conversation.confirm_plan(store, "p", plan)
        conversation.execute(pm, "p", plan)
        detail = store.get_project_detail("p")
    pm.runner.close()
    assert sum(e.event_type == "team.sandboxed" for e in detail.events) == 1
    assert (tmp_path / label).read_text() == "save\n"
    assert all(g.revoked_at and (g.role_id == "implementer" or not g.write_scope) for g in detail.grants)
    assert detail.view.code_accepted == (reviewer != "author" and passing)
    if reviewer == "author":
        assert not team.calls and "独立模型" in detail.view.latest_review.summary
    else:
        assert team.calls == [("qa", reviewer), ("final", reviewer)]
        receipt, = next(d.self_check_commands for d in detail.deliverables if d.role_id == "qa")
        assert receipt.sandboxed and receipt.exit_code == (0 if passing else 1)
        if passing:
            assert detail.view.latest_review.criteria_statuses[0].assurance == "independent"


@pytest.mark.parametrize(
    "override",
    [
        {"allowed_tools": []},
        {"allowed_tools": ["read_file"]},
        {"allowed_environments": []},
        {"allowed_environments": ["production"]},
        {"read_scope": []},
        {"read_only": True},
        {"write_scope": ["other.txt"]},
        {"write_scope": ["src/**"]},
        {"allowed_commands": ["node --check src/web/app.js && echo unexpected"]},
        {"allowed_commands": ["python -m pytest -q tests/other.py"]},
        {"allowed_commands": ["deploy"]},
        {"allowed_tools": ["read_file", "unrecognized"]},
        {"allowed_commands": None},
    ],
)
def test_ambiguous_dispatch_pauses_without_issuing_grants_and_preserves_checkpoint(sandbox, monkeypatch, override):
    pm, plan = sandbox
    calls = []

    def intake(**kwargs):
        calls.append(kwargs)
        return proposal(**override)

    monkeypatch.setattr(pm.runner, "run_pm_intake", intake)
    monkeypatch.setattr(pm.runner, "run_member_execution", lambda **kw: pytest.fail("unexpected launch"))
    conversation.execute(pm, "p", plan)
    detail = pm.store.get_project_detail("p")
    assert len(calls) == 2 and detail.view.status == "blocked"
    assert not detail.grants and not detail.view.work_orders and not detail.brief and not detail.deliverables
    assert pm.workspace.compute_snapshot() == plan.snapshot
    assert recovery.resolve_resume(detail, pm.workspace, features=pm.features).phase == "dispatch"
    assert not recovery.resolve_resume(detail, pm.workspace, features=FeatureSettings.full())
    assert "echo unexpected" not in str(detail.events) and "unrecognized" not in str(detail.messages)


def test_workspace_drift_before_replanning_never_retries(sandbox, tmp_path, monkeypatch):
    pm, plan = sandbox
    calls = []

    def intake(**kwargs):
        calls.append(kwargs)
        (tmp_path / "other.txt").write_text("outside change")
        return proposal()

    monkeypatch.setattr(pm.runner, "run_pm_intake", intake)
    with pytest.raises(WorkspaceChangedError):
        conversation.execute(pm, "p", plan)
    assert len(calls) == 1 and not pm.store.list_grants("p")


def test_policy_cannot_be_overridden_by_native_tool_alias(sandbox):
    pm, plan = sandbox
    pm.policy.config.allowed_tools_by_environment["isolated"].remove("edit_file")
    catalog = _role_catalog(pm.registry.list_roles(), pm.policy)
    dev = next(role for role in catalog if role["id"] == "implementer")
    assert "edit_file" not in dev["tools_by_phase"]["execution"]
    assert "write_file" in dev["tools_by_phase"]["execution"]
    assert dispatch.sandbox_assignment(pm, proposal(), plan, set(FILES)) is None
    assignment = proposal(
        allowed_tools=["read_file", "edit_file"], allowed_environments=["isolated"], allowed_commands=[]
    )
    assert "tools" in dispatch.intake_issues(pm, assignment, plan, set(FILES))


@pytest.mark.parametrize(
    "scope,visible,issue",
    [
        (["src/**"], ["src/web/*.js"], None),
        (["src/web/app.js"], ["src/web/*.js"], None),
        (["src/web/app.js"], ["tests"], "read"),
        (["other.txt"], None, "scope"),
        (["src/web/app.js", "other.txt"], None, "scope"),
        (["src/web/new.js"], None, "create"),
        (["src/web/new.js"], ["src/web/*.js"], "create"),
        (["src/web/../bad"], None, "scope"),
    ],
)
def test_scope_preflight_under_confirmation_globs(sandbox, scope, visible, issue):
    pm, plan = sandbox
    draft = plan.model_copy(update={"write_scope": ["src/web/*.js"]})
    assignment = proposal(
        write_scope=scope, read_scope=visible, allowed_environments=["isolated"],
        allowed_tools=["read_file", "edit_file", "run_command"], allowed_commands=None,
    )
    assert dispatch.intake_issues(pm, assignment, draft, set(pm.workspace.list_files())) == ([issue] if issue else [])


@pytest.mark.parametrize(
    "read_scope,expected",
    [(["src/web/*.js"], []), (["src/web/new.??"], []), (["src/*.js"], ["scope"]), (["tests/**"], ["scope"])],
)
def test_new_file_must_match_candidate_read_scope(sandbox, read_scope, expected):
    pm, plan = sandbox
    target = "src/web/new.js"
    draft = plan.model_copy(update={"write_scope": [target]})
    assignment = proposal(
        write_scope=[target], read_scope=read_scope, allowed_environments=["isolated"],
        allowed_tools=["read_file", "write_file", "run_command"], allowed_commands=None,
    )
    original = assignment.model_copy(deep=True)
    assert dispatch.intake_issues(pm, assignment, draft, set(pm.workspace.list_files())) == expected
    assert assignment == original and draft.write_scope == [target]


def test_timeout_on_first_resumed_selection_keeps_feedback_and_retry_budget(sandbox, monkeypatch):
    pm, plan = sandbox
    attempts = []

    def intake(**kwargs):
        attempts.append(kwargs["user_request"])
        if len(attempts) == 3:
            raise HarnessTimeout("codex", "idle", True)
        if len(attempts) == 4:
            return proposal()
        return proposal(allowed_tools=[])

    monkeypatch.setattr(pm.runner, "run_pm_intake", intake)
    monkeypatch.setattr(pm.runner, "run_member_execution", lambda **kw: pytest.fail("unexpected launch"))
    conversation.execute(pm, "p", plan)
    with pytest.raises(HarnessTimeout):
        recovery.resume(pm, "p")
    pauses = [e.payload for e in pm.store.list_events("p") if e.event_type == "plan.dispatch_interrupted"]
    assert len(pauses) == 2 and pauses[0]["issues"] == pauses[1]["issues"] and "tools" in pauses[1]["issues"]
    pm.store.update_project_status("p", status="blocked", code_accepted=False)
    recovery.resume(pm, "p")
    assert len(attempts) == 5 and "edit_file" in attempts[2] and attempts[2] == attempts[3]
    assert not pm.store.list_work_orders("p") and not pm.store.list_grants("p")
    assert sum(e.event_type == "plan.confirmed" for e in pm.store.list_events("p")) == 1


def test_resume_rechecks_plan_once_and_keeps_risk_from_first_selection(sandbox, monkeypatch):
    pm, plan = sandbox
    attempts = []

    def intake(**kwargs):
        attempts.append(kwargs["user_request"])
        if len(attempts) == 1:
            failed = proposal(allowed_tools=[])
            failed.change_intent = m.ChangeIntent.REFACTOR
            failed.risk_signals = [m.RiskCategory.CORE_FLOW]
            return failed
        if len(attempts) == 2:
            return proposal(allowed_tools=[])
        return proposal(allowed_tools=["read_file", "edit_file", "run_command"], allowed_environments=["isolated"])

    def invoke(self, root, messages, schema, writable):
        assert writable and self.actor == "dev"
        (root / FILES[0]).write_text("new")
        return schema(summary="done", criteria_claimed=["A"])

    monkeypatch.setattr(pm.runner, "run_pm_intake", intake)
    monkeypatch.setattr(harnesses.CodexHarnessRunner, "_invoke", invoke)
    conversation.execute(pm, "p", plan)
    assert not pm.store.list_work_orders("p")
    recovery.resume(pm, "p")
    detail = pm.store.get_project_detail("p")
    assert len(attempts) == 3 and "edit_file" in attempts[2]
    assert detail.brief.change_intent == m.ChangeIntent.REFACTOR
    assert detail.brief.risk_signals == [m.RiskCategory.CORE_FLOW]
    assert not detail.view.code_accepted and "独立复核" in detail.view.latest_review.summary
    assert len(detail.grants) == 1 and len(detail.view.work_orders) == 1
    assert sum(e.event_type == "plan.confirmed" for e in detail.events) == 1
    assert not recovery.resolve_resume(detail, pm.workspace, features=pm.features)


def test_historical_missing_write_is_explained_without_replaying_the_batch(sandbox, tmp_path, monkeypatch):
    pm, plan = sandbox
    legacy = proposal()
    legacy.change_intent = m.ChangeIntent.REFACTOR
    monkeypatch.setattr(conversation, "_intake", lambda *a, **kw: legacy)

    def invoke(self, root, messages, schema, writable):
        assert not writable
        return schema(
            summary="no edit",
            help_requests=[
                {
                    "request_id": "help",
                    "from_instance_id": "dev",
                    "work_order_id": "id",
                    "discovered_dependency": "read only",
                    "needed_capability": "editing",
                    "blocks_current_order": True,
                }
            ],
        )

    monkeypatch.setattr(harnesses.CodexHarnessRunner, "_invoke", invoke)
    conversation.execute(pm, "p", plan)
    with TestClient(server.create_app(tmp_path, features=pm.features, auth_token="", auto_token=False)) as client:
        path = "/api/projects/p"
        before = client.get(path).raise_for_status().json()
        assert "只读" in before["dispatch_issue"] and not before["resume_available"]
        assert any("重构" in hint for hint in before["plan_warnings"])
        assert any("模型" in hint for hint in before["plan_warnings"])
        assert client.post(path + "/resume", json={"sync": True}).status_code == 409
        assert client.get(path).json()["grants"] == before["grants"]
        (tmp_path / FILES[0]).write_text("external")
        changed = client.get(path).json()
        assert changed["candidate_changed"] and not changed.get("dispatch_issue")


@pytest.mark.parametrize(
    "text,expected",
    [
        ("重构全站前端", True),
        ("Refactor the site", True),
        ("本轮只改文案，不做重构", False),
        ("Do not refactor the site", False),
        ("避免重构，修复按钮", False),
    ],
)
def test_draft_warns_about_independent_review_before_intake(sandbox, text, expected):
    pm, _ = sandbox
    detail = pm.store.get_project_detail("p")
    detail.workflow.mode = "plan"
    detail.workflow.plan.content = text
    warnings = verification.plan_warnings(detail, pm.features)
    assert any("工单和 QA" in warning for warning in warnings) == expected
    assert any("模型" in warning for warning in warnings) == expected
