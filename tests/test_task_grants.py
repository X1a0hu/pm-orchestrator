"""Exercise actual scoped tools, candidate isolation and the approval boundary."""

import hashlib
import json
import os
import sys
from pathlib import Path
from datetime import datetime
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from pm_orchestrator import models as m, server
from pm_orchestrator.agent_runner import AgentRunner
from pm_orchestrator.harnesses import PromotionGate, StagingWorkspace
from pm_orchestrator.interfaces import ApprovalRequiredError, CandidateChangedError, PolicyViolationError, ToolCallRequest
from pm_orchestrator.policy import PolicyEngine
from pm_orchestrator.registry import RoleRegistry
from pm_orchestrator.workspace import WorkspaceManager


@pytest.fixture
def issued(tmp_path):
    ws = WorkspaceManager(tmp_path / 'repo')
    ws.write_file('a/readme', 'same line', write_scope=['a'])
    ws.write_file('b/readme', 'same line', write_scope=['b'])
    policy = PolicyEngine()
    order = m.WorkOrder(order_id='work-1', project_id='p', instance_id='editor', role_id='implementer',
        title='test', goal='test', spec_version=1, phase=m.Phase.EXECUTION, status='in_progress',
        base_snapshot=ws.compute_snapshot(), read_scope=['a'], write_scope=['a'],
        allowed_environments=['isolated'], allowed_tools=['list_files', 'search_files', 'diff_file', 'read_file',
                                                          'write_file', 'run_command'])
    return ws, policy, order, policy.issue(order), RoleRegistry.load_default().get(order.role_id)


def test_lease_binds_actor_order_version_phase_permissions_and_expires(issued):
    ws, policy, order, grant, role = issued
    policy.check_grant(order, 'read_file')
    for key, value in dict(status='blocked', project_id='q', order_id='different', instance_id='qa',
            role_id='qa', phase='release', attempt_id='', spec_version=2, read_scope=None, write_scope=['.'],
            allowed_tools=['deploy_release'], allowed_environments=None, allowed_commands=['new'], base_snapshot='x').items():
        with pytest.raises(PolicyViolationError):
            policy.check_grant(order.model_copy(update={key: value}))
    with pytest.raises(PolicyViolationError):
        policy.check_grant(order, now=datetime.fromisoformat(grant.expires_at))
    with pytest.raises(PolicyViolationError):
        ws.run_command('true', project_id='p', work_order=order, role=role, policy=policy, target_environment='dev')
    old = order.model_copy(deep=True)
    assert policy.revoke(order, 'done').revoked_at
    order.allowed_commands = ['true']
    policy.issue(order)
    with pytest.raises(PolicyViolationError):
        policy.check_grant(old)
    with pytest.raises(PolicyViolationError):
        PolicyEngine().check_grant(order)
    with pytest.raises(PolicyViolationError, match='命令'):
        ws.run_command('false', project_id='p', work_order=order, role=role, policy=policy)


def test_coordinator_and_issuing_engine_reject_unknown_unsigned_orders(tmp_path, issued):
    from pm_orchestrator.orchestrator import create_orchestrator

    _, policy, order, _, _ = issued
    unsigned = order.model_copy(update={'order_id': 'unsigned', 'attempt_id': ''})
    pm = create_orchestrator(tmp_path / 'other', harness_config=m.ProjectHarnessConfig(default_backend='codex'))
    with pm.store:
        for engine in (pm.policy, policy):
            with pytest.raises(PolicyViolationError):
                engine.check_grant(unsigned, 'run_command')
    pm.runner.close()


def test_scopes_apply_to_read_search_diff_stage_and_promotion(issued):
    ws, policy, order, _, role = issued
    base = ws.capture_file_hashes()
    runner = AgentRunner(None, policy, ws)
    spec = SimpleNamespace(shared_file_owners={})

    def tool(name, **kwargs):
        return runner._execute_tool(ToolCallRequest('id', name, kwargs), set(order.allowed_tools),
                                    spec, order, role, None, None, base)

    assert tool('list_files') == ['a/readme']
    assert [m['path'] for m in tool('search_files', query='same')['matches']] == ['a/readme']
    for name in ('read_file', 'diff_file'):
        with pytest.raises(PolicyViolationError):
            tool(name, relative_path='b/readme')
    with StagingWorkspace(ws, order.read_scope) as stage:
        assert list(stage.staging_before) == ['a/readme']
        (stage.root / 'a/readme').unlink()
        with pytest.raises(PolicyViolationError, match='删除'):
            PromotionGate.promote(stage.root, stage.staging_before, ws, base, order, spec, order.phase)
    policy.revoke(order, 'cancelled')
    with pytest.raises(PolicyViolationError):
        tool('write_file', relative_path='a/readme', content='no')
    assert ws.capture_file_hashes() == base


