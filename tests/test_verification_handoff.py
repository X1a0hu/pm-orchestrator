"""Host verification requests never grant the originating worker more permissions."""

import json
from types import SimpleNamespace

import pytest

from pm_orchestrator import models as m
from pm_orchestrator.agent_runner import AgentRunner
from pm_orchestrator.harnesses import CodexHarnessRunner, _export_strict_schema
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


def test_multiple_authorized_self_checks_keep_each_receipt_and_failure(tmp_path, monkeypatch):
    from pm_orchestrator.verification import command_result

    runner, args = setup_order(tmp_path)
    order = args['work_order']
    order.allowed_commands = ['test -f src/file', 'test -f missing', 'test -s src/file']
    order.allowed_environments = ['isolated']
    order.status = m.WorkOrderStatus.IN_PROGRESS
    runner.policy.issue(order)

    def invoke(root, messages, schema, writable):
        (root / 'src').mkdir()
        (root / 'src/file').write_text('changed')
        return schema(summary='checked', criteria_claimed=['A'],
                      requested_operations=[operation(cmd) for cmd in order.allowed_commands])

    monkeypatch.setattr(runner, '_invoke', invoke)
    delivery, evidence = runner.run_member_execution(**args)
    checks = delivery.self_check_commands
    assert not evidence and [c.command for c in checks] == order.allowed_commands
    assert [c.exit_code for c in checks] == [0, 1, 0]
    assert all(c.sandboxed and c.attempt_id == order.attempt_id and c.criteria_ids == ['A']
               and c.snapshot_hash == delivery.result_snapshot for c in checks)
    assert command_result(checks, delivery.result_snapshot, 'A') == 'failed'


@pytest.mark.parametrize('second', [operation('test -s file', 'local'), operation('test -s file', 'production'),
    operation('test -s file', tool='deploy_release'), operation('deploy'), operation('unlisted'), operation('echo done'),
    operation('test -s file') | {'criteria_ids': ['other']}, operation('test -f file')])
def test_mixed_batch_cannot_promote_or_run_even_first_command(tmp_path, monkeypatch, second):
    runner, args = setup_order(tmp_path)
    args['work_order'].allowed_commands = ['test -f file', 'test -s file', 'deploy', 'echo done']

    def invoke(root, messages, schema, writable):
        (root / 'src').mkdir()
        (root / 'src/file').write_text('changed')
        return schema(summary='checked', requested_operations=[operation('test -f file'), second])

    monkeypatch.setattr(runner, '_invoke', invoke)
    monkeypatch.setattr(runner.workspace, 'run_command', lambda *a, **kw: pytest.fail('unexpected execution'))
    with pytest.raises(PolicyViolationError, match='批量自测'):
        runner.run_member_execution(**args)
    assert not (tmp_path / 'src/file').exists()


@pytest.mark.parametrize("backend", ["codex", "api"])
@pytest.mark.parametrize("alternative", [True, False])
def test_report_preserves_verification_requirements(tmp_path, monkeypatch, backend, alternative):
    runner, args = setup_order(tmp_path)
    spec = args["spec"]
    clause = "可直接调用新增测试函数，全量回归交由主控" if alternative else "必须运行完整回归"
    spec.clauses[0].details = clause
    spec.acceptance_criteria[0].description = "验证摄影署名"
    spec.acceptance_criteria.append(spec.acceptance_criteria[0].model_copy(update={"id": "B"}))
    limitation = "隔离环境无 pytest，未运行全量回归"

    def report(messages, schema, **kwargs):
        context = json.loads(messages[1]["content"])
        requirements = context["spec"] if backend == "codex" else context
        assert requirements["clauses"][0]["details"] == clause
        assert requirements["acceptance_criteria"][0]["description"] == "验证摄影署名"
        if backend == "api":
            assert [c["id"] for c in requirements["acceptance_criteria"]] == ["A"]
        guidance = _export_strict_schema(schema)["properties"]["unresolved_issues"]["description"]
        assert guidance in messages[0]["content"]
        assert "必验失败" in guidance and "等价验证" in guidance and "summary" in guidance
        return schema(summary="直接调用测试通过。" + limitation if alternative else "缺少测试依赖",
                      criteria_claimed=["A"] if alternative else [],
                      unresolved_issues=[] if alternative else [limitation])

    if backend == "codex":
        monkeypatch.setattr(runner, "_invoke", lambda root, messages, schema, writable: report(messages, schema))
    else:
        client = SimpleNamespace(chat_with_tools=lambda *a, **kw: SimpleNamespace(content="", tool_calls=[]),
                                 complete_json=report)
        runner = AgentRunner(client, runner.policy, runner.workspace)
    delivery, evidence = runner.run_member_execution(**args)
    assert not evidence and not delivery.self_check_commands
    assert delivery.unresolved_issues == ([] if alternative else [limitation])
    if alternative:
        assert limitation in delivery.summary


