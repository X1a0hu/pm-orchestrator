"""Contract tests for the policy, persistence and workspace boundaries."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys

import pytest

from pm_orchestrator import models as m
from pm_orchestrator.interfaces import ApprovalRequiredError, OrchestratorError, PolicyViolationError
from pm_orchestrator.policy import PolicyEngine, ProjectPolicyConfig
from pm_orchestrator.registry import RoleRegistry
from pm_orchestrator.state import StateStore
from pm_orchestrator.workspace import WorkspaceManager


@pytest.fixture
def role():
    return RoleRegistry.load_default().get('devops')


@pytest.fixture
def order():
    return m.WorkOrder(project_id='p', order_id='build', instance_id='build-1', role_id='devops', title='Build',
                       goal='Build candidate', base_snapshot='base', spec_version=1, write_scope=['deploy/**'])


def operation_args(order, role, **overrides):
    return dict(project_id='p', work_order=order, role=role, tool_name='run_command', operation='kubectl apply -f app.yaml',
                target_environment='isolated', artifact_version='v1') | overrides


def request_for(policy, args):
    with pytest.raises(ApprovalRequiredError) as caught:
        policy.check_operation(**args)
    return caught.value.approval_request


def decision_for(request, approved=True):
    return m.ApprovalDecision(approval_id=request.approval_id, approved=approved, approver='operator',
                              operation=request.operation, artifact_version=request.artifact_version)


@pytest.mark.parametrize('phase', [m.Phase.INTAKE, m.Phase.PLANNING, m.Phase.REVIEW])
def test_read_only_even_with_hostile_plugin_and_permissive_configuration(role, order, phase):
    tools = ['write_file', 'run_command', 'deploy_release', 'read_file', 'plugin_escape']
    role.phases = [phase]
    role.requested_tools_by_phase = {phase: tools}
    policy = PolicyEngine(ProjectPolicyConfig(allowed_tools_by_phase={phase: tools},
                                              allowed_tools_by_environment={'isolated': tools}))
    assert policy.resolve_effective_tools(role, phase, order) == ['read_file']
    with pytest.raises(PolicyViolationError):
        policy.check_operation(**operation_args(order, role), phase=phase)
    with pytest.raises(PolicyViolationError):
        policy.check_operation(**operation_args(order, role, tool_name='write_file'))


def test_intersection_of_plugin_order_phase_environment(role, order):
    config = ProjectPolicyConfig(allowed_tools_by_environment={'isolated': ['read_file', 'run_command']})
    policy = PolicyEngine(config)
    order.allowed_tools = ['write_file', 'run_command']
    assert policy.resolve_effective_tools(role, m.Phase.EXECUTION, order) == ['run_command']
    assert policy.resolve_effective_tools(role, m.Phase.EXECUTION, order, 'unlisted') == []
    order.allowed_tools = ['read_file']
    with pytest.raises(PolicyViolationError):
        policy.check_operation(**operation_args(order, role))
    with pytest.raises(PolicyViolationError):
        policy.check_operation(**operation_args(order, role, project_id='another-project', tool_name='read_file'))


@pytest.mark.parametrize('operation', ['kubectl apply -f test.yaml', 'terraform apply plan', 'helm upgrade my-app',
                                      'aws sts get-caller-identity', 'gcloud auth list', 'az account show', 'printenv',
                                      'env', 'DROP TABLE fixture', 'rm -rf fixture', './deploy.sh', 'echo %PROD_VALUE%',
                                      'echo $API_SECRET'])
def test_risky_shell_requires_exact_approval(role, order, operation):
    policy = PolicyEngine()
    args = operation_args(order, role, operation=operation)
    request = request_for(policy, args)
    assert request.operation == operation and request.target_environment == 'isolated'
    assert request_for(policy, args | {'approval_requests': [request]}) == request
    policy.check_operation(**args, approvals=[decision_for(request)], approval_requests=[request])


@pytest.mark.parametrize(('tool', 'env', 'operation'), [('deploy_release', 'isolated', 'publish v1'),
                                                       ('deploy_release', 'production', 'publish v1'),
                                                       ('run_command', 'prod', 'echo ready')])
def test_release_and_production_gate(role, order, tool, env, operation):
    policy = PolicyEngine(ProjectPolicyConfig(allow_production_deploy=True))
    args = operation_args(order, role, tool_name=tool, target_environment=env, operation=operation)
    request = request_for(policy, args)
    approved = decision_for(request)
    policy.check_operation(**args, approvals=[approved], approval_requests=[request])
    for update in [{'approved': False}, {'approval_id': 'wrong'}, {'operation': 'different'}, {'artifact_version': 'v2'}]:
        assert not policy.validate_approval(request, approved.model_copy(update=update))
    for update in [{'target_environment': 'elsewhere'}, {'work_order_id': 'unrelated'}, {'project_id': 'other'},
                   {'status': m.ApprovalStatus.REJECTED}, {'expires_at': 'invalid'},
                   {'expires_at': (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()}]:
        request_for(policy, args | {'approvals': [approved], 'approval_requests': [request.model_copy(update=update)]})
    request_for(policy, args | {'artifact_version': 'v2', 'approvals': [approved], 'approval_requests': [request]})
    assert not policy.validate_approval(request, approved, now=datetime.fromisoformat(request.expires_at))


def test_second_pass_routing():
    finding = PolicyEngine().audit_diff_for_routing(
        changed_files=[r'frontend\types.ts', 'backend/auth.py', 'deploy/Dockerfile', 'api/v1.md', 'backend/shared.py'],
        write_scope=['backend', 'frontend/**'], shared_file_owners={'backend/shared.py': 'someone-else', 'backend/auth.py': 'me'},
        instance_id='me', contract_paths=['api/v1.md'])
    assert finding.triggered_roles == ['devops', 'qa', 'security']
    assert finding.out_of_scope_files == ['api/v1.md', 'deploy/Dockerfile']
    assert finding.touched_shared_files == ['backend/shared.py']
    assert finding.touched_contract_files == ['api/v1.md', 'frontend/types.ts']
    for files, expected in [(['frontend/a', 'backend/b'], ['qa']), (['migrations/001.sql'], ['qa']), (['docs/x'], [])]:
        routing = PolicyEngine().audit_diff_for_routing(changed_files=files, write_scope=['**'], shared_file_owners={}, instance_id='me')
        assert routing.triggered_roles == expected


def test_shell_cannot_reuse_release_tool_approval(role, order):
    policy = PolicyEngine()
    args = operation_args(order, role, tool_name='deploy_release', target_environment='production', operation='deploy')
    request = request_for(policy, args)
    shell_request = request_for(policy, args | {'tool_name': 'run_command', 'approval_requests': [request],
                                               'approvals': [decision_for(request)]})
    assert shell_request.approval_id != request.approval_id


def test_workspace_hashes_and_scope(tmp_path):
    ws = WorkspaceManager(tmp_path / 'files')
    root = Path(ws.root_path)
    for name in ['.git', 'x/.pm-agent', 'x/.venv', '__pycache__', '.pytest_cache', 'x/node_modules']:
        folder = root / name
        folder.mkdir(parents=True)
        (folder / 'ignored').write_bytes(b'x')
    assert ws.list_files() == []
    for path, rule in [(r'frontend\nested\file.ts', 'frontend/**'), ('Dockerfile', 'Dockerfile'),
                       ('deploy/app/k8s.yaml', 'deploy'), ('config.yml', '*.yml')]:
        assert ws.write_file(path, 'abc', write_scope=[rule]) == path.replace('\\', '/')
    baseline = ws.capture_file_hashes()
    assert set(baseline.values()) == {hashlib.sha256(b'abc').hexdigest()}
    assert ws.list_files('**/*.yml') == ['config.yml']
    snapshot = ws.compute_snapshot()
    (root / 'x/.pm-agent/ignored').write_bytes(b'changed')
    assert ws.compute_snapshot() == snapshot
    (root / 'Dockerfile').unlink()
    ws.write_file('deploy/app/k8s.yaml', 'new', write_scope=['deploy/**'])
    ws.write_file('README', 'new', write_scope=['README'])
    assert ws.diff_since_snapshot(baseline) == ['Dockerfile', 'README', 'deploy/app/k8s.yaml']
    assert ws.compute_snapshot() != snapshot
    for path, scope in [('backend/file.ts', 'frontend/**'), ('src/nested/file.ts', 'src/*.ts'), ('deploy-old/x', 'deploy')]:
        with pytest.raises(PolicyViolationError):
            ws.write_file(path, 'x', write_scope=[scope])
    for actor in ['other', None]:
        with pytest.raises(PolicyViolationError):
            ws.write_file('frontend/nested/file.ts', 'x', write_scope=['**'],
                          shared_file_owners={r'frontend\nested\file.ts': 'owner'}, instance_id=actor)
    assert ws.read_file('frontend/nested/file.ts') == 'abc'


@pytest.mark.parametrize('path', ['../outside', 'x/../escape', '/outside', r'\outside', r'C:\outside',
                                  r'\\host\share\x', 'C:relative', 'name:stream', '.git/config', '.pm-agent/state.db'])
def test_workspace_rejects_unsafe_paths(tmp_path, path):
    ws = WorkspaceManager(tmp_path)
    with pytest.raises(PolicyViolationError):
        ws.write_file(path, 'x', write_scope=['**'])
    with pytest.raises(PolicyViolationError):
        ws.read_file(path)


def test_link_target_protected(tmp_path):
    ws = WorkspaceManager(tmp_path / 'root')
    outside = tmp_path / 'outside'
    outside.write_bytes(b'original')
    alias = Path(ws.root_path) / 'alias'
    os.link(outside, alias)
    with pytest.raises(PolicyViolationError):
        ws.write_file('alias', 'changed', write_scope=['alias'])
    assert outside.read_bytes() == b'original'


def test_incomplete_write_preserves_previous_contents(tmp_path):
    ws = WorkspaceManager(tmp_path)
    ws.write_file('code.py', 'original', write_scope=['.'])
    with pytest.raises(UnicodeEncodeError):
        ws.write_file('code.py', '\ud800', write_scope=['.'])
    assert ws.read_file('code.py') == 'original'
    assert ws.list_files() == ['code.py']


def test_guard_and_child_process_environment(tmp_path, monkeypatch, role, order):
    ws = WorkspaceManager(tmp_path)
    policy = PolicyEngine()
    args = dict(project_id='p', role=role, work_order=order, policy=policy)
    with pytest.raises(ApprovalRequiredError):
        ws.run_command('printenv > marker', **args)
    assert not (tmp_path / 'marker').exists()
    order.allowed_tools = ['read_file']
    with pytest.raises(PolicyViolationError):
        ws.run_command('echo ready > marker', **args)
    assert not (tmp_path / 'marker').exists()
    order.allowed_tools = ['run_command']
    keys = ['PROD_X', 'AWS_ACCESS_KEY_ID', 'AZURE_X', 'GCP_X', 'GOOGLE_APPLICATION_CREDENTIALS', 'KUBECONFIG',
            'GITHUB_TOKEN', 'OPENAI_API_KEY', 'MY_SECRET', 'ANOTHER_PASSWORD', 'MY_TOKEN_VALUE', 'UNRELATED_SETTING']
    for key in keys:
        monkeypatch.setenv(key, 'test-only-value')
    script = 'import os,json\nprint(json.dumps([os.getcwd(), list(os.environ)]))\n'
    ws.write_file('child.py', script, write_scope=['child.py'])
    result = ws.run_command(f'"{sys.executable}" child.py', **args)
    assert result.exit_code == 0, result.stderr_excerpt
    cwd, child_keys = json.loads(result.stdout_excerpt)
    assert Path(cwd) != tmp_path and not Path(cwd).exists() and 'PATH' in child_keys
    assert set(keys).isdisjoint(child_keys)


def evidence(key, snapshot='old', criteria=('a',), project='p'):
    return m.VerificationEvidence(evidence_id=key, project_id=project, produced_by='tester', role_id='qa',
                                  snapshot_hash=snapshot, artifact_version=snapshot, criteria_ids=list(criteria), passed=True, summary='ok')


def test_selective_evidence_invalidation_survives_reopening(tmp_path):
    path = tmp_path / 'nested/state.sqlite'
    with StateStore(path) as store:
        for project in ['p', 'other']:
            store.create_project(project, 'build', 'old')
        for item in [evidence('a'), evidence('ab', criteria=('b', 'a')), evidence('c', criteria=('c',)),
                     evidence('new', snapshot='new'), evidence('a', project='other')]:
            store.save_evidence(item)
        assert store.invalidate_evidence_for_snapshot('p', 'new', []) == 0
        assert store.invalidate_evidence_for_snapshot('p', 'new', ['a']) == 2
        assert store.invalidate_evidence_for_snapshot('p', 'new', ['a']) == 0
        store.save_evidence(evidence('a'))
        assert [e.evidence_id for e in store.list_evidence('p', only_fresh=True, snapshot_hash='old')] == ['c']
        assert store.invalidate_evidence_for_snapshot('p', 'new') == 1
    with StateStore(path) as store:
        assert [e.evidence_id for e in store.list_evidence('p', only_fresh=True)] == ['new']
        assert len(store.list_evidence('other', only_fresh=True)) == 1
        assert all(e.stale for e in store.list_evidence('p', snapshot_hash='old'))


def test_state_models_version_history_and_release_flags(tmp_path, order):
    path = tmp_path / 'store.db'
    criterion = m.AcceptanceCriterion(id='a', description='Check behavior', verifiable_by='test')
    member = m.RoleAssignment(instance_id='build-1', role_id='devops', rationale='Manage deployment')
    brief = m.RequirementBrief(project_id='p', user_request='Build', summary='Build', acceptance_criteria=[criterion], selected_members=[member])
    proposal = m.Proposal(instance_id=member.instance_id, role_id=member.role_id, round_number=1, design_summary='Build locally')
    clause = m.SpecClause(clause_id='c', title='Build', owner_instance_id=member.instance_id, details='Create candidate')
    spec = m.UnifiedSpec(project_id='p', version=1, status=m.SpecStatus.DRAFTING, summary='Build', clauses=[clause], acceptance_criteria=[criterion])
    feedback = m.ClauseFeedback(clause_id='c', decision=m.ReviewDecision.APPROVE, basis_or_conflict='Matches brief')
    review = m.SpecReview(reviewer_instance_id='qa', role_id='qa', spec_version=1, round_number=1, clause_feedbacks=[feedback])
    deliverable = m.Deliverable(order_id=order.order_id, instance_id=order.instance_id, role_id=order.role_id, spec_version=1,
                                base_snapshot='base', result_snapshot='new', summary='Built')
    report = m.ReviewReport(review_id='r', project_id='p', spec_version=1, snapshot_hash='new', verdict=m.AuditVerdict.ACCEPTED,
                            summary='OK', criteria_statuses=[m.CriterionStatus(criterion_id='a', status='verified')], code_accepted=True)
    with StateStore(path) as store:
        with pytest.raises(OrchestratorError):
            store.save_brief(brief)
        store.create_project('p', 'Build', 'base')
        store.save_brief(brief)
        store.save_proposal('p', proposal)
        store.save_spec(spec)
        store.save_spec_review('p', review)
        spec2 = spec.model_copy(update={'version': 2, 'status': m.SpecStatus.LOCKED})
        store.save_spec(spec2)
        with pytest.raises(OrchestratorError):
            store.save_spec(spec.model_copy(update={'summary': 'historical change'}))
        store.save_work_order(order)
        store.save_deliverable('p', deliverable)
        store.save_review_report(report)
        store.update_project_status('p', status='accepted', code_accepted=True, current_snapshot='new')
    with StateStore(path) as store:
        assert store.get_brief('p') == brief
        assert store.list_proposals('p', 1) == [proposal] and store.list_proposals('p', 2) == []
        assert store.list_spec_reviews('p', 1) == [review] and store.get_latest_spec('p') == spec2
        assert store.get_work_order(order.order_id) == order
        assert store.list_deliverables('p', order.order_id) == [deliverable]
        view = store.get_project_view('p')
        assert view.work_orders == [order] and view.latest_review == report and view.current_spec_version == 2
        assert view.current_snapshot == 'new' and view.code_accepted and not view.deployed_to_production
        store.update_project_status('p', deployed_to_production=True)
        assert store.get_project_view('p').code_accepted and store.get_project_view('p').deployed_to_production
    with sqlite3.connect(path) as db:
        assert db.execute('PRAGMA journal_mode').fetchone()[0] == 'wal'
        assert db.execute('SELECT version FROM specs ORDER BY version').fetchall() == [(1,), (2,)]


@pytest.mark.parametrize('approved', [True, False])
def test_approval_and_external_operation_journal(tmp_path, order, role, approved):
    policy = PolicyEngine()
    args = operation_args(order, role)
    request = request_for(policy, args)
    decision = decision_for(request, approved)
    path = tmp_path / 'state.db'
    with StateStore(path) as store:
        store.create_project('p', 'Build', 'base')
        store.save_approval_request(request)
        with pytest.raises(OrchestratorError):
            store.save_approval_decision('p', decision.model_copy(update={'artifact_version': 'another'}))
        assert store.get_project_view('p').pending_approvals == [request]
        assert store.list_approval_decisions('p') == []
        store.save_approval_decision('p', decision)
        store.save_approval_decision('p', decision)
        store.save_approval_request(request)
        record = m.ExternalOperationRecord(op_id='op', project_id='p', work_order_id=order.order_id, approval_id=request.approval_id,
                                          operation=request.operation, target_environment='isolated', artifact_version='v1',
                                          status=m.ExternalOpStatus.PENDING_DISPATCH)
        store.save_external_operation(record)
        store.update_external_operation_status('op', m.ExternalOpStatus.DISPATCHED_UNKNOWN, 'job-9')
    with StateStore(path) as store:
        saved = store.list_approval_requests('p')[0]
        assert saved.status == (m.ApprovalStatus.APPROVED if approved else m.ApprovalStatus.REJECTED)
        assert store.list_approval_decisions('p') == [decision] and store.get_project_view('p').pending_approvals == []
        assert policy.validate_approval(saved, decision) == approved
        stored = store.list_external_operations('p')[0]
        assert stored.status == m.ExternalOpStatus.DISPATCHED_UNKNOWN and stored.external_ref == 'job-9'


def test_atomic_per_project_event_sequence(tmp_path):
    path = tmp_path / 'state.db'
    with StateStore(path) as first, StateStore(path) as second:
        for project in ['a', 'b']:
            first.create_project(project, 'Run', 'initial')

        def append(i):
            project = 'a' if i % 2 else 'b'
            store = first if i % 3 else second
            return store.append_event(m.ProjectEvent(project_id=project, event_type='update', actor='test', payload={'i': i}))

        with ThreadPoolExecutor(max_workers=5) as pool:
            assert len(list(pool.map(append, range(30)))) == 30
        for project in ['a', 'b']:
            assert [event.seq for event in first.list_events(project)] == list(range(1, 16))