def test_sandbox_checks_filtered_copy_only_and_limits_logs(issued, tmp_path):
    ws, policy, order, _, role = issued
    def check(command):
        return ws.run_command(command, project_id='p', work_order=order, role=role, policy=policy)
    with pytest.raises(ApprovalRequiredError):
        check('test ! -e .pm-agent')
    result = check('test -f a/readme && test ! -e b/readme')
    assert result.sandboxed and result.exit_code == 0 and result.attempt_id == order.attempt_id
    assert result.snapshot_hash == ws.compute_snapshot()
    assert check('head -c 100000 /dev/zero').stdout_excerpt == '\0' * 8192
    with pytest.raises(CandidateChangedError):
        check('echo changed > a/readme')
    assert ws.read_file('a/readme') == 'same line'
    outside = tmp_path / 'undelegated'
    outside.write_text('unchanged')
    assert check(f'cat "{outside}"').exit_code != 0
    assert check(f'echo no > "{outside}"').exit_code != 0
    assert outside.read_text() == 'unchanged'


def test_approval_consumed_only_once(issued):
    _, policy, order, _, role = issued
    params = dict(project_id='p', work_order=order, role=role, tool_name='run_command', operation='printenv',
                  target_environment='isolated', artifact_version=order.base_snapshot)
    with pytest.raises(ApprovalRequiredError) as error:
        policy.check_operation(**params)
    req = error.value.approval_request
    decision = m.ApprovalDecision(approval_id=req.approval_id, approver='test', approved=True,
                                  operation=req.operation, artifact_version=req.artifact_version)
    policy.check_operation(**params, approvals=[decision], approval_requests=[req])
    with pytest.raises(PolicyViolationError, match='重复'):
        policy.check_operation(**params, approvals=[decision], approval_requests=[req])


def test_named_approvers_are_verified_before_approval_and_have_limited_authority(tmp_path, monkeypatch):
    root, config = tmp_path / 'workspace', tmp_path / 'approvers.json'
    root.mkdir()
    monkeypatch.setenv('PM_APPROVERS_FILE', str(config))
    secret = 'disposable-test-proof'
    principal = dict(name='on-call', token_sha256=hashlib.sha256(secret.encode()).hexdigest(),
                     projects=['release'], environments=['production'], workspaces=[str(root / '.pm-agent/demos/release')])
    config.write_text(json.dumps([principal]))
    with TestClient(server.create_app(root, auth_token='login')) as client:
        client.headers.update({'x-pm-token': 'login'})
        detail = client.post('/api/projects', json=dict(project_id='release', demo_scenario='devops', sync=True)).json()
        pending, = detail['view']['pending_approvals']
        assert pending['requires_principal']
        url = '/api/projects/release/approvals/' + pending['approval_id']
        body = dict(approved=True, approver='pretend', sync=True)
        assert client.post(url, json=body).status_code == 403
        client.headers.update({'x-pm-approval-token': secret})
        if os.name == 'posix':
            config.chmod(0o620)
            assert client.post(url, json=body).status_code == 403
            config.chmod(0o600)
            alias = tmp_path / 'pass-through'
            alias.symlink_to(config)
            monkeypatch.setenv('PM_APPROVERS_FILE', str(alias))
            assert client.post(url, json=body).status_code == 403
            alias.unlink()
            alias.hardlink_to(config)
            monkeypatch.setenv('PM_APPROVERS_FILE', str(config))
            assert client.post(url, json=body).status_code == 403
            alias.unlink()
            assert client.get('/api/projects/release').json()['view']['pending_approvals'] == [pending]
        for key in ['projects', 'environments', 'workspaces']:
            config.write_text(json.dumps([{**principal, key: ['unrelated']}]))
            assert client.post(url, json=body).status_code == 403
        monkeypatch.delenv('PM_APPROVERS_FILE')
        assert client.post(url, json=body).status_code == 403
        monkeypatch.setenv('PM_APPROVERS_FILE', str(config))
        config.write_text(json.dumps([principal]))
        response = client.post(url, json=body)
        response.raise_for_status()
        assert secret not in response.text and 'pretend' not in response.text
        data = response.json()
        assert data['approval_decisions'][0]['approver'] == 'on-call'
        grants = [g for g in data['grants'] if g['order_id'] == pending['work_order_id']]
        assert len(grants) == 2 and len({g['attempt_id'] for g in grants}) == 2
        assert all(g['revoked_at'] and not g['network_enabled'] and not g['write_scope'] for g in grants)


