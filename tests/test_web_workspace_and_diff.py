import os
import time
from threading import Event

import pytest
from fastapi.testclient import TestClient

from pm_orchestrator import models as m
from pm_orchestrator.orchestrator import PMOrchestrator
from pm_orchestrator.registry import RoleRegistry
from pm_orchestrator.server import create_app
from pm_orchestrator.state import StateStore
from pm_orchestrator.workspace import WorkspaceManager


def add_role(root):
    roles = root / '.pm-agent' / 'roles'
    roles.mkdir(parents=True)
    role = RoleRegistry.load_default().get('pm').model_copy(update={'id': 'custom'})
    (roles / 'custom.yaml').write_text(role.model_dump_json())


def test_browse_and_validate(tmp_path):
    for name in ['z', 'a', '.git', '.venv', '.hidden', 'node_modules', '__pycache__', '.pytest_cache']:
        (tmp_path / name).mkdir()
    (tmp_path / 'file').touch()
    if os.name == "posix":
        (tmp_path / os.fsdecode(b"\xff")).mkdir()
    (tmp_path / 'a/.git').mkdir()
    with TestClient(create_app(tmp_path)) as client:
        result = client.get('/api/workspaces/browse').json()
        assert result['has_pm_state'] and result['current_path'] == str(tmp_path)
        assert [e['name'] for e in result['entries']] == ['a', 'z']
        assert result['entries'][0]['is_git_repo']
        assert client.get('/api/workspaces/browse?path=a').json()['parent_path'] == str(tmp_path)
        for path in ['', ' ', 'a\n', '\0', 'file', 'missing', '.git', '.pm-agent', '/proc', '/sys', '/dev']:
            assert client.get('/api/workspaces/browse', params={'path': path}).status_code == 400
            assert client.post('/api/workspace', json={'workspace': path}).status_code == 400
        assert client.post('/api/workspace', json={'workspace': 'missing/sub', 'create_if_missing': True}).status_code == 400
        for i in range(210):
            (tmp_path / str(i)).mkdir()
        assert len(client.get('/api/workspaces/browse').json()['entries']) == 200


@pytest.mark.parametrize('env', [True, False])
def test_allowed_roots(tmp_path, monkeypatch, env):
    root = tmp_path / 'inside'
    root.mkdir()
    (root / 'link').symlink_to(tmp_path, target_is_directory=True)
    if env:
        monkeypatch.setenv('PM_ALLOWED_WORKSPACE_ROOTS', str(root))
    with TestClient(create_app(root, allowed_workspace_roots=None if env else [root])) as client:
        for path in ['..', 'link', str(tmp_path)]:
            assert client.get('/api/workspaces/browse', params={'path': path}).status_code == 403
            assert client.post('/api/workspace', json={'workspace': path}).status_code == 403
            assert client.post('/api/projects', json={
                'mode': 'live', 'workspace_path': path, 'user_request': 'test'}).status_code == 403
        assert not client.get('/api/workspaces/browse').json()['entries']


def test_state_link_cannot_redirect_database(tmp_path):
    root = tmp_path / 'root'
    target = root / 'target'
    target.mkdir(parents=True)
    (target / '.pm-agent').symlink_to(tmp_path, target_is_directory=True)
    with TestClient(create_app(root, allowed_workspace_roots=[root])) as client:
        assert client.post('/api/workspace', json={'workspace': 'target'}).status_code == 403
        assert not (tmp_path / 'state.db').exists()
        assert client.get('/api/health').json()['workspace'] == str(root)


def test_workspace_switch_roles_config_and_history(tmp_path, monkeypatch):
    for key in ('OPENAI_API_KEY', 'OPENAI_MODEL'):
        monkeypatch.delenv(key, raising=False)
    first, second = tmp_path / 'first', tmp_path / 'second'
    first.mkdir()
    (first / '.env').write_text('OPENAI_API_KEY=start-key\nOPENAI_MODEL=from-startup')
    add_role(second)
    with TestClient(create_app(first)) as client:
        client.post('/api/projects', json={'project_id': 'one', 'sync': True}).raise_for_status()
        cfg = client.post('/api/workspace', json={'workspace': str(second)}).json()
        assert cfg['workspace'] == str(second) and cfg['default_workspace'] == str(first)
        assert cfg['llm']['configured'] and cfg['llm']['model'] == 'from-startup'
        assert 'start-key' not in str(cfg)
        assert any(r['id'] == 'custom' for r in client.get('/api/roles').json()['roles'])
        assert client.get('/api/projects').json()['projects'] == []
        assert client.get('/api/projects/one').json()['workspace_path'] == str(first / '.pm-agent/demos/one')
        assert 'project_event' in client.get('/api/projects/one/events/stream?once=true').text
        (second / '.env').write_text('OPENAI_MODEL=unused')
        assert client.get('/api/config').json()['llm']['model'] == 'from-startup'
        (second / '.env').write_text('OPENAI_API_KEY=local-key\nOPENAI_MODEL=local')
        assert client.get('/api/config').json()['llm']['model'] == 'local'
        cfg = client.post('/api/workspace', json={'workspace': str(first)}).json()
        assert cfg['recent_workspaces'] == [str(first), str(second)]
        assert client.get('/api/projects').json()['projects'][0]['project_id'] == 'one'
        assert not any(r['id'] == 'custom' for r in client.get('/api/roles').json()['roles'])


