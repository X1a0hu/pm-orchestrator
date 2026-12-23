"""Use only a synthetic project, isolated pytest and an in-memory audit history."""

import os
import sys
from pathlib import Path

import pytest

from pm_orchestrator import models as m
from pm_orchestrator.baseline_recheck import recheck_baseline
from pm_orchestrator.cancellation import Stopped
from pm_orchestrator.interfaces import (
    CommandExecutionError,
    OrchestratorError,
    PolicyViolationError,
    WorkspaceChangedError,
)
from pm_orchestrator.orchestrator import PMOrchestrator
from pm_orchestrator.policy import PolicyEngine
from pm_orchestrator.registry import RoleRegistry
from pm_orchestrator.state import StateStore
from pm_orchestrator.workspace import WorkspaceManager

FILES = ['tests/test_first.py', 'tests/unit/test_second.py']
COMMANDS = ['python -m pytest -q ' + path for path in FILES]
MIME = "E       PermissionError: [Errno 13] Permission denied: '/etc/mime.types'"


class Offline:
    def __init__(self, workspace):
        self.workspace = workspace

    def model_bindings(self, order, *args, **kwargs):
        yield m.RoleHarnessBinding(backend='codex', model=order.instance_id)

    def run_member_execution(self, *, work_order, **kwargs):
        if work_order.role_id == 'qa':
            raise OrchestratorError('No QA report')
        for name in work_order.write_scope:
            self.workspace.write_file(name, 'candidate', write_scope=work_order.write_scope)
        return m.Deliverable(order_id=work_order.order_id, role_id=work_order.role_id,
            instance_id=work_order.instance_id, spec_version=1, summary='edited', criteria_claimed=['A'],
            base_snapshot=work_order.base_snapshot, result_snapshot=self.workspace.compute_snapshot()), []


@pytest.fixture
def project(tmp_path, monkeypatch, request):
    monkeypatch.setenv('PATH', str(Path(sys.executable).parent), prepend=os.pathsep)
    root = tmp_path / 'project'
    workspace = WorkspaceManager(root)
    workspace.write_file('value', 'original', write_scope=['value'])
    workspace.write_file(FILES[0], '''from pathlib import Path
import mimetypes

def test_value():
    assert Path('value').read_text() == 'original'
    assert not any(Path(p).exists() for p in ['.env', 'secret.key', 'link', 'alias', '.pm-agent', 'ignored\\name'])
    assert mimetypes.guess_type('test.html')[0] == 'text/html'
    Path('.pytest_cache').mkdir(exist_ok=True)
    Path('.pytest_cache/marker').touch()
''', write_scope=['tests'])
    workspace.write_file(FILES[1], getattr(request, 'param', '''from pathlib import Path

def test_clean_copy():
    assert not Path('.pytest_cache/marker').exists()
    assert Path('value').read_text() == 'original'
'''), write_scope=['tests'])
    (root / '.env').write_text('PRIVATE=example')
    (root / 'secret.key').write_text('private')
    (root / 'link').symlink_to(root / '.env')
    (root / 'alias').hardlink_to(root / 'secret.key')
    (root / 'ignored\name').write_text('unrepresentable')
    plan = m.DraftPlan(revision=1, token='token', snapshot=workspace.compute_snapshot(), content='edit',
                       write_scope=['value', FILES[1]])
    workspace.authorized_scope = plan.write_scope
    members = [m.RoleAssignment(role_id='implementer', instance_id='dev', rationale='editor', write_scope=plan.write_scope,
                                allowed_tools=['read_file', 'edit_file'], deliverable_owner_for=['A']),
               m.RoleAssignment(role_id='qa', instance_id='qa', rationale='verify', review_focus=['A'],
                                allowed_tools=['run_command', 'read_file'], allowed_environments=['isolated'])]
    brief = m.RequirementBrief(project_id='p', summary='test', user_request='update', selected_members=members,
        acceptance_criteria=[{'id': 'A', 'description': 'update', 'verifiable_by': 'qa'}])
    spec = m.UnifiedSpec(project_id='p', version=1, status='reviewing', summary='update',
        clauses=[{'clause_id': 'S', 'title': 'edit', 'details': 'edit', 'owner_instance_id': 'dev', 'related_criteria_ids': ['A']}],
        acceptance_criteria=brief.acceptance_criteria,
        preservation_contract={'baseline_checks': COMMANDS, 'regression_checks': COMMANDS})

    def legacy(command, **kwargs):
        if command == COMMANDS[0]:
            argv = workspace._sandbox_command([str(root / '.venv/bin/python'), *command.split()[1:]], {})
            raise OrchestratorError(f"Command execution failed: Command '{argv}' timed out after 30 seconds")
        return m.CommandExecutionRecord(command=command, attempt_id=kwargs['work_order'].attempt_id,
            snapshot_hash=plan.snapshot, sandboxed=True, exit_code=1, stdout_excerpt=MIME)

    with StateStore(':memory:') as store:
        pm = PMOrchestrator(RoleRegistry.load_default(), store, PolicyEngine(), workspace, Offline(workspace))
        store.create_project('p', 'edit', plan.snapshot, workspace_path=str(root))
        store.save_workflow('p', m.Workflow(mode='execute', revision=1, plan=plan))
        store.save_brief(brief)
        pm._event('p', 'plan.confirmed', revision=1, scope=plan.write_scope, snapshot=plan.snapshot,
                  lightweight=False, rework_limit=2)
        pm._event('p', 'spec.reviewing', version=1, round=2)
        pm._event('p', 'spec.review_started', 'qa', version=1, round=2, clauses=['S'])
        store.save_spec_review('p', m.SpecReview(reviewer_instance_id='qa', role_id='qa', spec_version=1,
            round_number=2, clause_feedbacks=[{'clause_id': 'S', 'decision': 'approve', 'basis_or_conflict': 'covered'}]))
        pm._event('p', 'spec.feedback', 'qa', version=1, objections=[])
        pm._lock_spec(spec)
        with monkeypatch.context() as old:
            old.setattr(workspace, 'run_command', legacy)
            assert pm._run_baseline(spec)
        pm._create_orders(brief, spec, members)
        writer, qa = pm._active_orders('p')
        assert pm._execute(spec, writer)
        assert not pm._execute(spec, qa)
        store.update_project_status('p', status='blocked')
        workspace.authorized_scope = []
        detail = store.get_project_detail('p')
        assert detail.view.work_orders[-1].blocked_reason == 'No QA report'
        # Old deployments did not record a specification digest yet.
        next(e for e in detail.events if e.event_type == 'baseline.completed').payload.pop('spec_digest')
        yield pm, detail, detail.view.work_orders[-1]


