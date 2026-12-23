"""Workspace history search stays inside the same public boundary as PM recall."""

from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest
from fastapi.testclient import TestClient

from pm_orchestrator import models as m
from pm_orchestrator import state
from pm_orchestrator.server import create_app
from pm_orchestrator.state import StateStore

URL = '/api/workspace/messages/search'


@pytest.fixture(autouse=True)
def isolate_token(monkeypatch):
    monkeypatch.delenv('PM_AUTH_TOKEN', raising=False)
    monkeypatch.delenv('PM_AUTH_TOKEN_FILE', raising=False)


def message(db, pid, content, role='pm', kind='chat', **metadata):
    # IDs can repeat in existing databases. They are not pagination cursors.
    db.save_message(m.ConversationMessage(project_id=pid, message_id='same', actor=role, role=role,
                    kind=kind, content=content, metadata=metadata))


def search(client, workspace, query, **options):
    return client.post(URL, json=dict(workspace=str(workspace), query=query, **options))


def test_search_across_sessions_has_context_unicode_and_stable_pages(tmp_path):
    path = tmp_path / '.pm-agent/state.db'
    with StateStore(path) as db:
        for pid in ('a', 'b'):
            db.create_project(pid, '从用户请求字段不应取标题', '', workspace_path=str(tmp_path / pid))
        creation = db.get_project_meta('b')['created_at']
        db.change_session('b', 'rename', created_at=creation, title='新标题 token=hidden9876')
        message(db, 'a', '如何保留偏好？', 'user', 'request')
        message(db, 'a', '查询付款 (A.*)_20%')
        message(db, 'b', '先确认密码 password="redact me"', 'user', 'request')
        message(db, 'b', '页' * 800 + '𠮷付款 (a.*)_20%' + '末' * 900)
        message(db, 'b', '好，保留默认。', 'user', 'answer')
    with TestClient(create_app(tmp_path)) as client:
        page = search(client, tmp_path, '  付款 (A.*)_20%  ', limit=1)
        assert page.headers['cache-control'] == 'no-store'
        first = page.raise_for_status().json()
        hit, = first['hits']
        assert first['workspace'] == str(tmp_path)
        assert hit['title'] == '新标题 [已隐藏]' and hit['project_id'] == 'b' and hit['created_at'] == creation
        assert hit['role'] == 'pm' and hit['seq'] == 2 and hit['sent_at']
        assert hit['before'] == '…' + '页' * 319 + '𠮷' and hit['match'] == '付款 (a.*)_20%'
        assert hit['after'] == '末' * 320 + '…'
        assert hit['previous'] == {'role': 'user', 'text': '先确认密码 [已隐藏]'}
        assert hit['next'] == {'role': 'user', 'text': '好，保留默认。'}
        with StateStore(path) as writer:
            message(writer, 'a', '刚刚付款 (A.*)_20%')
        follow = search(client, tmp_path, '付款 (a.*)_20%', before=first['next_before']).raise_for_status().json()
        second, = follow['hits']
        assert second['title'] == '如何保留偏好？' and second['project_id'] == 'a'
        assert second['match'] == '付款 (A.*)_20%' and follow['next_before'] is None
        assert search(client, tmp_path, '新标题').json()['hits'] == []
        assert search(client, tmp_path, 'A.*').json()['hits'][0]['match'] == 'A.*'


def test_only_public_redacted_content_is_searchable_including_context_and_fallback_title(tmp_path):
    with StateStore(tmp_path / '.pm-agent/state.db') as db:
        db.create_project('p', '附件请求 secret-text', '')
        message(db, 'p', '附件请求 secret-text', 'user', 'request', attachments=['secret-text.md'])
        message(db, 'p', '附件答复 secret-text', from_attachments=True)
        message(db, 'p', '仅此可见 token=secret-text', private='secret-text')
        message(db, 'p', '系统报错 secret-text', 'system', 'error')
        message(db, 'p', '审批决定 secret-text', 'user', 'approval_decision')
        message(db, 'p', '非公开成员 secret-text', 'member')
        message(db, 'p', '旧附件 secret-text', attachments='not-an-array')
        message(db, 'p', '异常标记 secret-text', from_attachments='true')
        db.save_memory_source('p', m.MemorySource(source_id='advice', actor='consult:ui', text='顾问 secret-text'))
        db.save_memory('p', m.AgentMemory(actor='pm', session_id='private', summary='交接 secret-text'))
        db.append_event(m.ProjectEvent(project_id='p', actor='pm', event_type='harness.activity',
                                        payload={'summary': '工具 secret-text'}))
        db._db.execute('INSERT INTO messages VALUES(?,?,?)', ('p', 9, 'not JSON secret-text'))
        db._db.execute('INSERT INTO messages VALUES(?,?,?)', ('p', 10,
            '{"project_id":"foreign","role":"pm","kind":"chat","content":"secret-text"}'))
    with TestClient(create_app(tmp_path)) as client:
        for query in ('secret-text', 'secret-', 'TOKEN=', '工具', '附件', '交接', '顾问', 'private'):
            assert not search(client, tmp_path, query).raise_for_status().json()['hits']
        data = search(client, tmp_path, '仅此').raise_for_status().json()
        hit, = data['hits']
        assert hit['after'] == '可见 [已隐藏]' and hit['title'] == ''
        assert 'previous' not in hit and 'next' not in hit and 'secret-text' not in str(data)
        assert len(search(client, tmp_path, '已隐藏').json()['hits']) == 1