@pytest.mark.parametrize('intent', ['modify', 'refactor'])
def test_live_project_binding_baseline_and_diff(tmp_path, monkeypatch, intent):
    monkeypatch.setenv('OPENAI_API_KEY', 'offline')
    target = tmp_path / 'target'

    def start(pm, project_id, turn, change_intent=None):
        if turn.text == 'ok':
            return answer(pm, project_id, turn.text)
        assert change_intent.value == intent
        assert pm.workspace.root_path == str(target)
        source = target / 'example.txt'
        source.write_text('before\n')
        pm.store.save_baseline_run(m.BaselineRun(run_id='baseline', project_id=project_id,
            snapshot_hash=pm.workspace.compute_snapshot(), passed=True,
            commands=[m.CommandExecutionRecord(command='test', exit_code=0)]))
        pm.store.append_event(m.ProjectEvent(project_id=project_id, event_type='batch.started',
            actor='pm', payload={'batch_base_files': pm.workspace.capture_file_hashes()}))
        source.write_text('after\n')
        pm.store.update_project_status(project_id, status='clarifying')

    def answer(pm, pid, answer, **kwargs):
        assert pm.workspace.root_path == str(target)
        (target / 'answer.txt').write_text(answer)

    monkeypatch.setattr('pm_orchestrator.conversation.discuss', start)
    with TestClient(create_app(tmp_path)) as client:
        body = {'project_id': 'live', 'mode': 'live', 'workspace_path': 'target', 'sync': True,
                'change_intent': intent, 'user_request': 'edit'}
        assert client.post('/api/projects', json=body).status_code == 400
        created = client.post('/api/projects', json={**body, 'create_workspace_if_missing': True})
        created.raise_for_status()
        assert 'batch_base_files' not in created.text
        assert client.get('/api/projects').json()['projects'][0]['workspace_path'] == str(target)
        client.post('/api/workspace', json={'workspace': 'other', 'create_if_missing': True}).raise_for_status()
        detail = client.get('/api/projects/live').json()
        assert all('batch_base_files' not in event['payload'] for event in detail['events'])
        stream = client.get('/api/projects/live/events/stream?once=true').text
        assert 'batch.started' in stream and 'batch_base_files' not in stream
        assert detail['workspace_path'] == str(target)
        assert detail['baseline_runs'][0]['commands'][0]['exit_code'] == 0
        patch = detail['latest_changeset']['patches'][0]
        assert patch['change_type'] == 'modified' and patch['path'] == 'example.txt'
        assert '-before' in patch['unified_diff'] and '+after' in patch['unified_diff']
        client.post('/api/projects/live/answer', json={'answer': 'ok', 'sync': True}).raise_for_status()
        assert (target / 'answer.txt').read_text() == 'ok'


def test_stop_queued_discussion_does_not_wait_for_workspace(tmp_path, monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail('queued discussion must not call the model')

    monkeypatch.setenv('OPENAI_API_KEY', 'offline')
    monkeypatch.setattr('pm_orchestrator.conversation.discuss', unexpected)
    with TestClient(create_app(tmp_path)) as client, WorkspaceManager(tmp_path).lock:
        queued = client.post('/api/projects', json={
            'project_id': 'queued', 'mode': 'live', 'user_request': 'test'})
        assert queued.status_code == 202 and queued.json()['discussing']
        assert client.post('/api/projects/queued/stop?lane=discussion').json()['stopping']
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            detail = client.get('/api/projects/queued').json()
            if not detail['running']:
                break
            time.sleep(.05)
        assert not detail['running'] and detail['view']['status'] == 'stopped'
        assert detail['events'][-1]['event_type'] == 'project.stopped'


def test_background_job_survives_switch(tmp_path, monkeypatch):
    started, resume = Event(), Event()

    def start(pm, request, *, project_id, **kwargs):
        started.set()
        assert resume.wait(5)
        pm.store.append_event(m.ProjectEvent(project_id=project_id, event_type='finished', actor='pm'))

    monkeypatch.setattr(PMOrchestrator, 'start_project', start)
    with TestClient(create_app(tmp_path)) as client:
        client.post('/api/projects', json={'project_id': 'async'}).raise_for_status()
        assert started.wait(5)
        client.post('/api/workspace', json={'workspace': 'other', 'create_if_missing': True}).raise_for_status()
        resume.set()
    with TestClient(create_app(tmp_path)) as client:
        assert client.get('/api/projects/async').json()['events'][-1]['event_type'] == 'finished'


def test_fixed_store_and_meta_update(tmp_path):
    db = tmp_path / 'fixed.db'
    store = StateStore(db)
    store.create_project('legacy', 'task', '')
    assert store.list_projects()[0].workspace_path == ''
    store.set_project_meta('legacy', workspace_path=str(tmp_path))
    store.close()
    with TestClient(create_app(tmp_path, db_path=db)) as client:
        for i in range(11):
            cfg = client.post('/api/workspace', json={
                'workspace': str(tmp_path / str(i)), 'create_if_missing': True}).json()
        assert len(cfg['recent_workspaces']) == 10
        assert client.get('/api/projects').json()['projects'][0]['workspace_path'] == str(tmp_path)
        assert client.get('/api/projects/legacy').json()['workspace_path'] == str(tmp_path)


def test_target_roles_do_not_activate_or_create_a_workspace(tmp_path):
    initial, target = tmp_path / 'initial', tmp_path / 'target'
    initial.mkdir()
    add_role(target)
    with TestClient(create_app(initial, allowed_workspace_roots=[tmp_path])) as client:
        def roles(path):
            response = client.get('/api/roles', params={'workspace': str(path)})
            response.raise_for_status()
            return {r['id'] for r in response.json()['roles']}

        assert 'custom' in roles(target)
        assert 'custom' not in roles(initial)
        missing = tmp_path / 'new-project'
        assert roles(missing) == roles(initial) and not missing.exists()
        assert client.get('/api/roles', params={'workspace': str(tmp_path.parent)}).status_code == 403
        assert client.get('/api/health').json()['workspace'] == str(initial)
        assert not (target / '.pm-agent/state.db').exists()
