"""The workspace list is a read-only index. Only opening a workspace is a switch."""

from contextlib import closing
import json
import sqlite3

from fastapi.testclient import TestClient
import pytest

from pm_orchestrator.server import create_app
from pm_orchestrator.state import StateStore


def seed(root, name='one'):
    with closing(StateStore(root / '.pm-agent/state.db')) as store:
        store.create_project('same-id', name, '', workspace_path=str(root))
        return store.get_project_meta('same-id')['created_at']


def catalog(client, **params):
    response = client.get('/api/workspaces', params=params)
    response.raise_for_status()
    assert response.headers['cache-control'] == 'no-store'
    return {row['path']: row for row in response.json()['workspaces']}


def open_existing(client, path):
    return client.post('/api/workspace', json={'workspace': str(path), 'existing_only': True})


def test_discovery_and_preview_are_read_only_and_session_ids_are_scoped(tmp_path):
    home, other, empty = tmp_path / 'a' / 'same', tmp_path / 'b' / 'same', tmp_path / 'b' / 'empty'
    original = seed(home, 'current')
    stamp = seed(other, 'another project')
    with closing(StateStore(other / '.pm-agent/state.db')) as store:
        for pid, action in [('hidden', 'archive'), ('deleted', 'trash')]:
            store.create_project(pid, 'private', '')
            store.change_session(pid, action, created_at=store.get_project_meta(pid)['created_at'])
        store.create_project('another', 'token=hidden-value 记得保护凭据', '')
    with closing(StateStore(empty / '.pm-agent/state.db')):
        pass
    with TestClient(create_app(home, allowed_workspace_roots=[home, other.parent], auth_token='local')) as client:
        assert client.get('/api/workspaces?include_sessions=true').status_code == 401
        client.headers['X-PM-Token'] = 'local'
        before = client.get('/api/config').json()
        rows = catalog(client)
        assert list(rows)[0] == str(home)
        assert {p: row['session_count'] for p, row in rows.items()} == {str(home): 1, str(other): 2, str(empty): 0}
        assert not any('sessions' in r for r in rows.values())
        preview = catalog(client, workspace=str(other), include_sessions=True)
        assert list(preview) == [str(other)]
        assert 'private' not in str(preview) and 'hidden-value' not in str(preview)
        assert preview[str(other)]['sessions'][-1] == {
            'project_id': 'same-id', 'title': 'another project', 'created_at': stamp}
        assert client.get('/api/config').json() == before
        assert not (home / '.pm-agent/workspaces.json').exists()
        assert client.get('/api/projects/another').status_code == 404
        assert client.get('/api/projects/same-id').json()['created_at'] == original
        assert open_existing(client, other).json()['workspace'] == str(other)
        assert client.get('/api/projects/same-id').json()['created_at'] == stamp
        assert client.get('/api/projects/same-id', headers={'X-PM-Session-Created-At': original}).status_code == 409
    with TestClient(create_app(home)) as client:
        assert client.get('/api/config').json()['workspace'] == str(other)


def test_opened_workspaces_outlive_picker_limit_and_do_not_depend_on_discovery(tmp_path):
    home = tmp_path / 'start'
    folders = [tmp_path / str(i) / 'project' for i in range(13)]
    with TestClient(create_app(home)) as client:
        for path in folders:
            path.mkdir(parents=True)
            client.post('/api/workspace', json={'workspace': str(path)}).raise_for_status()
        assert len(client.get('/api/config').json()['recent_workspaces']) == 10
    with TestClient(create_app(home)) as client:
        found = catalog(client)
        assert set(found) == set(map(str, [home, *folders]))
        assert list(found)[0] == str(folders[-1])
        open_existing(client, folders[0]).raise_for_status()
        assert len(catalog(client)) == 14
    with TestClient(create_app(home, allowed_workspace_roots=[home, folders[1]])) as client:
        assert client.get('/api/config').json()['workspace_restore_failed']
        assert set(catalog(client)) == {str(home), str(folders[1])}
        assert not catalog(client, workspace=str(folders[0]), include_sessions=True)