def test_search_excludes_archived_deleted_and_demo_sessions_and_requires_auth(tmp_path):
    with StateStore(tmp_path / '.pm-agent/state.db') as db:
        for pid in ('demo', 'trash', 'archive', 'active'):
            db.create_project(pid, 'a', '', mode='demo' if pid == 'demo' else 'live')
            message(db, pid, '共同关键词')
            if pid in ('archive', 'trash'):
                db.change_session(pid, pid, created_at=db.get_project_meta(pid)['created_at'])
    with TestClient(create_app(tmp_path, auth_token='local-test')) as client:
        assert search(client, tmp_path, '关键词').status_code == 401
        client.headers['X-PM-Token'] = 'local-test'
        rejected = search(client, tmp_path, 'private-phrase' * 20)
        assert rejected.status_code == 422 and 'private-phrase' not in rejected.text
        assert [h['project_id'] for h in search(client, tmp_path, '关键词').json()['hits']] == ['active']
        for query in ('', '   ', '字' * 129):
            assert search(client, tmp_path, query).status_code == 422
        for invalid in ({'before': 0}, {'before': True}, {'before': 2**53}, {'limit': 21}, {'limit': 0},
                        {'limit': '1'}, {'include_inactive': True}):
            assert search(client, tmp_path, '关键词', **invalid).status_code == 422


@pytest.mark.parametrize('fixed', [False, True])
def test_never_fall_back_to_another_workspace(tmp_path, fixed):
    other = tmp_path / 'other'
    other.mkdir()
    shared = tmp_path / 'fixed.db' if fixed else None
    for index, root in enumerate([tmp_path, other]):
        with StateStore(shared or root / '.pm-agent/state.db') as db:
            pid = str(index) if fixed else 'same-id'
            db.create_project(pid, 'q', '', workspace_path=str(root))
            message(db, pid, f'关键词{index}')
    with TestClient(create_app(tmp_path, db_path=shared)) as client:
        assert search(client, tmp_path, '关键词').json()['hits'][0]['after'] == '0'
        assert search(client, other, '关键词').status_code == 409
        client.post('/api/workspace', json={'workspace': str(other)}).raise_for_status()
        assert search(client, tmp_path, '关键词').status_code == 409
        hit, = search(client, other, '关键词').json()['hits']
        assert hit['after'] == '1'


def test_switch_during_search_discards_previous_results(tmp_path, monkeypatch):
    other = tmp_path / 'other'
    other.mkdir()
    begun, release = Event(), Event()

    def delayed(*args, **kwargs):
        begun.set()
        assert release.wait(4)
        return {'hits': ['stale-body']}

    monkeypatch.setattr(StateStore, 'search_messages', delayed)
    with TestClient(create_app(tmp_path)) as client, ThreadPoolExecutor(1) as pool:
        pending = pool.submit(search, client, tmp_path, 'old')
        assert begun.wait(4)
        client.post('/api/workspace', json={'workspace': str(other)}).raise_for_status()
        release.set()
        response = pending.result(timeout=4)
        assert response.status_code == 409 and 'stale-body' not in response.text


def test_scans_are_bounded_even_with_no_hits_or_only_hidden_rows(tmp_path, monkeypatch):
    monkeypatch.setattr(state, '_SEARCH_ROWS', 2)
    monkeypatch.setattr(state, '_SEARCH_CHARS', 20)
    with StateStore(tmp_path / 'search.db') as db:
        db.create_project('p', 'q', '')
        message(db, 'p', '需要的记录')
        message(db, 'p', 'abc' * 15)
        message(db, 'p', '不可见', 'system', 'error')
        message(db, 'p', '不可见', 'system', 'error')
        first = db.search_messages('需要')
        assert first['hits'] == [] and first['next_before']
        second = db.search_messages('需要', before=first['next_before'])
        assert second['hits'] == [] and second['next_before']
        third = db.search_messages('需要', before=second['next_before'])
        assert third['hits'][0]['after'] == '的记录' and third['next_before'] is None
