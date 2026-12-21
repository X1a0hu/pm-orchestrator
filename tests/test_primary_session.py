"""The workspace's pinned conversation is a shortcut, never a shared memory or a new grant."""

from concurrent.futures import ThreadPoolExecutor
import json
from threading import Barrier

import pytest
from fastapi.testclient import TestClient

from pm_orchestrator.cli import main
from pm_orchestrator.harnesses import RoutingAgentRunner
from pm_orchestrator.interfaces import OrchestratorError
from pm_orchestrator.server import create_app
from pm_orchestrator.state import StateStore


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setenv('OPENAI_API_KEY', 'offline')
    monkeypatch.delenv('PM_AUTH_TOKEN', raising=False)

    def reply(self, pid, role, actor, messages, schema, images, session):
        prompt = json.loads(messages[-1]['content'])
        return schema(reply=prompt['memory'] or '新会话', memory=pid, todos=[{'text': '跟进 ' + pid}])

    monkeypatch.setattr(RoutingAgentRunner, 'discussion', reply)


def start(client, pid, **options):
    res = client.post('/api/projects', json=dict(mode='live', workflow='chat', project_id=pid,
                      user_request='测试', sync=True, **options))
    assert res.status_code == 201, res.text
    return res.json()


def pin(client, root, detail, primary=True, **updates):
    body = dict(project_id=detail['view']['project_id'], workspace=str(root), created_at=detail['created_at'], primary=primary)
    return client.put('/api/workspace/primary-session', json=body | updates)


def test_primary_survives_restart_and_other_conversations_keep_their_own_memories(tmp_path, capsys):
    with TestClient(create_app(tmp_path)) as client:
        first = start(client, 'one', primary_workspace=str(tmp_path))
        other = start(client, 'two')
        assert other['messages'][-1]['content'] == '新会话'
        assert client.get('/api/config').json()['primary_project_id'] == 'one'
        assert [p['project_id'] for p in client.get('/api/projects').json()['projects'] if p['is_primary']] == ['one']
        assert pin(client, tmp_path, first, created_at='stale').status_code == 409
        assert pin(client, tmp_path, other, False).status_code == 409
        assert client.get('/api/config').json()['primary_project_id'] == 'one'
    assert main(['status', '--primary', '--workspace', str(tmp_path)]) == 0
    assert json.loads(capsys.readouterr().out)['project_id'] == 'one'
    with TestClient(create_app(tmp_path)) as client:
        assert client.get('/api/config').json()['primary_project_id'] == 'one'
        detail = client.post('/api/projects/one/turn', json={'text': '继续', 'sync': True}).json()
        assert detail['messages'][-1]['content'] == 'one'
        assert len(detail['messages']) == 4
        assert pin(client, tmp_path, other).json()['primary_project_id'] == 'two'
        assert pin(client, tmp_path, other, False).json()['primary_project_id'] is None
        assert len(client.get('/api/projects/one').json()['messages']) == 4
        assert client.get('/api/projects/two').json()['messages'] == other['messages']
    with pytest.raises(SystemExit):
        main(['status', '--primary', '--workspace', str(tmp_path)])
    assert '主会话' in capsys.readouterr().err


def test_workspace_switch_archive_and_id_reuse_do_not_rebind(tmp_path):
    other = tmp_path / 'elsewhere'
    other.mkdir()
    with TestClient(create_app(tmp_path)) as client:
        first = start(client, 'one', primary_workspace=str(tmp_path))
        assert client.post('/api/workspace', json={'workspace': str(other)}).json()['primary_project_id'] is None
        second = start(client, 'one', primary_workspace=str(other))
        assert pin(client, tmp_path, first).status_code == 409
        assert pin(client, other, first).status_code == 409
        assert client.post('/api/workspace', json={'workspace': str(tmp_path)}).json()['primary_project_id'] == 'one'
        for op in ('archive', 'restore', 'trash', 'purge'):
            client.post('/api/projects/one/session', json=dict(workspace=str(tmp_path), created_at=first['created_at'],
                        action=op)).raise_for_status()
            assert client.get('/api/config').json()['primary_project_id'] is None
            if op == 'archive':
                assert pin(client, tmp_path, first).status_code == 409
            if op == 'restore':
                pin(client, tmp_path, first).raise_for_status()
        start(client, 'one')
        assert pin(client, tmp_path, first).status_code == 409
        assert client.get('/api/config').json()['primary_project_id'] is None
        assert client.post('/api/workspace', json={'workspace': str(other)}).json()['primary_project_id'] == 'one'
        assert pin(client, other, second, False).status_code == 200