def test_grant_history_survives_a_crash_and_cannot_be_reopened(issued):
    from pm_orchestrator.interfaces import OrchestratorError
    from pm_orchestrator.state import StateStore

    ws, _, order, old, _ = issued
    with StateStore(':memory:') as store:
        store.create_project('p', 'scope', ws.compute_snapshot())
        store.save_grant(old)
        policy = PolicyEngine()
        new = policy.issue(order)
        store.save_grant(new)
        stale, active = store.list_grants('p')
        assert stale.revoked_at == new.issued_at and stale.reason == 'superseded'
        assert active == new
        with pytest.raises(OrchestratorError):
            store.save_grant(old)
        with pytest.raises(OrchestratorError):
            store.save_grant(new.model_copy(update={'write_scope': ['.']}))
        store.save_grant(policy.revoke(order, 'done'))
        assert all(g.revoked_at for g in store.list_grants('p'))


def test_local_agent_without_a_file_read_grant_has_no_raw_files(issued, monkeypatch):
    from pm_orchestrator.harnesses import CodexHarnessRunner

    ws, policy, order, _, role = issued
    policy.revoke(order, 'reassign')
    order.allowed_tools = ['list_files']
    policy.issue(order)
    runner = CodexHarnessRunner(policy, ws)
    spec = m.UnifiedSpec(project_id='p', version=1, status='locked', summary='scope',
        clauses=[dict(clause_id='c', title='scope', details='scope', owner_instance_id='editor')],
        acceptance_criteria=[dict(id='A', description='test', verifiable_by='editor')])

    def invoke(root, messages, schema, writable):
        assert not writable and not list(root.rglob('*'))
        assert json.loads(messages[1]['content'])['visible_files'] == ['a/readme']
        return schema(summary='listed')

    monkeypatch.setattr(runner, '_invoke', invoke)
    runner.run_member_execution(spec=spec, work_order=order, role=role)


def test_edit_only_does_not_grant_creation(issued):
    ws, policy, order, _, _ = issued
    policy.revoke(order, 'reassign')
    order.allowed_tools = ['edit_file', 'read_file']
    policy.issue(order)
    with StagingWorkspace(ws, order.read_scope) as stage:
        (stage.root / 'a/new').write_text('new')
        with pytest.raises(PolicyViolationError, match='未授权'):
            PromotionGate.promote(stage.root, stage.staging_before, ws, ws.capture_file_hashes(),
                                  order, SimpleNamespace(shared_file_owners={}), order.phase)
    assert 'a/new' not in ws.list_files()


@pytest.mark.parametrize('rights,expected', [({}, True), ({'allowed_commands': []}, False),
    ({'allowed_tools': ['read_file']}, False), ({'allowed_environments': ['staging']}, False),
    ({'read_scope': ['src']}, False)])
