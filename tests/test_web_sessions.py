import sqlite3
from threading import Event

from fastapi.testclient import TestClient

from pm_orchestrator.orchestrator import PMOrchestrator
from pm_orchestrator.server import create_app
from pm_orchestrator.state import StateStore


def test_session_lifecycle(tmp_path):
    url = '/api/projects/first'
    db = tmp_path / '.pm-agent' / 'state.db'

    def change(action, **kwargs):
        return client.post(url + '/session', json={**identity, 'action': action, **kwargs})

    with TestClient(create_app(tmp_path)) as client:
        for pid in ('first', 'second'):
            client.post('/api/projects', json={'project_id': pid, 'sync': True,
                        'demo_scenario': 'devops', 'user_request': 'Original'}).raise_for_status()
        identity = {'workspace': str(tmp_path), 'created_at': client.get('/api/projects').json()['projects'][1]['created_at']}
        original = client.get(url).json()
        assert change('rename', title='  ').status_code == 409
        assert change('rename', title='  Release  ').status_code == 204
        assert change('purge').status_code == 409
        assert change('archive').status_code == 204
        assert [p['project_id'] for p in client.get('/api/projects').json()['projects']] == ['second']
        assert client.post(url + '/answer', json={'answer': 'test'}).status_code == 409
        assert 'session_closed' in client.get(url + '/events/stream?once=true').text

    with TestClient(create_app(tmp_path)) as client:
        archived = next(p for p in client.get('/api/projects?include_inactive=true').json()['projects']
                        if p['project_id'] == 'first')
        assert archived['session_state'] == 'archived' and archived['title'] == 'Release'
        assert archived['user_request'] == 'Original'
        assert change('restore').status_code == 204
        assert change('archive').status_code == 204
        assert change('trash').status_code == 204
        assert change('restore').status_code == 204
        assert client.get(url).json()['messages'] == original['messages']
        assert change('trash').status_code == 204
        assert change('purge', created_at='stale').status_code == 409
        assert change('purge', workspace='/other').status_code == 409
        assert change('purge').status_code == 204
        assert client.get(url).status_code == 404
        assert client.get('/api/projects/second').json()['messages']
        assert (tmp_path / '.pm-agent' / 'demos' / 'first').is_dir()
    with sqlite3.connect(db) as conn:
        assert not conn.execute('PRAGMA foreign_key_check').fetchall()
        assert not conn.execute("SELECT 1 FROM events WHERE project_id='first'").fetchall()


def test_existing_sessions_keep_workspace_files(tmp_path):
    db = tmp_path / 'state.db'
    marker = tmp_path / 'source.txt'
    marker.write_text('untouched')
    with StateStore(db) as store:
        store.create_project('existing', 'original', '', workspace_path=str(tmp_path))
    with sqlite3.connect(db) as conn:
        conn.execute('ALTER TABLE project_meta DROP COLUMN title')
        conn.execute('ALTER TABLE project_meta DROP COLUMN session_state')
    with StateStore(db) as store:
        project, = store.list_projects()
        assert project.session_state == 'active' and project.title == ''
        for action in ('trash', 'purge'):
            store.change_session('existing', action, created_at=project.created_at)
        assert store.list_projects(include_inactive=True) == []
    assert marker.read_text() == 'untouched'


def test_running_session_cannot_be_removed(tmp_path, monkeypatch):
    resume = Event()
    monkeypatch.setattr(PMOrchestrator, 'start_project', lambda *a, **kw: resume.wait(5))
    with TestClient(create_app(tmp_path)) as client:
        client.post('/api/projects', json={'project_id': 'busy'}).raise_for_status()
        project, = client.get('/api/projects').json()['projects']
        try:
            for action in ('archive', 'trash', 'purge'):
                assert client.post('/api/projects/busy/session', json={
                    'workspace': str(tmp_path), 'created_at': project['created_at'], 'action': action,
                }).status_code == 409
        finally:
            resume.set()
