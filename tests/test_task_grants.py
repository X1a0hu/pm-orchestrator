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
