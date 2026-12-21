"""The coordinator owns acceptance, including under the production lightweight defaults."""

import json

import pytest
from fastapi.testclient import TestClient

from pm_orchestrator import models as m, server
from pm_orchestrator.features import FeatureSettings
from pm_orchestrator.interfaces import LLMChatResponse, ToolCallRequest
from pm_orchestrator.orchestrator import create_orchestrator
from pm_orchestrator.verification import command_result


class Worker:
    def __init__(self, calls, claims, observer=''):
        self.calls, self.claims, self.observer = calls, claims, observer

    def chat_with_tools(self, messages, tools, *, model):
        if len(messages) > 2 or json.loads(messages[1]['content'])['work_order']['instance_id'] == self.observer:
            return LLMChatResponse(model=model)
        return LLMChatResponse(model=model, tool_calls=[ToolCallRequest(str(i), tool, params)
            for i, (tool, params) in enumerate(self.calls)])

    def complete_json(self, messages, schema, *, model):
        assert schema.__name__ == '_ExecutionReport'
        data = json.loads(messages[1]['content'])
        assert 'review_base' not in data['work_order']
        return schema(summary='worker claims success', verification_passed=True, criteria_claimed=self.claims)


def run(tmp_path, calls=(), claims=('a',), ids=('a',), verifier='dev', path='label.txt', plan_text='',
        observer=''):
    cfg = m.ProjectHarnessConfig(default_model='writer')
    pm = create_orchestrator(tmp_path, llm=Worker(calls, list(claims), observer), harness_config=cfg, features=FeatureSettings())
    with pm.store as store:
        pm.workspace.write_file(path, 'submit', write_scope=['.'])
        store.create_project('p', 'label', pm.workspace.compute_snapshot(), workspace_path=str(tmp_path), harness_config=cfg)
        member = m.RoleAssignment(instance_id='dev', role_id='implementer', rationale='fix',
            write_scope=[path], deliverable_owner_for=list(ids))
        brief = m.RequirementBrief(project_id='p', summary='label', user_request='change', selected_members=[member],
            acceptance_criteria=[dict(id=key, description='label', verifiable_by=verifier) for key in ids])
        spec = m.UnifiedSpec(project_id='p', status='locked', version=1, summary='label',
            clauses=[dict(clause_id='cl', owner_instance_id='dev', title='label', details='save')],
            acceptance_criteria=brief.acceptance_criteria)
        if plan_text:
            plan = m.DraftPlan(revision=1, token='confirmed', snapshot=pm.workspace.compute_snapshot(),
                               write_scope=[path], content=plan_text)
            store.save_workflow('p', m.Workflow(mode='execute', revision=1, plan=plan))
        if observer:
            brief.selected_members.append(m.RoleAssignment(instance_id=observer, role_id='implementer',
                rationale='observe', read_only=True, deliverable_owner_for=list(ids)))
        store.save_brief(brief)
        store.save_spec(spec)
        pm._create_orders(brief, spec, brief.selected_members)
        pm._advance(brief, spec)
        return store.get_project_detail('p')


WRITE = ('write_file', dict(relative_path='label.txt', content='save'))
CHECK = ('run_command', dict(command='grep -qx save label.txt'))


@pytest.mark.parametrize('calls,claims,expected', [
    ([], [], 'unverified'),
    ([WRITE], ['a'], 'unverified'),
    ([WRITE, CHECK], [], 'unverified'),
    ([('run_command', dict(command='test -f label.txt'))], ['a'], 'unverified'),
    ([('run_command', dict(command='test -f label.txt')), WRITE], ['a'], 'unverified'),
    ([WRITE, ('run_command', dict(command='true'))], ['a'], 'unverified'),
    ([WRITE, ('run_command', dict(command=' # pytest'))], ['a'], 'unverified'),
    ([WRITE, ('run_command', dict(command=' ( true ) '))], ['a'], 'unverified'),
    ([WRITE, ('run_command', dict(command='false || echo OK'))], ['a'], 'unverified'),
    ([WRITE, ('run_command', dict(command='echo OK'))], ['a'], 'unverified'),
    ([WRITE, ('run_command', dict(command='printf success'))], ['a'], 'unverified'),
    ([WRITE, ('run_command', dict(command='false')), CHECK], ['a'], 'failed'),
    ([WRITE, ('run_command', dict(command='false'))], [], 'failed'),
])
def test_lightweight_does_not_accept_empty_mismatched_stale_or_failed_checks(tmp_path, calls, claims, expected):
    detail = run(tmp_path, calls, claims)
    review = detail.view.latest_review
    assert detail.view.status == 'blocked' and not detail.view.code_accepted
    assert review.execution_complete and not review.code_accepted
    assert review.criteria_statuses[0].status == expected and review.criteria_statuses[0].assurance == 'none'
    assert all(g.revoked_at for g in detail.grants)