def test_legacy_preferences_and_database_are_listed_without_schema_writes(tmp_path):
    home, old, task = tmp_path / 'start', tmp_path / 'prior' / 'project', tmp_path / 'task'
    file = home / '.pm-agent/workspaces.json'
    file.parent.mkdir(parents=True)
    task.mkdir()
    file.write_text(json.dumps({'default_workspace': str(home), 'workspace': str(home),
                                'recent_workspaces': [str(task), str(old), str(home)]}))
    db = old / '.pm-agent/state.db'
    db.parent.mkdir(parents=True)
    with closing(sqlite3.connect(db)) as connection:
        connection.executescript("""
            CREATE TABLE projects(project_id TEXT PRIMARY KEY,user_request TEXT);
            CREATE TABLE project_meta(project_id TEXT PRIMARY KEY,created_at TEXT,updated_at TEXT);
            INSERT INTO projects VALUES('old','old title');
            INSERT INTO project_meta VALUES('old','created','updated');
        """)
    before = db.read_bytes(), db.stat().st_mtime_ns, file.read_bytes()
    with TestClient(create_app(home)) as client:
        rows = catalog(client, include_sessions=True)
        assert set(rows) == {str(old), str(home)}
        assert rows[str(old)]['sessions'][0]['title'] == 'old title'
        assert not (task / '.pm-agent').exists()
    assert (db.read_bytes(), db.stat().st_mtime_ns, file.read_bytes()) == before
    assert list(db.parent.iterdir()) == [db]


@pytest.mark.parametrize('reason', ['missing', 'moved', 'symlink', 'database_link', 'hardlink'])
def test_stale_sidebar_row_cannot_open_another_database_or_initialize_a_new_one(tmp_path, reason):
    home, folder, alternate = tmp_path / 'home', tmp_path / 'folder', tmp_path / 'outside'
    seed(folder)
    seed(alternate)
    with TestClient(create_app(home, allowed_workspace_roots=[home, folder])) as client:
        assert set(catalog(client)) == {str(home), str(folder)}
        db = folder / '.pm-agent/state.db'
        if reason in {'moved', 'symlink'}:
            folder.rename(tmp_path / 'detached')
            if reason == 'symlink':
                folder.symlink_to(alternate, target_is_directory=True)
        else:
            db.unlink()
            if reason == 'database_link':
                db.symlink_to(alternate / '.pm-agent/state.db')
            elif reason == 'hardlink':
                db.hardlink_to(alternate / '.pm-agent/state.db')
        assert set(catalog(client, include_sessions=True)) == {str(home)}
        assert open_existing(client, folder).status_code in {400, 403, 409}
        assert client.get('/api/config').json()['workspace'] == str(home)
        if reason == 'missing':
            assert not db.exists()
        if reason == 'moved':
            assert not folder.exists()


def test_discovery_does_not_traverse_links_hidden_folders_or_unrelated_trees(tmp_path):
    home = tmp_path / 'home'
    nearby = home / 'nearby'
    for path in (nearby, home / '.hidden', home / 'plain' / 'unrelated', tmp_path / 'outside'):
        seed(path)
    (home / 'alias').symlink_to(tmp_path / 'outside', target_is_directory=True)
    (home / 'corrupt/.pm-agent').mkdir(parents=True)
    (home / 'corrupt/.pm-agent/state.db').write_bytes(b'invalid')
    with TestClient(create_app(home, allowed_workspace_roots=[home])) as client:
        assert set(catalog(client)) == {str(home), str(nearby)}
        assert not catalog(client, workspace=str(home / 'plain' / 'unrelated'), include_sessions=True)
        assert not catalog(client, workspace=str(tmp_path / 'outside'), include_sessions=True)


def test_fixed_database_catalog_only_includes_selected_directories(tmp_path):
    home, other = tmp_path / 'home', tmp_path / 'project'
    home.mkdir()
    other.mkdir()
    seed(home / 'unrelated')
    db = tmp_path / 'fixed.db'
    with closing(StateStore(db)) as store:
        store.create_project('shared', 'shared', '')
    with TestClient(create_app(home, db_path=db)) as client:
        client.post('/api/workspace', json={'workspace': str(other)}).raise_for_status()
    with TestClient(create_app(home, db_path=db)) as client:
        rows = catalog(client)
        assert set(rows) == {str(home), str(other)}
        assert all(row['session_count'] == 1 for row in rows.values())
        assert not (other / '.pm-agent').exists()
