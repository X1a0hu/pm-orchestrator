"""CLI and Web must agree about the same session and API settings."""

import json
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from pm_orchestrator import models as m, server
from pm_orchestrator.cli import main
from pm_orchestrator.interfaces import PolicyViolationError
from pm_orchestrator.orchestrator import PMOrchestrator
from pm_orchestrator.state import StateStore
from test_mvp_workflow import team


@pytest.mark.default_features
def test_cli_demo_all_reports_each_scenario_and_new_activity(monkeypatch, capsys):
    list_events = StateStore.list_events

    def with_extra_activity(store, project_id):
        events = list_events(store, project_id)
        for i, event in enumerate(events):
            if event.event_type == 'proposal.requested':
                events.insert(i + 1, event.model_copy(update={'event_type': 'progress.received'}))
                break
        return events

    monkeypatch.setattr(StateStore, 'list_events', with_extra_activity)
    assert main(['demo', '--scenario', 'all']) == 0
    output = capsys.readouterr().out
    assert '[3/5] proposal.requested' in output
    assert '[3/5] progress.received' in output
    assert '[4/5] approval.decided' in output
    assert output.count('[5/5] project.completed') == 4
    assert output.count('completed  code_accepted=True') == 4


def test_cli_approval_keeps_web_workspace_scope_and_database(tmp_path, team, monkeypatch, capsys):
    target = tmp_path / 'repo'
    target.mkdir()
    team.scenario_name = 'devops'
    team.release.set()
    with TestClient(server.create_app(tmp_path)) as client:
        plan = client.post('/api/projects', json=dict(project_id='web', mode='live', user_request='release',
            workspace_path=str(target), sync=True)).json()['workflow']['plan']
        detail = client.post('/api/projects/web/execute', json=dict(plan=plan, sync=True)).json()
        pending, = detail['view']['pending_approvals']

    approve = PMOrchestrator.approve_and_resume

    def check_scope(pm, *args, **kwargs):
        assert pm.workspace.root_path == str(target)
        assert pm.workspace.authorized_scope == plan['write_scope']
        with pytest.raises(PolicyViolationError, match='已确认'):
            pm.workspace.write_file('other.txt', 'x', write_scope=['**'])
        return approve(pm, *args, **kwargs)

    monkeypatch.setattr(PMOrchestrator, 'approve_and_resume', check_scope)
    assert main(['approve', 'web', pending['approval_id'], '--approver', 'owner', '--reject',
                 '--workspace', str(tmp_path)]) == 0
    assert json.loads(capsys.readouterr().out)['status'] == 'blocked'
    assert not (target / '.pm-agent/state.db').exists()
    with StateStore(tmp_path / '.pm-agent/state.db') as store:
        decision, = store.list_approval_decisions('web')
        from pm_orchestrator.approvals import cli_actor
        assert not decision.approved and decision.approver == cli_actor()


def test_cli_rejects_inactive_sessions_and_web_iteration_before_changing_backend(tmp_path, capsys):
    with StateStore(tmp_path / '.pm-agent/state.db') as store:
        store.create_project('web', 'task', '', workspace_path=str(tmp_path))
        store.update_project_status('web', status='completed')
        cmd = ['iterate', 'web', 'edit', '--workspace', str(tmp_path), '--backend', 'codex']
        with pytest.raises(SystemExit):
            main(cmd)
        assert '规划下一版' in capsys.readouterr().err
        assert store.get_project_meta('web')['harness_config'].default_backend == 'custom_api'
        with pytest.raises(SystemExit):
            main(['approve', 'web', 'id', '--workspace', str(tmp_path), '--approver', 'owner'])
        assert '已确认' in capsys.readouterr().err
        store.change_session('web', 'archive', created_at=store.get_project_meta('web')['created_at'])
        with pytest.raises(SystemExit):
            main(cmd)
        assert '会话已关闭' in capsys.readouterr().err


