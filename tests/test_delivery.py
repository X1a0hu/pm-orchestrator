"""Exercise the delivery transaction with real commits and a disposable local Git remote."""
import subprocess
from types import SimpleNamespace

import pytest

from pm_orchestrator import delivery as d, models as m
from pm_orchestrator.delivery_runtime import STATIC
from pm_orchestrator.state import StateStore
from pm_orchestrator.workspace import WorkspaceManager


def git(repo, *args):
    return subprocess.check_output(['git', '-C', str(repo), *args], text=True).strip()


@pytest.fixture
def target(tmp_path, monkeypatch):
    repo, remote, releases = (tmp_path / name for name in ('repo', 'remote', 'releases'))
    for path in (repo, remote, releases):
        path.mkdir()
    git(remote, 'init', '--bare', '-b', 'main')
    git(repo, 'init', '-b', 'main')
    (repo / STATIC).mkdir(parents=True)
    index = repo / STATIC / 'index.html'
    index.write_text('before')
    (repo / STATIC / 'remove.js').write_text('unused')
    git(repo, 'add', 'src')
    git(repo, '-c', 'user.name=Tester', '-c', 'user.email=test@example.org', 'commit', '-m', 'base')
    git(repo, 'remote', 'add', 'origin', str(remote))
    git(repo, 'push', 'origin', 'main')
    parent = git(repo, 'rev-parse', 'HEAD')
    cfg = d.Config(workspace=repo, releases=releases, remote=str(remote))
    rt = d.Runtime(cfg)
    rt.prepare(d.Repository(cfg), parent)
    rt.point(parent)
    (repo / '.env').write_text('private')
    (repo / 'notes').write_text('pending')
    git(repo, 'add', 'notes')
    workspace = WorkspaceManager(repo)
    base = workspace.capture_file_hashes()
    plan = m.DraftPlan(revision=1, token='plan', snapshot=workspace.snapshot_for(base),
                       content='Update UI', write_scope=[STATIC.as_posix()])
    index.write_text('after')
    (repo / STATIC / 'remove.js').unlink()
    (repo / STATIC / 'new.webp').write_bytes(b'\0\xff')
    snapshot = workspace.compute_snapshot()
    actions = []

    def tests(candidate, **kwargs):
        actions.append('test')
        assert (candidate / STATIC / 'index.html').read_text() == 'after'
        assert not (candidate / STATIC / 'remove.js').exists()
        for name in ['notes', '.env', '.git', '.pm-agent']:
            assert not (candidate / name).exists()
        return {'summary': 'tests passed'}

    def activate(self, commit):
        actions.append('rollback' if commit == parent else 'deploy')
        self.point(commit)

    def verify(self, commit):
        actions.append('verify')
        assert self.current() == commit

    monkeypatch.setattr(d, 'run_tests', tests)
    monkeypatch.setattr(d.Runtime, 'activate', activate)
    monkeypatch.setattr(d.Runtime, 'wait_idle', lambda self: None)
    monkeypatch.setattr(d.Runtime, 'verify', verify)
    with StateStore(tmp_path / 'db') as store:
        store.create_project('p', 'Trip', snapshot, workspace_path=str(repo))
        store.save_workflow('p', m.Workflow(mode='execute', revision=1, plan=plan))
        store.save_spec(m.UnifiedSpec(project_id='p', version=1, status='locked', summary='UI',
            clauses=[dict(clause_id='a', title='UI', owner_instance_id='dev', details='test')],
            acceptance_criteria=[dict(id='a', description='UI', verifiable_by='dev')]))
        store.save_work_order(m.WorkOrder(order_id='w', project_id='p', instance_id='dev', role_id='implementer',
            spec_version=1, title='edit', goal='UI', attempt_id='round1', status='accepted',
            base_snapshot=plan.snapshot, criteria_ids=['a']))
        store.save_review_report(m.ReviewReport(review_id='r', project_id='p', spec_version=1,
            execution_complete=True, reviewed_attempts={'w': 'round1'},
            snapshot_hash=snapshot, verdict='accepted', summary='OK', code_accepted=True,
            criteria_statuses=[dict(criterion_id='a', status='verified', assurance='self_check')]))
        store.update_project_status('p', status='completed', code_accepted=True)
        store.append_event(m.ProjectEvent(project_id='p', actor='pm', event_type='batch.started',
            payload=dict(batch_base_files=base, batch_base_snapshot=plan.snapshot, previous_orders=[])))
        store.append_event(m.ProjectEvent(project_id='p', actor='pm', event_type='project.completed'))
        def run():
            d.deliver(store, 'p', workspace, cfg)
            return d.present(store.get_project_detail('p'), cfg)
        yield SimpleNamespace(**locals())


