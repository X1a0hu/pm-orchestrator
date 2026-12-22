"""Recreate the Web app against the same launch directory to simulate restarts."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import os

import pytest
from fastapi.testclient import TestClient

from pm_orchestrator.server import create_app
from pm_orchestrator.state import StateStore


def switch(client, path):
    response = client.post('/api/workspace', json={'workspace': str(path)})
    response.raise_for_status()
    return response.json()


@pytest.fixture
def workspaces(tmp_path):
    home, project = tmp_path / 'home', tmp_path / '旅行项目'
    home.mkdir()
    project.mkdir()
    return home, project, home / '.pm-agent' / 'workspaces.json'


def test_restart_restores_project_history_and_switch_back(workspaces):
    home, project, preference = workspaces
    with closing(StateStore(project / '.pm-agent/state.db')) as store:
        store.create_project('one', 'private text', '', workspace_path=str(project), primary_workspace=str(project))
    with TestClient(create_app(home, auth_token='test-key')) as client:
        assert client.post('/api/workspace', json={'workspace': str(project)}).status_code == 401
        assert not preference.exists()
        client.headers['X-PM-Token'] = 'test-key'
        assert not client.get('/api/config').json()['workspace_restore_failed']
        switch(client, project)
        assert client.post('/api/workspace', json={'workspace': 'missing'}).status_code == 400
        assert 'private text' not in preference.read_text()
        assert 'test-key' not in preference.read_text()
        if os.name == 'posix':
            assert preference.stat().st_mode & 0o777 == 0o600
    with TestClient(create_app(home, auth_token='test-key')) as client:
        assert 'workspace' not in client.get('/api/health').json()
        assert client.get('/api/config').status_code == 401
        client.headers['X-PM-Token'] = 'test-key'
        cfg = client.get('/api/config').json()
        assert cfg['workspace'] == str(project) and cfg['default_workspace'] == str(home)
        assert not cfg['workspace_restore_failed'] and cfg['primary_project_id'] == 'one'
        assert [p['project_id'] for p in client.get('/api/projects').json()['projects']] == ['one']
        assert client.get('/api/workspaces/browse').json()['recent_workspaces'] == [str(project), str(home)]
        switch(client, home)
    with TestClient(create_app(home)) as client:
        cfg = client.get('/api/config').json()
        assert cfg['workspace'] == str(home) and cfg['primary_project_id'] is None
        assert cfg['recent_workspaces'] == [str(home), str(project)]
        assert not client.get('/api/projects').json()['projects']


def test_task_target_cannot_steal_workspace_on_restart(workspaces, tmp_path, monkeypatch):
    home, project, _ = workspaces
    target = tmp_path / 'task'
    target.mkdir()
    monkeypatch.setenv('OPENAI_API_KEY', 'offline')
    monkeypatch.setattr('pm_orchestrator.conversation.discuss', lambda *args: None)
    with TestClient(create_app(home)) as client:
        switch(client, project)
        client.post('/api/projects', json={'mode': 'live', 'workflow': 'chat', 'project_id': 'independent',
            'workspace_path': str(target), 'user_request': 'test', 'sync': True}).raise_for_status()
    with TestClient(create_app(home)) as client:
        cfg = client.get('/api/config').json()
        assert cfg['workspace'] == str(project)
        assert cfg['recent_workspaces'] == [str(target), str(project), str(home)]
        assert client.get('/api/projects').json()['projects'][0]['workspace_path'] == str(target)
        assert not (target / '.pm-agent/state.db').exists()


@pytest.mark.parametrize('reason', ['missing', 'link', 'restricted', 'missing_db', 'empty_db', 'bad_db', 'bad_roles'])
def test_unavailable_workspace_falls_back_without_recreating_or_overwriting(workspaces, tmp_path, reason):
    home, project, preference = workspaces
    with TestClient(create_app(home)) as client:
        switch(client, project)
    saved = preference.read_bytes()
    db = project / '.pm-agent/state.db'
    allowed = [home] if reason == 'restricted' else [tmp_path]
    if reason in {'missing', 'link'}:
        moved = project.rename(tmp_path / 'moved')
        if reason == 'link':
            project.symlink_to(moved, target_is_directory=True)
    if reason == 'missing_db':
        db.unlink()
    if reason in {'empty_db', 'bad_db'}:
        db.write_bytes(b'' if reason == 'empty_db' else b'unreadable database')
    if reason == 'bad_roles':
        roles = project / '.pm-agent/roles'
        roles.mkdir()
        (roles / 'invalid.yaml').write_text('invalid: [')
    with TestClient(create_app(home, allowed_workspace_roots=allowed)) as client:
        cfg = client.get('/api/config').json()
        assert cfg['workspace'] == str(home) and cfg['workspace_restore_failed']
        assert cfg['recent_workspaces'] == [str(home)]
        assert preference.read_bytes() == saved
        if reason == 'missing':
            assert not project.exists()
        if reason == 'missing_db':
            assert not db.exists()
        if reason == 'empty_db':
            assert db.stat().st_size == 0
        if reason == 'bad_db':
            assert client.post('/api/workspace', json={'workspace': str(project)}).status_code == 400
            assert db.read_bytes() == b'unreadable database'
    if reason == 'missing':
        moved.rename(project)
        with TestClient(create_app(home)) as client:
            assert client.get('/api/config').json()['workspace'] == str(project)


def test_invalid_preferences_can_be_replaced_by_explicit_choice(workspaces):
    home, project, preference = workspaces
    preference.parent.mkdir()
    for content in [b'{', b' ' * 300000, json.dumps({'default_workspace': str(project), 'workspace': str(project),
                     'recent_workspaces': []}).encode()]:
        preference.write_bytes(content)
        with TestClient(create_app(home)) as client:
            assert client.get('/api/config').json()['workspace_restore_failed']
            assert not switch(client, project)['workspace_restore_failed']
            assert not client.get('/api/config').json()['workspace_restore_failed']
    with TestClient(create_app(home)) as client:
        assert client.get('/api/config').json()['workspace'] == str(project)


@pytest.mark.parametrize('link', ['symbolic', 'hard'])
def test_linked_preferences_are_not_followed_or_replaced(workspaces, tmp_path, link):
    home, project, preference = workspaces
    with TestClient(create_app(home)) as client:
        switch(client, project)
    outside = preference.rename(tmp_path / 'outside')
    saved = outside.read_bytes()
    if link == 'symbolic':
        preference.symlink_to(outside)
    else:
        preference.hardlink_to(outside)
    with TestClient(create_app(home)) as client:
        assert client.get('/api/config').json()['workspace_restore_failed']
        assert client.post('/api/workspace', json={'workspace': str(project)}).status_code == 500
        assert client.get('/api/config').json()['workspace'] == str(home)
        assert preference.samefile(outside) and outside.read_bytes() == saved


def test_atomic_write_failure_keeps_current_workspace_and_file(workspaces, monkeypatch):
    home, project, preference = workspaces
    with closing(StateStore(project / '.pm-agent/state.db')) as store:
        store.create_project('unpublished', 'task', '')
    with TestClient(create_app(home)) as client:
        switch(client, home)
        saved = preference.read_bytes()
        before = set(preference.parent.iterdir())

        def fail_replace(*args):
            raise OSError('disk full')

        monkeypatch.setattr('pm_orchestrator.workspace_history.os.replace', fail_replace)
        assert client.post('/api/workspace', json={'workspace': str(project)}).status_code == 500
        assert client.get('/api/config').json()['workspace'] == str(home)
        assert client.get('/api/projects/unpublished').status_code == 404
        assert saved == preference.read_bytes() and before == set(preference.parent.iterdir())


def test_recent_paths_are_bounded_deduplicated_and_revalidated_with_fixed_store(workspaces, tmp_path):
    home, project, _ = workspaces
    db = tmp_path / 'fixed.db'
    with TestClient(create_app(home, db_path=db)) as client:
        for i in range(11):
            path = home / str(i)
            path.mkdir()
            switch(client, path)
        switch(client, project)
        cfg = switch(client, home / '9')
        assert len(set(cfg['recent_workspaces'])) == len(cfg['recent_workspaces']) == 10
    (home / '8').rmdir()
    with TestClient(create_app(home, db_path=db, allowed_workspace_roots=[home])) as client:
        restored = client.get('/api/config').json()
        assert restored['workspace'] == str(home / '9') and not restored['workspace_restore_failed']
        assert restored['recent_workspaces'] == [p for p in cfg['recent_workspaces']
                                                  if p not in {str(project), str(home / '8')}]


def test_concurrent_switches_restore_the_last_published_workspace(workspaces, tmp_path):
    home, project, _ = workspaces
    other = tmp_path / 'other'
    other.mkdir()
    with TestClient(create_app(home)) as client:
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(lambda path: switch(client, path), [project, other]))
        last = client.get('/api/config').json()
        assert set(last['recent_workspaces']) == {str(project), str(other), str(home)}
    with TestClient(create_app(home)) as client:
        restored = client.get('/api/config').json()
        assert restored['workspace'] == last['workspace'] == restored['recent_workspaces'][0]
        assert restored['recent_workspaces'] == last['recent_workspaces']