def test_cli_native_iteration_and_offline_demo_still_work(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv('OPENAI_API_KEY', raising=False)
    with TestClient(server.create_app(tmp_path)) as client:
        detail = client.post('/api/projects', json=dict(project_id='demo', demo_scenario='devops', sync=True)).json()
        pending, = detail['view']['pending_approvals']
    assert main(['approve', 'demo', pending['approval_id'], '--approver', 'owner', '--workspace', str(tmp_path)]) == 0
    assert json.loads(capsys.readouterr().out)['status'] == 'completed'

    with StateStore(tmp_path / '.pm-agent/state.db') as store:
        store.create_project('cli', 'task', '')

    def iterate(pm, pid, feedback):
        assert pm.workspace.root_path == str(tmp_path)
        assert pm.runner.harness_config.default_backend == 'codex'
        assert pid == 'cli' and feedback == 'change'
        return pm.get_status(pid)

    monkeypatch.setattr(PMOrchestrator, 'iterate', iterate)
    assert main(['iterate', 'cli', 'change', '--workspace', str(tmp_path), '--backend', 'codex']) == 0


def test_bound_directory_cannot_be_replaced_with_a_link(tmp_path, capsys):
    repo = tmp_path / 'repo'
    repo.mkdir()
    with StateStore(tmp_path / '.pm-agent/state.db') as store:
        store.create_project('web', 'task', '', workspace_path=str(repo))
    repo.rename(tmp_path / 'old')
    repo.symlink_to(tmp_path / 'old', target_is_directory=True)
    with pytest.raises(SystemExit):
        main(['approve', 'web', 'id', '--workspace', str(tmp_path), '--approver', 'owner'])
    assert '工作区路径已变更' in capsys.readouterr().err
    with TestClient(server.create_app(tmp_path)) as client:
        assert client.get('/api/projects/web').status_code == 403


@pytest.mark.parametrize('source', ['startup', 'local', 'explicit', 'saved'])
def test_custom_api_fallback_is_shared_by_pm_and_lazy_member(tmp_path, monkeypatch, source):
    for key in ('OPENAI_API_KEY', 'OPENAI_MODEL', 'OPENAI_BASE_URL'):
        monkeypatch.delenv(key, raising=False)
    target = tmp_path / 'repo'
    target.mkdir()
    explicit = tmp_path / 'explicit.env' if source == 'explicit' else None
    (tmp_path / '.env').write_text('OPENAI_API_KEY=startup-secret\nOPENAI_MODEL=startup')
    if source == 'startup':
        (target / '.env').write_text('OPENAI_MODEL=unrelated\nOPENAI_BASE_URL=https://unrelated.invalid')
    else:
        (target / '.env').write_text('OPENAI_API_KEY=local-secret\nOPENAI_MODEL=local')
    if explicit:
        explicit.write_text('OPENAI_API_KEY=explicit-secret\nOPENAI_MODEL=explicit')
    if source == 'saved':
        server.CustomAPIConfigStore(tmp_path).update(api_key='saved-secret', model='saved')

    monkeypatch.setattr(server, 'probe_codex', lambda: m.HarnessStatus(backend='codex',
        display_name='Codex', available=True, authenticated=True))

    def discuss(pm, pid, *args):
        runner = pm.runner
        assert (runner.llm is None) == (pid == 'mixed')
        member = m.RoleAssignment(role_id='qa', instance_id='qa', rationale='verify')
        with ThreadPoolExecutor(max_workers=2) as pool:
            members = list(pool.map(lambda _: runner._runner(pid, member), range(2)))
        assert all(worker.llm.client is runner.llm for worker in members)
        config = runner.llm.config
        assert (config.api_key, config.model, config.base_url) == (source + '-secret', source, None)

    monkeypatch.setattr(server.conversation, 'discuss', discuss)
    with TestClient(server.create_app(tmp_path, env_file=explicit)) as client:
        status = client.post('/api/workspace', json={'workspace': str(target)})
        assert status.json()['llm']['model'] == source and '-secret' not in status.text
        for pid, backend in [('mixed', 'codex'), ('api', 'custom_api')]:
            cfg = dict(default_backend=backend, role_bindings={'qa': {'backend': 'custom_api'}})
            response = client.post('/api/projects', json=dict(project_id=pid, mode='live', user_request='request',
                harness_config=cfg, sync=True))
            assert response.status_code == 201, response.text