def test_host_regression_cannot_expand_a_qa_grant(tmp_path, monkeypatch, rights, expected):
    from pm_orchestrator.harnesses import CodexHarnessRunner

    ws, policy = WorkspaceManager(tmp_path), PolicyEngine()
    monkeypatch.setenv('PATH', str(Path(sys.executable).parent), prepend=os.pathsep)
    ws.write_file('tests/test_app.py', 'def test_app(): assert True', write_scope=['tests'])
    command = 'python -m pytest -q -rs'
    order = m.WorkOrder(project_id='p', order_id='q', instance_id='reader', role_id='qa', phase='verification',
        title='review', goal='qa', allowed_tools=['read_file', 'run_command'], criteria_ids=['a'], spec_version=1,
        base_snapshot=ws.compute_snapshot(), status='in_progress').model_copy(update=rights)
    grant = policy.issue(order)
    runner = CodexHarnessRunner(policy, ws)
    spec = m.UnifiedSpec(project_id='p', version=1, status='locked', summary='scope',
        preservation_contract={'baseline_checks': [command], 'regression_checks': [command]},
        clauses=[dict(clause_id='c', title='scope', details='scope', owner_instance_id='reader')],
        acceptance_criteria=[dict(id='a', description='test', verifiable_by='qa')])
    monkeypatch.setattr(runner, '_invoke', lambda root, messages, schema, writable:
                        schema(summary='done', verification_passed=True, criteria_claimed=['a']))
    delivery, evidence = runner.run_member_execution(spec=spec, work_order=order, role=RoleRegistry.load_default().get('qa'))
    assert bool(delivery.self_check_commands) == expected
    if expected:
        receipt, = delivery.self_check_commands
        assert receipt.command == command and receipt.attempt_id == grant.attempt_id
        assert evidence[0].passed and receipt.sandboxed and receipt.exit_code == 0


def _qa_pair(ws, policy, contract, permissions=None):
    from pm_orchestrator.harnesses import AntigravityHarnessRunner

    order = m.WorkOrder(project_id='p', order_id='q', instance_id='reviewer', role_id='qa', phase='verification',
        title='verify', goal='test', allowed_tools=['run_command', 'read_file'], criteria_ids=['A'], spec_version=1,
        base_snapshot=ws.compute_snapshot(), status='in_progress').model_copy(update=permissions or {})
    grant = policy.issue(order)
    spec = m.UnifiedSpec(project_id='p', version=1, status='locked', summary='verify', preservation_contract=contract,
        clauses=[{'clause_id': 'c', 'title': 'scope', 'details': 'scope', 'owner_instance_id': 'reviewer'}],
        acceptance_criteria=[{'id': 'A', 'description': 'test', 'verifiable_by': 'qa'}])
    options = {'spec': spec, 'work_order': order, 'role': RoleRegistry.load_default().get('qa')}
    return AntigravityHarnessRunner(policy, ws), grant, options


@pytest.mark.parametrize('permissions,expected', [({}, 2), ({'allowed_commands': ['python -m pytest -q tests/test_one.py']}, 1),
    ({'read_scope': ['tests']}, 0), ({'allowed_environments': []}, 0), ({'allowed_commands': []}, 0),
    ({'allowed_tools': ['read_file']}, 0), ({'answer_for': 'someone'}, 0)])
def test_host_pairs_only_signed_isolated_pytest_files_before_qa(tmp_path, monkeypatch, permissions, expected):
    ws, policy = WorkspaceManager(tmp_path), PolicyEngine()
    monkeypatch.setenv('PATH', str(Path(sys.executable).parent), prepend=os.pathsep)
    checks = ['python -m pytest -q tests/test_one.py', 'python -m pytest -q tests/unit/test_two.py']
    for name, passes in [('test_one', True), ('unit/test_two', False), ('test_extra', False)]:
        ws.write_file(f'tests/{name}.py', f'def test_value(): assert {passes}', write_scope=['tests'])
    unsafe = ['python -m pytest -q tests/test_one.py && echo noop', 'python -m pytest -q tests/../test_one.py',
              'python -m pytest -q tests/missing.py', 'pytest -k name', 'echo hi']
    runner, grant, options = _qa_pair(ws, policy, {
        'baseline_checks': checks + unsafe,
        'regression_checks': [*checks, *checks, *unsafe, 'python -m pytest -q tests/test_extra.py']}, permissions)

    def inspect(root, messages, schema, writable):
        records = json.loads(messages[1]['content'])['host_regression'] or []
        assert [c['command'] for c in records] == checks[:expected]
        assert [c['exit_code'] for c in records] == [0, 1][:expected]
        assert all(c['attempt_id'] == grant.attempt_id and c['snapshot_hash'] == grant.issued_snapshot
                   and c['sandboxed'] for c in records)
        return schema(summary='checked', verification_passed=True, criteria_claimed=['A'],
                      proposed_verification_commands=checks[:1] if expected else [])

    monkeypatch.setattr(runner, '_invoke', inspect)
    delivery, evidence = runner.run_member_execution(**options)
    assert [c.command for c in delivery.self_check_commands] == checks[:expected]
    if expected:
        assert evidence[0].passed is (expected == 1)
        assert evidence[0].commands == delivery.self_check_commands