@pytest.mark.parametrize('command', [' ', '# pytest', ' ( true ) ', 'true; :; echo ok',
    '/bin/true && (echo hello)', '(pwd || true)', 'sh -c "true"', 'false || true', 'false; true',
    'echo "test -f file; grep"', 'printf ok && :', 'exit 0', 'true\n# all passed', 'ls -lah',
    'case x in y) esac', '2>&1', '> /dev/null', 'echo ok 2>&1', 'false | cat 2>&1', 'false 2>&1; grep x y'])
def test_no_op_shell_receipts_are_not_positive_proof(command):
    record = m.CommandExecutionRecord(command=command, snapshot_hash='s', exit_code=0, sandboxed=True)
    assert command_result([record], 's') == 'unverified'
    record.command = 'test -f example && echo ok'
    assert command_result([record], 's') == 'verified'


@pytest.mark.parametrize('command', [
    'grep -qx nonexistent label.txt | tail -n 5', 'false | cat', 'false; test -f label.txt',
    '! grep -qx nonexistent label.txt', 'false & test -f label.txt', 'false\ntest -f label.txt',
    'sh -c "false | cat" && test -f label.txt', 'exit 0 && grep missing label.txt',
])
def test_masked_exit_cannot_be_positive_proof_even_when_the_shell_succeeds(tmp_path, command):
    detail = run(tmp_path, [WRITE, ('run_command', dict(command=command))])
    receipt, = detail.deliverables[0].self_check_commands
    assert receipt.exit_code == 0 and receipt.sandboxed
    assert detail.view.latest_review.criteria_statuses[0].status == 'unverified'
    assert not detail.view.code_accepted


@pytest.mark.parametrize('command', [
    'test -f a.txt && test ! -f b.txt', 'grep -q "a|b" input', 'sh -c "test -f a && echo ok"',
    'python -c "import sys; assert sys.version_info.major == 3"', '(test -f a) && (test -f b)',
])
def test_check_arguments_and_success_dependent_chains_keep_their_meaning(command):
    receipt = m.CommandExecutionRecord(command=command, snapshot_hash='s', exit_code=0, sandboxed=True)
    assert command_result([receipt], 's') == 'verified'


@pytest.mark.parametrize('command', ["python3 -c 'assert True' 2>&1", 'grep -qx save label.txt >/dev/null 2>&1',
                                     'grep -qx save label.txt >&2', 'test -f label.txt < /dev/null'])
def test_redirection_preserves_status_and_an_earlier_diagnostic_does_not_invalidate_it(tmp_path, command):
    detail = run(tmp_path, [('run_command', {'command': 'ls'}), WRITE, ('run_command', {'command': command})])
    diagnostic, check = detail.deliverables[0].self_check_commands
    assert diagnostic.snapshot_hash != check.snapshot_hash and check.sandboxed and check.exit_code == 0
    assert detail.view.code_accepted
    assert command_result([diagnostic.model_copy(update={'exit_code': 1}), check], check.snapshot_hash) == 'failed'


def test_blank_command_never_runs(tmp_path, monkeypatch):
    from pm_orchestrator.workspace import WorkspaceManager

    monkeypatch.setattr(WorkspaceManager, '_launch_command', lambda *a: pytest.fail('no process expected'))
    detail = run(tmp_path, [WRITE, ('run_command', dict(command='   '))])
    assert not detail.view.code_accepted and not detail.deliverables[0].self_check_commands
    assert '不能为空' in str(detail.deliverables[0].unresolved_issues)


def test_scope_and_criterion_bindings_survive_review(tmp_path):
    detail = run(tmp_path, [WRITE, ('run_command', {**CHECK[1], 'criteria_ids': ['a']})],
                 ['a', 'b'], ['a', 'b'])
    a, b = detail.view.latest_review.criteria_statuses
    assert a.assurance == 'self_check' and b.status == 'unverified' and not detail.view.code_accepted
    command, = detail.deliverables[0].self_check_commands
    assert command.criteria_ids == ['a'] and command.snapshot_hash == detail.view.current_snapshot
    assert command.attempt_id == detail.deliverables[0].attempt_id == detail.grants[0].attempt_id


def test_self_check_does_not_impersonate_a_named_verifier(tmp_path):
    detail = run(tmp_path, [WRITE, CHECK], verifier='qa-assigned')
    assert not detail.view.code_accepted and 'qa-assigned' in detail.view.latest_review.criteria_statuses[0].notes