def _context(pm, detail):
    return pm._baseline_context(detail.specs[-1], pm.runner.run_member_execution)['latest_baseline']


def test_restores_original_bytes_and_keeps_the_full_snapshot_and_real_grants(project, monkeypatch):
    pm, detail, qa = project
    root = Path(pm.workspace.root_path)
    before = {p: p.read_bytes() for p in root.rglob('*') if p.is_file()}
    checks = []
    original = pm.policy.check_operation

    def check(**kwargs):
        checks.append((kwargs['operation'], kwargs['artifact_version']))
        return original(**kwargs)

    monkeypatch.setattr(pm.policy, 'check_operation', check)
    recheck_baseline(pm, detail, qa)
    result = pm.store.get_project_detail('p')
    original_run, fresh = result.baseline_runs
    assert original_run == detail.baseline_runs[0] and not original_run.passed and MIME in original_run.commands[0].stdout_excerpt
    assert original_run.run_id != fresh.run_id and fresh.passed, fresh
    assert original_run.snapshot_hash == fresh.snapshot_hash == detail.workflow.plan.snapshot != qa.base_snapshot
    assert result.grants[:-1] == detail.grants and result.view == detail.view and result.deliverables == detail.deliverables
    grant = result.grants[-1]
    assert grant.revoked_at and grant.reason == 'accepted' and grant.order_id == fresh.run_id
    assert grant.issued_snapshot == grant.base_snapshot == fresh.snapshot_hash and grant.allowed_commands == COMMANDS
    assert grant.allowed_tools == ['run_command'] and grant.allowed_environments == ['isolated'] and not grant.write_scope
    assert checks == [(command, fresh.snapshot_hash) for command in COMMANDS]
    assert [r.command for r in fresh.commands] == COMMANDS and all(r.sandboxed and r.verification_eligible and
        r.attempt_id == grant.attempt_id and r.snapshot_hash == fresh.snapshot_hash and not r.exit_code for r in fresh.commands)
    assert not result.evidence and pm.workspace.compute_snapshot() == qa.base_snapshot
    assert {p: p.read_bytes() for p in root.rglob('*') if p.is_file()} == before
    assert _context(pm, detail) == fresh
    event = result.events[-1]
    assert event.event_type == 'baseline.completed' and event.payload['attempt_id'] == grant.attempt_id
    assert event.payload['source_run_id'] == original_run.run_id and event.payload['comparison_available'] is True
    assert event.payload['source_attempt_id'] == detail.grants[0].attempt_id
    assert event.payload['batch_seq'] == result.view.current_batch(result.events)[0].seq
    assert event.payload['writer_attempt_id'] == detail.deliverables[0].attempt_id
    for saved in [detail, result]:
        recheck_baseline(pm, saved, qa)
    assert pm.store.list_events('p') == result.events and pm.store.list_grants('p') == result.grants