@pytest.mark.parametrize('failure', ['timeout', 'drift', 'denied'])
def test_qa_cannot_certify_a_missing_regression_or_retry_a_denial(tmp_path, monkeypatch, failure):
    from pm_orchestrator.interfaces import CommandExecutionError

    ws, policy = WorkspaceManager(tmp_path), PolicyEngine()
    commands = ['python -m pytest -q tests/test_one.py', 'python -m pytest -q tests/test_two.py']
    for command in commands:
        ws.write_file(command.split()[-1], 'def test_ok(): pass', write_scope=['tests'])
    runner, grant, options = _qa_pair(ws, policy, {'baseline_checks': commands, 'regression_checks': commands})
    seen = []

    def run(command, **options):
        seen.append(command)
        assert options['timeout_seconds'] is None
        if command == commands[0]:
            if failure == 'denied':
                raise PolicyViolationError('denied')
            if failure == 'drift':
                (tmp_path / 'other.txt').write_text('changed')
            raise CommandExecutionError('timed out')
        return m.CommandExecutionRecord(command=command, attempt_id=grant.attempt_id, sandboxed=True,
                                        snapshot_hash=grant.issued_snapshot, exit_code=0)

    def inspect(root, messages, schema, writable):
        assert failure == 'timeout' and not writable
        context = json.loads(messages[1]['content'])
        assert context['host_regression_errors'] == {commands[0]: 'timed out'}
        assert [c['command'] for c in context['host_regression']] == commands[1:]
        return schema(summary='checked', verification_passed=True, criteria_claimed=['A'],
                      proposed_verification_commands=commands)

    monkeypatch.setattr(ws, 'run_command', run)
    monkeypatch.setattr(runner, '_invoke', inspect)
    if failure != 'timeout':
        with pytest.raises(CandidateChangedError if failure == 'drift' else PolicyViolationError):
            runner.run_member_execution(**options)
        assert seen == commands[:1]
        return
    delivery, evidence = runner.run_member_execution(**options)
    assert seen == commands and 'timed out' in delivery.unresolved_issues[0]
    assert not evidence[0].passed and [c.command for c in evidence[0].commands] == commands[1:]


@pytest.mark.parametrize('limits,commands', [({}, True), ({'read_only': True}, False),
    ({'allowed_commands': []}, False), ({'allowed_tools': ['read_file']}, False),
    ({'allowed_environments': ['production']}, False), ({'allowed_environments': []}, False)])
def test_temporary_qa_may_only_run_independent_isolated_checks(tmp_path, limits, commands):
    from pm_orchestrator.orchestrator import create_orchestrator
    from pm_orchestrator.rework import READ_ONLY_TOOLS

    pm = create_orchestrator(tmp_path, harness_config=m.ProjectHarnessConfig(default_backend='codex'))
    with pm.store:
        pm.store.create_project('p', 'edit', pm.workspace.compute_snapshot())
        spec = m.UnifiedSpec(project_id='p', version=1, status='locked', summary='edit',
            clauses=[dict(clause_id='c', owner_instance_id='dev', title='edit', details='edit')],
            acceptance_criteria=[dict(id='A', description='verify', verifiable_by='qa')])
        member = m.RoleAssignment(instance_id='qa@support', role_id='qa', rationale='help', **limits)
        order = pm._order(spec, member, 'verify', ['A'], m.Phase.VERIFICATION, [], temporary=True)
        assert not order.write_scope and ('run_command' in order.allowed_tools) is commands
        assert set(order.allowed_tools) <= READ_ONLY_TOOLS | {'run_command'}
        if commands:
            assert order.allowed_environments == ['isolated']
        answer = pm._order(spec, member, 'reply', ['A'], m.Phase.VERIFICATION, [],
                           answer_for=order.order_id, temporary=True)
        assert not answer.write_scope and set(answer.allowed_tools) <= READ_ONLY_TOOLS
    pm.runner.close()


