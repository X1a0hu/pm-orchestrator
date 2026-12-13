"""Host verification requests never grant the originating worker more permissions."""

from types import SimpleNamespace

import pytest

from pm_orchestrator import models as m
from pm_orchestrator.agent_runner import AgentRunner
from pm_orchestrator.harnesses import CodexHarnessRunner
from pm_orchestrator.interfaces import ApprovalRequiredError, PolicyViolationError, ToolCallRequest
from pm_orchestrator.policy import PolicyEngine
from pm_orchestrator.registry import RoleRegistry
from pm_orchestrator.workspace import WorkspaceManager


def setup_order(tmp_path, role_id="implementer", phase="execution", tools=("read_file", "write_file", "run_command")):
    workspace = WorkspaceManager(tmp_path)
    runner = CodexHarnessRunner(PolicyEngine(), workspace)
    role = RoleRegistry.load_default().get(role_id)
    order = m.WorkOrder(project_id="p", order_id="work", role_id=role.id, instance_id="instance",
                        title="check", goal="check", spec_version=1, phase=phase,
                        base_snapshot=workspace.compute_snapshot(), allowed_tools=list(tools),
                        write_scope=["src"] if "write_file" in tools else [], criteria_ids=["A"])
    spec = m.UnifiedSpec(project_id="p", version=1, status="locked", summary="test",
                         clauses=[dict(clause_id="S", title="test", details="test", owner_instance_id="instance")],
                         acceptance_criteria=[dict(id="A", description="works", verifiable_by="qa")])
    return runner, dict(spec=spec, work_order=order, role=role)


def operation(command="echo should-not-run", env="isolated", tool="run_command"):
    return dict(tool_name=tool, operation=command, target_environment=env,
                diff_summary="test", impact="test", rollback_plan="none")


def assert_handoff(deliverable, evidence):
    assert not evidence and not deliverable.self_check_commands
    request, = deliverable.help_requests
    assert request.suggested_role_id == "qa"
    assert request.from_instance_id == "instance" and request.work_order_id == "work"
    assert request.needed_capability == "independent_verification"
    assert not request.blocks_current_order
    assert "should-not-run" not in request.model_dump_json()


@pytest.mark.parametrize("role_id", ["implementer", "ui"])
def test_environment_description_preserves_deliverable_without_running_command(tmp_path, monkeypatch, role_id):
    runner, args = setup_order(tmp_path, role_id)

    def invoke(root, messages, schema, writable):
        assert writable and "rework_feedback" in messages[0]["content"]
        (root / "src").mkdir()
        (root / "src/file").write_text("changes")
        return schema(summary="done", requested_operations=[operation(env="host with chromium and python")])

    monkeypatch.setattr(runner, "_invoke", invoke)
    monkeypatch.setattr(runner.workspace, "run_command", lambda *a, **kw: pytest.fail("unauthorized execution"))
    delivery, evidence = runner.run_member_execution(**args)
    assert delivery.changed_files == ["src/file"] and (tmp_path / "src/file").read_text() == "changes"
    assert_handoff(delivery, evidence)


@pytest.mark.parametrize(("role_id", "phase"), [("devops", "verification"), ("qa", "verification"),
                                               ("implementer", "execution")])
def test_readonly_command_request_has_no_fabricated_evidence(tmp_path, monkeypatch, role_id, phase):
    runner, args = setup_order(tmp_path, role_id, phase, ("read_file",))
    monkeypatch.setattr(runner, "_invoke", lambda root, messages, schema, writable: schema(
        summary="claimed", verification_passed=True, criteria_claimed=["A"],
        requested_operations=[operation()], proposed_verification_commands=["echo should-not-run"]))
    assert_handoff(*runner.run_member_execution(**args))


def test_repeated_handoff_contains_no_model_supplied_command(tmp_path, monkeypatch):
    runner, args = setup_order(tmp_path, tools=("read_file",))
    help_request = dict(request_id="suggested", work_order_id="work", from_instance_id="instance",
                        needed_capability="independent_verification", discovered_dependency="echo should-not-run")
    monkeypatch.setattr(runner, "_invoke", lambda root, messages, schema, writable: schema(
        summary="done", requested_operations=[operation()], help_requests=[help_request, help_request]))
    assert_handoff(*runner.run_member_execution(**args))


@pytest.mark.parametrize(("command", "env"), [("echo normal", "production"), ("printenv", "isolated")])
def test_high_risk_authorization_still_required(tmp_path, monkeypatch, command, env):
    runner, args = setup_order(tmp_path)
    monkeypatch.setattr(runner, "_invoke", lambda root, messages, schema, writable: schema(
        summary="done", requested_operations=[operation(command, env)]))
    with pytest.raises(ApprovalRequiredError):
        runner.run_member_execution(**args)


@pytest.mark.parametrize("op", [operation(env="prod"), operation(command="deploy release"),
                                operation(tool="deploy_release"), operation(command="printenv")])
def test_restricted_worker_cannot_transfer_risky_operation(tmp_path, monkeypatch, op):
    runner, args = setup_order(tmp_path, tools=("read_file",))
    monkeypatch.setattr(runner, "_invoke", lambda root, messages, schema, writable: schema(
        summary="done", requested_operations=[op]))
    with pytest.raises(PolicyViolationError):
        runner.run_member_execution(**args)


def test_custom_api_unauthorized_command_becomes_independent_check(tmp_path):
    external, args = setup_order(tmp_path, tools=("read_file",))
    call = ToolCallRequest("1", "run_command", {"command": "echo should-not-run"})
    client = SimpleNamespace(chat_with_tools=lambda *a, **kw: SimpleNamespace(content="", tool_calls=[call]),
                             complete_json=lambda messages, schema, **kw: schema(summary="done"))
    runner = AgentRunner(client, external.policy, external.workspace, max_tool_steps=1)
    delivery, evidence = runner.run_member_execution(**args)
    assert not delivery.unresolved_issues
    assert_handoff(delivery, evidence)