@pytest.mark.parametrize('project', ['def test_existing_failure(): assert False'], indirect=True)
def test_genuine_preexisting_test_failure_is_persisted_as_such(project):
    pm, detail, qa = project
    recheck_baseline(pm, detail, qa)
    fresh = _context(pm, detail)
    assert fresh.run_id != detail.baseline_runs[0].run_id and not fresh.passed
    assert [r.exit_code for r in fresh.commands] == [0, 1] and 'AssertionError' in fresh.commands[1].stdout_excerpt
    assert pm.store.list_events('p')[-1].payload['comparison_available'] is True
    assert pm.store.list_grants('p')[-1].reason == 'blocked' and not pm.store.list_evidence('p')


def _skip(pm, detail, qa):
    events = pm.store.list_events('p')
    grants = pm.store.list_grants('p')
    runs = pm.store.list_baseline_runs('p')
    for _ in range(2):
        recheck_baseline(pm, detail, qa)
    assert pm.store.list_grants('p') == grants and pm.store.list_baseline_runs('p') == runs
    event, = pm.store.list_events('p')[len(events):]
    assert event.event_type == 'baseline.recheck_skipped' and event.payload['source_run_id'] == runs[0].run_id
    assert '无法比较' in _context(pm, detail).summary and not _context(pm, detail).commands


@pytest.mark.parametrize('case', ['missing', 'corrupt', 'symlink', 'hardlink'])
def test_blobs_must_be_present_unaliased_and_exact(project, case):
    pm, detail, qa = project
    batch, _ = detail.view.current_batch(detail.events)
    blob = pm.workspace._blob(batch.payload['batch_base_files']['value'])
    blob.unlink()
    if case == 'corrupt':
        blob.write_text('wrong')
    elif case != 'missing':
        alias = blob.parent / 'alias'
        alias.write_text('original')
        (blob.symlink_to if case == 'symlink' else blob.hardlink_to)(alias)
    _skip(pm, detail, qa)
    assert pm.workspace.compute_snapshot() == detail.view.current_snapshot


@pytest.mark.parametrize('tamper', [
    lambda d: d.grants[0].write_scope.append('tests'),
    lambda d: setattr(d.grants[0], 'revoked_at', ''),
    lambda d: setattr(d.grants[0], 'reason', 'accepted'),
    lambda d: setattr(d.grants[0], 'issued_snapshot', d.view.current_snapshot),
    lambda d: setattr(d.grants[1], 'revoked_at', ''),
    lambda d: setattr(d.grants[-1], 'revoked_at', ''),
    lambda d: d.deliverables[0].changed_files.pop(),
    lambda d: d.spec_reviews.clear(),
    lambda d: setattr(d.spec_reviews['1'][0], 'round_number', 1),
    lambda d: next(e for e in d.events if e.event_type == 'spec.review_started').payload.update(clauses=['other']),
    lambda d: next(e for e in d.events if e.event_type == 'spec.reviewing').payload.update(round=1),
    lambda d: next(e for e in d.events if e.event_type == 'spec.feedback').payload.update(objections=['unresolved']),
    lambda d: d.specs[-1].preservation_contract.regression_checks.reverse(),
    lambda d: setattr(d.workflow.plan, 'snapshot', d.view.current_snapshot),
    lambda d: d.view.work_orders[-1].write_scope.append('tests'),
    lambda d: setattr(d.view.work_orders[-1], 'allowed_commands', COMMANDS[:1]),
    lambda d: setattr(d.view.work_orders[-1], 'read_scope', ['tests']),
    lambda d: setattr(d.baseline_runs[0].commands[0], 'sandboxed', False),
    lambda d: setattr(d.baseline_runs[0].commands[0], 'attempt_id', 'wrong'),
    lambda d: next(e for e in d.events if e.event_type == 'batch.started').payload['batch_base_files'].clear(),
    lambda d: next(e for e in d.events if e.event_type == 'spec.locked').payload.update(direct=True),
    lambda d: next(e for e in d.events if e.event_type == 'baseline.completed').payload.update(spec_digest='wrong'),
    lambda d: next(e for e in d.events if e.event_type == 'diff.audited').payload.update(attempt_files=[]),
])
def test_rejects_unbound_grants_and_changed_history(project, tamper):
    pm, detail, qa = project
    tamper(detail)
    _skip(pm, detail, qa)