def assert_handoff(deliverable, evidence, *, blocking=False):
    assert not evidence and not deliverable.self_check_commands
    request, = deliverable.help_requests
    assert request.suggested_role_id == "qa"
    assert request.from_instance_id == "instance" and request.work_order_id == "work"
    assert request.needed_capability == "independent_verification"
    assert request.blocks_current_order is blocking
    assert "should-not-run" not in request.model_dump_json()


@pytest.mark.parametrize("role_id", ["implementer", "ui"])
@pytest.mark.parametrize("env", ["host with chromium and python", "machine with local development and productivity tools"])
def test_environment_description_preserves_deliverable_without_running_command(tmp_path, monkeypatch, role_id, env):
    runner, args = setup_order(tmp_path, role_id)

    def invoke(root, messages, schema, writable):
        assert writable and "rework_feedback" in messages[0]["content"]
        (root / "src").mkdir()
        (root / "src/file").write_text("changes")
        return schema(summary="done", requested_operations=[operation(env=env)])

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
    delivery, evidence = runner.run_member_execution(**args)
    assert_handoff(delivery, evidence, blocking=True)
    assert delivery.help_requests[0].request_id == "suggested"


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


def verification_request():
    return m.HelpRequest(request_id="more", work_order_id="work", from_instance_id="instance",
                         suggested_role_id="qa-main", needed_capability="independent_verification",
                         discovered_dependency="echo should-not-run", blocks_current_order=False)


@pytest.mark.parametrize("handoff", ["unknown_env", "host with chromium and python", "report"])
def test_extra_qa_failure_blocks_a_passing_named_qa_after_handoff(tmp_path, handoff):
    from test_cross_review import Team, config, project

    class ExtraCheck(Team):
        def chat_with_tools(self, messages, tools, *, model=None):
            response = super().chat_with_tools(messages, tools, model=model)
            if len(messages) == 2 and json.loads(messages[1]["content"])["work_order"]["instance_id"] == "qa-extra":
                response.tool_calls[:] = [ToolCallRequest("fail", "run_command", {"command": "false"})]
                if handoff != "report":
                    response.tool_calls.append(ToolCallRequest("more", "run_command", {
                        "command": "echo should-not-run", "target_environment": handoff}))
            return response

        def complete_json(self, messages, schema, *, model=None):
            result = super().complete_json(messages, schema, model=model)
            order = json.loads(messages[1]["content"]).get("work_order")
            if order and order["instance_id"] == "qa-extra" and handoff == "report":
                result.help_requests.append(verification_request())
            return result

    team = ExtraCheck(commands=("test -f src/label.txt",))
    pm = project(tmp_path, config(qa="reader", pm="final-reader"), team,
                 reviewers=("qa-extra", "qa-main"), verifier="qa-main")
    with pm.store:
        detail = pm.store.get_project_detail("p")
        assert not detail.view.code_accepted
        by_actor = {e.produced_by: e for e in detail.evidence}
        assert by_actor["qa-main"].passed and not by_actor["qa-extra"].passed
        failed = by_actor["qa-extra"]
        status, = detail.view.latest_review.criteria_statuses
        assert status.status == "failed" and status.evidence_ids == [failed.evidence_id]
        delivery, = (d for d in detail.deliverables if d.instance_id == "qa-extra")
        assert failed.commands == delivery.self_check_commands
        assert [(c.command, c.exit_code) for c in failed.commands] == [("false", 1)]
        assert bool(delivery.unresolved_issues) == (handoff == "unknown_env")
        assert bool(delivery.help_requests) == (handoff != "unknown_env")
        assert all("should-not-run" not in r.model_dump_json() for r in delivery.help_requests)


@pytest.mark.parametrize("handoff", ["unknown_env", "host with chromium and python", "report", "denied_check"])
def test_host_regression_failure_survives_a_later_handoff(tmp_path, monkeypatch, handoff):
    runner, args = setup_order(tmp_path, "qa", "verification", ("read_file", "run_command"))
    runner.workspace.write_file("tests/test_app.py", "def test_app(): assert False", write_scope=["tests"])
    command = "python -m pytest -q -rs"
    order = args["work_order"]
    order.base_snapshot = runner.workspace.compute_snapshot()
    order.status = m.WorkOrderStatus.IN_PROGRESS
    if handoff == "denied_check":
        order.allowed_commands = [command]
    runner.policy.issue(order)
    args["spec"].preservation_contract = m.PreservationContract(baseline_checks=[command], regression_checks=[command])

    def regression(argv, *_):
        assert argv[-4:] == ["-m", "pytest", "-q", "-rs"]
        return SimpleNamespace(returncode=1, stdout="1 failed", stderr="")

    monkeypatch.setattr(runner.workspace, "_launch_command", regression)
    options = ({"help_requests": [verification_request()]} if handoff in ("report", "denied_check") else
               {"requested_operations": [operation(env=handoff)]})
    if handoff == "denied_check":
        options["proposed_verification_commands"] = ["echo should-not-run"]
    monkeypatch.setattr(runner, "_invoke", lambda root, messages, schema, writable: schema(
        summary="claimed", verification_passed=True, criteria_claimed=["A"], **options))
    delivery, evidence = runner.run_member_execution(**args)
    failure, = evidence
    assert not failure.passed and not failure.inconclusive and failure.criteria_ids == ["A"]
    assert failure.commands == delivery.self_check_commands
    assert [(c.command, c.exit_code, c.attempt_id) for c in failure.commands] == [(command, 1, order.attempt_id)]
    assert bool(delivery.unresolved_issues) == (handoff in ("unknown_env", "denied_check"))
    assert bool(delivery.help_requests) == (handoff != "unknown_env")
    assert all("should-not-run" not in r.model_dump_json() for r in delivery.help_requests)