@pytest.mark.parametrize('change', ['old_report', 'old_attempt', 'no_assurance', 'code_blocker'])
def test_old_or_unbound_review_cannot_start_delivery(target, change):
    detail = target.store.get_project_detail('p')
    review = detail.view.latest_review
    if change == 'old_report':
        review.execution_complete = False
        review.reviewed_attempts = {}
    elif change == 'old_attempt':
        detail.view.work_orders[0].attempt_id = 'round2'
    elif change == 'no_assurance':
        review.criteria_statuses[0].assurance = 'none'
    elif change == 'code_blocker':
        review.blocking_reasons.append('must fix')
    assert not d.present(detail, target.cfg).delivery_ready
    with pytest.raises(d.DeliveryError, match='重新验收'):
        d.accepted(detail, target.workspace, target.cfg)
    assert not target.actions


def test_delivery_action_reflects_current_approval_and_accepted_batch(target):
    detail = target.store.get_project_detail('p')
    assert d.present(detail, target.cfg).delivery_ready
    detail.view.status = 'waiting_approval'
    assert not d.present(detail, target.cfg).delivery_ready
    detail.view.status = 'completed'
    detail.view.deployed_to_production = True
    assert not d.present(detail, target.cfg).delivery_ready


def test_release_identical_tree_and_keep_unrelated_index(target):
    t = target
    detail = t.run()
    assert detail.delivery.status == 'completed', detail.delivery.summary
    assert t.actions == ['test', 'deploy', 'verify']
    commit = detail.delivery.commit
    assert git(t.remote, 'rev-parse', 'main') == git(t.repo, 'rev-parse', 'HEAD') == t.rt.current() == commit
    assert git(t.repo, 'diff', '--cached', '--name-only') == 'notes'
    assert git(t.remote, 'ls-tree', '-r', '--name-only', 'main').splitlines() == [
        (STATIC / name).as_posix() for name in ['index.html', 'new.webp']]
    assert git(t.repo, 'status', '--short', '--', 'src') == ''
    assert detail.view.deployed_to_production
    with pytest.raises(d.DeliveryError, match='已经发布'):
        d.accepted(detail, t.workspace, t.cfg)


@pytest.mark.parametrize('stage', ['tests', 'verify', 'push'])
def test_failure_keeps_accepted_work_and_remote_unchanged(target, monkeypatch, stage):
    t = target
    with monkeypatch.context() as patch:
        def fail(*args, **kwargs):
            raise d.DeliveryError('failed')
        if stage == 'tests':
            patch.setattr(d, 'run_tests', fail)
        elif stage == 'verify':
            def verify(self, commit):
                if commit != t.parent:
                    fail()
            patch.setattr(d.Runtime, 'verify', verify)
        else:
            patch.setattr(d.Repository, 'push', fail)
        detail = t.run()
    assert detail.delivery.status == 'failed' and detail.delivery.retryable
    assert detail.delivery.stage == stage and detail.view.code_accepted and not detail.view.deployed_to_production
    assert t.rt.current() == git(t.remote, 'rev-parse', 'main') == git(t.repo, 'rev-parse', 'HEAD') == t.parent
    assert ('rollback' in t.actions) == (stage != 'tests')
    assert t.index.read_text() == 'after' and not (t.releases / 'pending.json').exists()
    assert t.run().delivery.status == 'completed'


def test_ambiguous_push_reconciles_without_second_push_or_restart(target, monkeypatch):
    t = target
    push = d.Repository.push
    def interrupted(*args):
        push(*args)
        raise d.UncertainPush('connection interrupted')
    monkeypatch.setattr(d.Repository, 'push', interrupted)
    first = t.run()
    assert first.delivery.status == 'failed' and (t.releases / 'pending.json').exists()
    assert git(t.remote, 'rev-parse', 'main') == t.rt.current() != git(t.repo, 'rev-parse', 'HEAD')
    second = t.run()
    assert second.delivery.status == 'completed' and second.delivery.commit == first.delivery.commit
    assert t.actions == ['test', 'deploy', 'verify', 'verify']


@pytest.mark.parametrize('change', ['drift', 'staged', 'remote', 'scope'])
def test_reject_unreviewed_files_before_tests(target, change):
    t = target
    if change == 'drift':
        t.index.write_text('unreviewed')
    if change == 'staged':
        git(t.repo, 'add', 'src')
    if change == 'remote':
        git(t.repo, 'remote', 'set-url', '--push', 'origin', str(t.repo))
    if change == 'scope':
        flow = t.store.workflow('p')
        flow.plan.write_scope = ['tests']
        t.store.save_workflow('p', flow)
    assert t.run().delivery.status == 'failed' and not t.actions
    assert git(t.remote, 'rev-parse', 'main') == t.rt.current() == t.parent


def test_interrupted_progress_is_not_permanently_running(target):
    t = target
    t.store.append_event(m.ProjectEvent(project_id='p', actor='system', event_type='delivery.progress',
        payload=dict(stage='tests', status='running', summary='testing')))
    detail = t.store.get_project_detail('p')
    assert d.present(detail, t.cfg).delivery.retryable
    detail.executing = True
    assert d.present(detail, t.cfg).delivery.status == 'running'