def test_stale_tab_cannot_read_or_send_a_turn_to_another_workspace_with_the_same_id(tmp_path):
    other = tmp_path / 'sibling'
    other.mkdir()
    url = '/api/projects/main'
    with TestClient(create_app(tmp_path)) as client:
        first = start(client, 'main', primary_workspace=str(tmp_path))
        assert client.get('/api/config').json()['primary_created_at'] == first['created_at']
        tab = {'X-PM-Session-Created-At': first['created_at']}
        assert client.get(url, headers=tab).json()['created_at'] == first['created_at']
        client.post('/api/workspace', json={'workspace': str(other)}).raise_for_status()
        second = start(client, 'main', primary_workspace=str(other))
        assert first['created_at'] != second['created_at']
        assert client.get(url, headers=tab).status_code == 409
        for path, body in [('/turn', {'mode': 'assistant', 'text': '请改标题'}),
                           ('/answer', {'answer': '隔壁工作区的问题'}), ('/iterate', {'feedback': '换标题'}),
                           ('/resume', {}), ('/stop', {}), ('/deliver', {}), ('/approvals/a', {'approved': True})]:
            assert client.post(url + path, json=body, headers=tab).status_code == 409
        assert client.get(url).json()['messages'] == second['messages']
        client.post('/api/workspace', json={'workspace': str(tmp_path)}).raise_for_status()
        assert client.get(url).json()['messages'] == first['messages']
        result = client.post(url + '/turn', json={'mode': 'assistant', 'text': '你好', 'sync': True}, headers=tab)
        assert result.status_code == 200 and result.json()['created_at'] == first['created_at']


def test_only_bound_active_web_projects_are_eligible_and_first_message_is_read_only(tmp_path):
    with StateStore(tmp_path / '.pm-agent/state.db') as db:
        db.create_project('native', 'CLI', '')
        db.create_project('offline', 'demo', '', mode='demo')
    with TestClient(create_app(tmp_path)) as client:
        for p in client.get('/api/projects').json()['projects']:
            assert pin(client, tmp_path, {**p, 'view': p}).status_code == 409
        payload = dict(mode='live', user_request='第一条', primary_workspace=str(tmp_path), workflow='chat', sync=True)
        for update in (dict(mode='demo'), dict(auto_execute=True, workflow='plan'), dict(workspace_path='elsewhere'),
                       dict(create_workspace_if_missing=True), dict(primary_workspace='not-this-workspace')):
            assert client.post('/api/projects', json=payload | update).status_code == 409
        first = client.post('/api/projects', json=payload)
        assert first.status_code == 201 and not first.json()['view']['work_orders']
        assert client.post('/api/projects', json=payload).status_code == 409
        assert len(client.get('/api/projects').json()['projects']) == 3
        assert len(client.get('/api/projects/' + first.json()['view']['project_id']).json()['messages']) == 2


def test_simultaneous_first_messages_only_create_one_session(tmp_path):
    db_path = tmp_path / 'state.db'
    root = str(tmp_path)
    barrier = Barrier(2, timeout=4)

    def attempt(db, pid):
        barrier.wait()
        try:
            db.create_project(pid, pid, '', workspace_path=root, primary_workspace=root)
        except OrchestratorError as exc:
            assert '已有主会话' in str(exc)
            return None
        return pid

    with StateStore(db_path) as a, StateStore(db_path) as b, ThreadPoolExecutor(2) as pool:
        winners = [r for r in pool.map(attempt, (a, b), ('one', 'two')) if r]
        assert len(winners) == 1
        assert a.primary_project_id(root) == b.primary_project_id(root) == winners[0]
        assert [p.project_id for p in b.list_projects()] == winners