@pytest.mark.parametrize("retry_item", ["A", "B"])
def test_handoff_honors_only_a_matching_retry_and_never_creates_a_pass(tmp_path, monkeypatch, retry_item):
    runner, args = setup_order(tmp_path, "qa", "verification", ("read_file", "run_command"))
    args["work_order"].criteria_ids.append("B")
    args["spec"].acceptance_criteria.append(args["spec"].acceptance_criteria[0].model_copy(update={"id": "B"}))
    outcomes = iter([1, 0])

    def retry(command, **kwargs):
        return m.CommandExecutionRecord(command=command, exit_code=next(outcomes), sandboxed=True,
                                        snapshot_hash=runner.workspace.compute_snapshot())

    monkeypatch.setattr(runner.workspace, "run_command", retry)
    calls = [ToolCallRequest(str(i), "run_command", {"command": "test -d src", "criteria_ids": [cid]})
             for i, cid in enumerate(["A", retry_item])]
    client = SimpleNamespace(chat_with_tools=lambda *a, **kw: SimpleNamespace(content="", tool_calls=calls),
                             complete_json=lambda messages, schema, **kw: schema(
                                 summary="claimed", verification_passed=True, criteria_claimed=["B"],
                                 help_requests=[verification_request()]))
    api = AgentRunner(client, runner.policy, runner.workspace, max_tool_steps=1)
    delivery, evidence = api.run_member_execution(**args)
    assert [c.exit_code for c in delivery.self_check_commands] == [1, 0]
    if retry_item == "A":
        assert not evidence
    else:
        failure, = evidence
        assert failure.criteria_ids == ["A"] and not failure.passed and not failure.inconclusive
        assert failure.commands == delivery.self_check_commands


def test_handoff_keeps_a_failed_static_inspection(tmp_path, monkeypatch):
    runner, args = setup_order(tmp_path, "qa", "verification", ("read_file",))
    runner.workspace.write_file("src/label.txt", "old", write_scope=["src"])
    monkeypatch.setattr(runner, "_invoke", lambda root, messages, schema, writable: schema(
        summary="old label", verification_passed=False, criteria_claimed=["A"], test_cases=["read src/label.txt"],
        expected_vs_actual="expected new, found old", help_requests=[verification_request()]))
    delivery, evidence = runner.run_member_execution(**args)
    failure, = evidence
    assert not failure.passed and failure.check_kind == "static_inspection"
    assert failure.expected_vs_actual == "expected new, found old" and delivery.help_requests


@pytest.mark.parametrize("env,tools,limits", [
    ("unlisted_env", ["run_command"], {"allowed_environments": ["isolated"]}),
    ("unlisted_env", ["read_file"], {}),
    ("dev", ["read_file"], {"allowed_environments": ["isolated"]}),
    ("isolated", ["read_file"], {"allowed_environments": []}),
    ("isolated", ["read_file"], {"allowed_commands": ["test -d src"]}),
    ("host with chromium and python", ["run_command"], {"allowed_commands": []}),
    ("host with production_db", ["run_command"], {}),
    ("machine with prod1", ["run_command"], {}),
    ("host with staging", ["run_command"], {}),
    ("machine with python and eu_STAGING2", ["run_command"], {}),
])
@pytest.mark.parametrize("backend", ["api", "codex"])
def test_explicit_denial_is_never_downgraded_to_a_handoff(tmp_path, monkeypatch, env, tools, limits, backend):
    runner, args = setup_order(tmp_path, tools=tools)
    order = args["work_order"].model_copy(update=limits)
    order.status = m.WorkOrderStatus.IN_PROGRESS
    runner.policy.issue(order)
    args["work_order"] = order
    monkeypatch.setattr(runner.workspace, "_launch_command", lambda *a, **kw: pytest.fail("unauthorized command"))
    if backend == "codex":
        monkeypatch.setattr(runner, "_invoke", lambda root, messages, schema, writable: schema(
            summary="done", requested_operations=[operation(env=env)]))
        with pytest.raises(PolicyViolationError):
            runner.run_member_execution(**args)
    else:
        call = ToolCallRequest("1", "run_command", {"command": "echo should-not-run", "target_environment": env})
        client = SimpleNamespace(chat_with_tools=lambda *a, **kw: SimpleNamespace(content="", tool_calls=[call]),
                                 complete_json=lambda messages, schema, **kw: schema(summary="done"))
        delivery, evidence = AgentRunner(client, runner.policy, runner.workspace, max_tool_steps=1).run_member_execution(**args)
        assert delivery.unresolved_issues and not delivery.help_requests
        assert not delivery.self_check_commands and not evidence