@pytest.mark.parametrize('message', ['pytest cache warning', 'AssertionError', 'PermissionError: denied', 'timeout'])
def test_generic_error_or_timeout_alone_never_retried(project, message):
    pm, detail, qa = project
    detail.baseline_runs[0].commands[0].stdout_excerpt = message
    before = pm.store.list_events('p')
    recheck_baseline(pm, detail, qa)
    assert pm.store.list_events('p') == before and pm.store.list_grants('p') == detail.grants


@pytest.mark.parametrize('case', ['command', 'time', 'sandbox', 'approval'])
def test_mime_error_does_not_authorize_unrelated_missing_receipts(project, case):
    pm, detail, qa = project
    run = detail.baseline_runs[0]
    old, new = {'command': (FILES[0], FILES[1]), 'time': ('30 seconds', '60 seconds'),
                'sandbox': ('_command_sandbox.py', 'unrelated.py'), 'approval': ('OrchestratorError', 'ApprovalRequiredError')}[case]
    run.summary = run.summary.replace(old, new)
    next(e for e in detail.events if e.event_type == 'baseline.completed').payload['summary'] = run.summary
    _skip(pm, detail, qa)


@pytest.mark.parametrize('failure', ['timeout', 'denied', 'cancel', 'drift'])
def test_close_lease_and_do_not_replay_denials_or_interruptions(project, monkeypatch, failure):
    pm, detail, qa = project
    calls = []

    def interrupt(*args, **kwargs):
        calls.append(1)
        if failure == 'drift':
            (Path(pm.workspace.root_path) / 'value').write_text('outside edit')
        if failure == 'cancel':
            raise Stopped()
        if failure == 'denied':
            raise PolicyViolationError('policy')
        raise CommandExecutionError('timeout')

    monkeypatch.setattr(pm.workspace, '_launch_command', interrupt)
    if failure in {'cancel', 'drift'}:
        with pytest.raises(Stopped if failure == 'cancel' else WorkspaceChangedError):
            recheck_baseline(pm, detail, qa)
        assert pm.store.list_baseline_runs('p') == detail.baseline_runs
    else:
        recheck_baseline(pm, detail, qa)
        fresh = pm.store.list_baseline_runs('p')[-1]
        assert not fresh.passed and not fresh.commands and pm.store.list_events('p')[-1].payload['comparison_available'] is False
    assert len(calls) == 1 and '无法比较' in _context(pm, detail).summary
    assert pm.store.list_grants('p')[-1].revoked_at and not pm.store.list_evidence('p')
    recheck_baseline(pm, detail, qa)
    assert len(calls) == 1


@pytest.mark.parametrize('unsafe', ['python -m pytest -q tests/test_first.py; true', 'python -m pytest -q tests/../other.py',
                                    'pytest -q tests/test_first.py', 'python -m pytest -q tests/test_first.py -s'])
def test_no_shell_or_options_even_when_legacy_approval_lists_them(project, unsafe):
    pm, detail, qa = project
    contract = detail.specs[-1].preservation_contract
    contract.baseline_checks[1] = contract.regression_checks[1] = detail.grants[0].allowed_commands[1] = unsafe
    run = detail.baseline_runs[0]
    run.commands[0].command = unsafe
    run.summary = run.summary.replace(COMMANDS[1], unsafe)
    next(e for e in detail.events if e.event_type == 'baseline.completed').payload.update(summary=run.summary)
    _skip(pm, detail, qa)


def test_environment_still_broken_cannot_supply_a_comparison(project, monkeypatch):
    import subprocess

    pm, detail, qa = project
    monkeypatch.setattr(pm.workspace, '_launch_command', lambda *a, **kw: subprocess.CompletedProcess([], 1, MIME, ''))
    recheck_baseline(pm, detail, qa)
    result = pm.store.get_project_detail('p')
    fresh = result.baseline_runs[-1]
    assert not fresh.passed and len(fresh.commands) == 2 and fresh.run_id != detail.baseline_runs[0].run_id
    assert result.events[-1].payload['comparison_available'] is False
    assert not _context(pm, detail).commands and '无法比较' in _context(pm, detail).summary
    recheck_baseline(pm, result, qa)
    assert pm.store.list_events('p') == result.events


def test_filtered_copy_rejects_unexpected_mismatch_before_grant(project, monkeypatch):
    from pm_orchestrator.harnesses import StagingWorkspace

    pm, detail, qa = project
    original = StagingWorkspace.__enter__

    def corrupt_stage(self):
        stage = original(self)
        (stage.root / FILES[0]).write_text('different')
        return stage

    monkeypatch.setattr(StagingWorkspace, '__enter__', corrupt_stage)
    _skip(pm, detail, qa)
    assert pm.workspace.compute_snapshot() == detail.view.current_snapshot