def test_restricted_verifier_does_not_receive_workspace_wide_baseline_output(tmp_path):
    from pm_orchestrator.orchestrator import create_orchestrator

    pm = create_orchestrator(tmp_path, harness_config=m.ProjectHarnessConfig(default_backend='codex'))
    with pm.store:
        snapshot = pm.workspace.compute_snapshot()
        pm.store.create_project('p', 'edit', snapshot)
        spec = m.UnifiedSpec(project_id='p', version=1, status='locked', summary='edit',
            clauses=[dict(clause_id='c', owner_instance_id='dev', title='edit', details='edit')],
            acceptance_criteria=[dict(id='A', description='verify', verifiable_by='qa')],
            preservation_contract={'baseline_checks': ['pytest']})
        run = m.BaselineRun(run_id='baseline', project_id='p', snapshot_hash=snapshot, passed=False,
                commands=[dict(command='pytest', exit_code=1, stdout_excerpt='other-module-content')],
                summary='other-module-content')
        pm.store.save_baseline_run(run)
        for limits in ({'read_scope': ['src/a']}, {'allowed_tools': ['list_files']}):
            member = m.RoleAssignment(instance_id='qa', role_id='qa', rationale='help', **limits)
            order = pm._order(spec, member, 'verify', ['A'], m.Phase.VERIFICATION, [])
            context = pm._baseline_context(spec, pm.runner.run_member_execution, order)['latest_baseline']
            assert context.run_id == run.run_id and not context.passed and 'other-module-content' not in str(context)
        assert pm._baseline_context(spec, pm.runner.run_pm_review)['latest_baseline'] == run
    pm.runner.close()


@pytest.mark.parametrize('limits', [{'read_scope': ['tests']}, {'allowed_tools': ['edit_file']},
                                    {'allowed_commands': []}, {'allowed_environments': ['isolated']}])
def test_automatic_test_assignment_never_merges_different_task_grants(limits):
    from pm_orchestrator.conversation import _prepare_team
    from pm_orchestrator.features import FeatureSettings

    flags = FeatureSettings()
    registry = RoleRegistry.load_default(disabled_roles=flags.disabled_roles)
    brief = m.RequirementBrief(project_id='p', user_request='edit', summary='edit',
        acceptance_criteria=[dict(id='A', description='test', verifiable_by='tester')], selected_members=[
            dict(instance_id='dev', role_id='implementer', write_scope=['src'], rationale='edit'),
            dict(instance_id='tester', role_id='implementer', write_scope=['tests'], rationale='test', **limits)])
    original = brief.model_copy(deep=True)
    assert _prepare_team(registry, brief, flags) and brief == original


@pytest.mark.parametrize('outcome', ['valid', 'invalid', 'new_command', 'operation', 'denied', 'timeout', 'changed', 'staging',
                                     'failed_check', 'revoked', 'failed_budget', 'rate_limit', 'writable'])