@pytest.mark.parametrize('name', ['dev2', 'implementer'])
def test_self_check_by_a_writer_cannot_stand_in_for_a_named_read_only_observer(tmp_path, name):
    detail = run(tmp_path, [WRITE, CHECK], verifier=name, observer=name)
    writer, observer = detail.view.work_orders
    assert writer.write_scope and not observer.write_scope and observer.instance_id == name
    assert not detail.deliverables[1].self_check_commands and not detail.deliverables[1].unresolved_issues
    assert detail.view.latest_review.execution_complete and not detail.view.code_accepted
    result, = detail.view.latest_review.criteria_statuses
    assert result.status == 'unverified' and name in result.notes and result.assurance == 'none'


def test_actual_sensitive_change_needs_independent_review_even_without_declared_risk(tmp_path):
    detail = run(tmp_path, [('write_file', dict(relative_path='auth/acl.py', content='x')),
                            ('run_command', dict(command='test -f auth/acl.py'))], path='auth/acl.py')
    assert not detail.view.code_accepted and '独立复核' in detail.view.latest_review.summary


@pytest.mark.parametrize('text', ['修改用户权限', '新增数据迁移', '准备生产部署'])
def test_confirmed_high_risk_plan_cannot_be_downgraded_by_intake(tmp_path, text):
    detail = run(tmp_path, [WRITE, CHECK], plan_text=text)
    assert not detail.view.code_accepted and '独立复核' in detail.view.latest_review.summary


def test_external_change_keeps_old_receipts_but_retires_acceptance_in_ui(tmp_path):
    detail = run(tmp_path, [WRITE, CHECK])
    assert detail.view.code_accepted and detail.view.latest_review.criteria_statuses[0].assurance == 'self_check'
    (tmp_path / 'label.txt').write_text('external update')
    with TestClient(server.create_app(tmp_path)) as client:
        response = client.get('/api/projects/p').json()
        assert response['candidate_changed'] and not response['view']['code_accepted']
        assert response['view']['latest_review']['snapshot_hash'] == detail.view.current_snapshot
        assert 'batch_base_files' not in str(response['events'])


def test_only_a_repeat_of_the_same_check_can_clear_failure():
    failed = m.CommandExecutionRecord(command='pytest tests/test_api.py', exit_code=1, snapshot_hash='s')
    passed = failed.model_copy(update={'exit_code': 0})
    assert command_result([failed, passed], 's') == 'verified'
    split = [failed.model_copy(update={'criteria_ids': ['a']}), passed.model_copy(update={'criteria_ids': ['b']})]
    assert command_result(split, 's') == command_result(split, 's', 'a') == 'failed'
    assert command_result(split, 's', 'b') == 'verified'
    assert command_result([failed, passed.model_copy(update={'environment': 'dev'})], 's') == 'failed'
    assert command_result([passed.model_copy(update={'verification_eligible': False})], 's') == 'unverified'


@pytest.mark.parametrize('claims', [('a', 'b'), ('a',)])
def test_independent_qa_keeps_scoped_success_and_does_not_drop_failures(tmp_path, claims):
    from pm_orchestrator.agent_runner import AgentRunner
    from pm_orchestrator.policy import PolicyEngine
    from pm_orchestrator.registry import RoleRegistry
    from pm_orchestrator.workspace import WorkspaceManager

    ws, policy = WorkspaceManager(tmp_path), PolicyEngine()
    ws.write_file('label.txt', 'save', write_scope=['.'])
    spec = m.UnifiedSpec(project_id='p', version=1, status='locked', summary='label',
        clauses=[dict(clause_id='c', owner_instance_id='dev', title='label', details='save')],
        acceptance_criteria=[dict(id=key, description='label', verifiable_by='qa') for key in ('a', 'b')])
    order = m.WorkOrder(project_id='p', order_id='q', instance_id='reader', role_id='qa', phase='verification',
        title='review', goal='label', allowed_tools=['run_command'], criteria_ids=['a', 'b'], spec_version=1,
        base_snapshot=ws.compute_snapshot(), status='in_progress')
    policy.issue(order)
    runner = AgentRunner(Worker([('run_command', {**CHECK[1], 'criteria_ids': ['a']}),
                                 ('run_command', {'command': 'false', 'criteria_ids': ['b']})], claims), policy, ws)
    delivery, evidence = runner.run_member_execution(spec=spec, work_order=order, role=RoleRegistry.load_default().get('qa'))
    assert [(e.criteria_ids, e.passed) for e in evidence] == [(['a'], True), (['b'], False)]
    assert all(e.commands == delivery.self_check_commands for e in evidence)