def test_only_a_completed_invalid_readonly_qa_report_can_be_reissued(tmp_path, monkeypatch, outcome):
    from pm_orchestrator import harnesses as h
    from pm_orchestrator.interfaces import InvalidQAReport, OrchestratorError

    ws, policy = WorkspaceManager(tmp_path), PolicyEngine()
    ws.write_file('tests/test_sample.py', 'def test_sample(): pass', write_scope=['tests'])
    command = 'python -m pytest -q tests/test_sample.py'
    permissions = {'allowed_environments': ['isolated']}
    if outcome == 'writable':
        permissions.update(write_scope=['tests'], allowed_tools=['read_file', 'edit_file', 'run_command'])
    runner, grant, opts = _qa_pair(ws, policy, {'baseline_checks': [command], 'regression_checks': [command]}, permissions)
    order = opts['work_order']
    calls, checks, events = [], [], []
    runner.event_sink = lambda kind, actor, payload: events.append((kind, payload))
    clock = SimpleNamespace(monotonic=lambda: 1000)
    if outcome == 'failed_budget':
        monkeypatch.setattr(h, 'time', clock)

    def run(cmd, **kw):
        assert cmd == command
        checks.append(cmd)
        return m.CommandExecutionRecord(command=cmd, attempt_id=grant.attempt_id, sandboxed=True,
            snapshot_hash=grant.issued_snapshot, exit_code=1 if outcome == 'failed_check' else 0,
            stdout_excerpt='private command output')

    def primary(backend, binary, env, cwd, writable, model, prompt, schema, deadline, limit, activity, **kwargs):
        assert writable == (outcome == 'writable')
        assert 'private reply' not in prompt and 'unknown_input' not in prompt
        deadline.submitted = True
        calls.append(deadline)
        if len(calls) == 1:
            assert {'requested_operations', 'proposed_verification_commands'} <= schema['properties'].keys()
            if outcome == 'denied':
                raise PolicyViolationError('denied')
            if outcome == 'rate_limit':
                raise h.HarnessRateLimit()
            if outcome == 'timeout':
                raise h.HarnessTimeout(backend, 'idle', True)
            if outcome == 'changed':
                (tmp_path / 'change').write_text('modified')
            if outcome == 'staging':
                (cwd / 'new.txt').write_text('changed')
            if outcome == 'revoked':
                policy.revoke(order, 'cancelled')
            if outcome == 'failed_budget':
                clock.monotonic = lambda: 1001 + runner.total_timeout_seconds
            return json.dumps({'summary': 'private reply', 'unknown_input': 1, 'test_cases': [{}]})
        assert 'test_cases.string_type' in prompt
        assert 'private command output' in prompt
        assert 'run_command' not in json.loads(prompt.splitlines()[-1])['effective_tools']
        assert not {'requested_operations', 'proposed_verification_commands'}.intersection(schema['properties'])
        assert '_RequestedOperation' not in schema['$defs']
        assert set(schema['required']) == schema['properties'].keys()
        assert deadline.total_seconds <= calls[0].total_seconds
        if outcome == 'invalid':
            return '{invalid private reply'
        if outcome == 'operation':
            return json.dumps({'summary': 'private reply', 'verification_passed': True, 'criteria_claimed': ['A'],
                'requested_operations': [{'tool_name': 'run_command', 'target_environment': 'isolated',
                    'operation': command, 'diff_summary': 'request', 'impact': 'check', 'rollback_plan': 'discard'}]})
        return json.dumps({'summary': 'ok', 'verification_passed': True, 'criteria_claimed': ['A'],
            'proposed_verification_commands': ['echo unauthorized' if outcome == 'new_command' else command]})

    monkeypatch.setattr(ws, 'run_command', run)
    monkeypatch.setattr(h, '_binary', lambda backend: '/offline')
    monkeypatch.setattr(h, 'run_primary', primary)
    errors = {'invalid': InvalidQAReport, 'denied': PolicyViolationError, 'new_command': PolicyViolationError,
              'operation': PolicyViolationError,
              'timeout': h.HarnessTimeout, 'rate_limit': h.HarnessRateLimit, 'changed': CandidateChangedError,
              'staging': PolicyViolationError, 'revoked': PolicyViolationError, 'writable': OrchestratorError,
              'failed_budget': h.HarnessTimeout}
    if outcome in errors:
        with pytest.raises(errors[outcome]) as error:
            runner.run_member_execution(**opts)
        assert 'private reply' not in str(error.value)
        if outcome in {'new_command', 'operation'}:
            assert isinstance(error.value, InvalidQAReport) and error.value.diagnostic == 'operation_requested'
    else:
        delivery, evidence = runner.run_member_execution(**opts)
        assert len(evidence) == 1 and len(delivery.self_check_commands) == 1
        assert evidence[0].passed is (outcome == 'valid')
    retried = outcome in {'valid', 'invalid', 'new_command', 'operation', 'failed_check'}
    assert len(calls) == (2 if retried else 1)
    assert 'private reply' not in str(events) and 'private command output' not in str(events)
    if outcome != 'writable':
        assert checks == [command]
        assert events[0] == ('qa.regression', {
            'order_id': order.order_id, 'attempt_id': grant.attempt_id, 'snapshot': grant.issued_snapshot,
            'unavailable': [], 'checks': [{'command': command, 'sandboxed': True, 'verification_eligible': True,
                                          'exit_code': int(outcome == 'failed_check')}],
        })
    if retried:
        assert len([e for e in events if e[0] == 'qa.report_retry']) == 1
        assert events[-1][1]['diagnostic'] == 'test_cases.string_type'
    assert not (tmp_path / 'new.txt').exists()
