"""A bounded web history must not change authorization, durable logs or SSE cursors."""

import sqlite3

from fastapi.testclient import TestClient

from pm_orchestrator import memory, models as m
from pm_orchestrator.server import ProjectJobs, create_app
from pm_orchestrator.state import StateStore


URL = '/api/projects/p'
LIMIT = 'X-PM-History-Limit'


def seed(root, count=17, *, overrides=None, target=None):
    def message(seq):
        return m.ConversationMessage(message_id=f'msg-{seq}', project_id='p', actor='pm', role='pm', kind='chat',
                                     content=f'回答 {seq} ' + '使用历史记录时保留边界。' * 10)

    def event(seq):
        kind = (overrides or {}).get(seq, ['conversation.started', 'harness.activity', 'conversation.completed'][seq % 3])
        payload = {'base_files': {'internal': 'not-public'}, 'batch_base_files': {}} if seq == 3 else {}
        return m.ProjectEvent(project_id='p', actor='pm', seq=seq, event_type=kind, payload=payload)

    with StateStore(root / '.pm-agent/state.db') as store:
        store.create_project('p', 'hello', '', mode='live', workspace_path=str(target or root))
        store.update_project_status('p', status='chat')
        # Avoid 15,000 journal commits while seeding the long-lived session.
        with store._transaction() as db:
            db.executemany('INSERT INTO messages VALUES(?,?,?)',
                           (('p', i, message(i).model_dump_json()) for i in range(1, 2 * count + 1)))
            db.executemany('INSERT INTO events VALUES(?,?,?)',
                           (('p', i, event(i).model_dump_json()) for i in range(1, 3 * count + 1)))
        return {'workspace': str(target or root), 'created_at': store.get_project_meta('p')['created_at']}


def test_three_thousand_turns_opt_in_only_and_queue_receipt(tmp_path, monkeypatch):
    session = seed(tmp_path, 3000)
    with TestClient(create_app(tmp_path)) as client:
        full = client.get(URL)
        detail = full.json()
        assert 'history' not in detail and len(detail['messages']) == 6000 and len(detail['events']) == 9000

        def no_full_read(*args):
            raise AssertionError('idle chat windows must use bounded SQLite queries')

        monkeypatch.setattr(StateStore, 'list_messages', no_full_read)
        monkeypatch.setattr(StateStore, 'list_events', no_full_read)
        client.headers[LIMIT] = '80'
        window = client.get(URL)
        assert LIMIT in window.headers['Vary']
        assert len(window.content) < len(full.content) // 20
        data = window.json()
        assert data['history'] == dict(message_offset=5920, event_offset=8920, limit=80)
        assert data['messages'] == detail['messages'][-80:]
        assert data['events'] == detail['events'][-80:]
        queued = client.post(URL + '/queue', json=dict(session, queue_action='add', queued_id='a' * 16, text='待发'))
        queued.raise_for_status()
        reply = queued.json()
        assert len(reply['messages']) == len(reply['events']) == 80
        assert reply['history'] == dict(message_offset=5920, event_offset=8921, limit=80)
        assert reply['events'][-1]['seq'] == 9001
        stream = client.get(URL + '/events/stream', params=dict(after_seq=9000, after_message_seq=6000,
                            created_at=session['created_at'], once=True))
        assert 'id: 9001.6000' in stream.text and 'project_message' not in stream.text


def test_idle_chat_uses_one_snapshot_and_falls_back_on_first_milestone(tmp_path, monkeypatch):
    seed(tmp_path)
    path = tmp_path / '.pm-agent/state.db'
    with StateStore(path) as reader, StateStore(path) as writer:
        read_page = reader._history_page

        def append_during_read(pid, kind, limit):
            if kind == 'events':
                # WAL permits independent commits between the index probe and the event page.
                writer.append_event(m.ProjectEvent(project_id=pid, actor='pm', event_type='work.routed'))
                writer.save_message(m.ConversationMessage(project_id=pid, actor='pm', role='pm', kind='chat',
                                    message_id='late', content='new'))
            return read_page(pid, kind, limit)

        monkeypatch.setattr(reader, '_history_page', append_during_read)
        first = reader.get_project_detail('p', history_limit=4)
        assert first.history.event_offset == 47 and first.history.message_offset == 30
        assert first.events[-1].seq == 51 and first.messages[-1].message_id == 'msg-34'
        second = reader.get_project_detail('p', history_limit=4)
        assert second.messages[-1].message_id == 'late'
        assert len(second.events) == 52 and second.events[-1].event_type == 'work.routed'
        assert second.history.event_offset == 0
        assert second.events == reader.get_project_detail('p').events


def test_active_execution_and_recovery_always_read_complete_log(tmp_path):
    seed(tmp_path)
    with StateStore(tmp_path / '.pm-agent/state.db') as store:
        full = store.get_project_detail('p').events
        assert store.get_project_detail('p', running=True, history_limit=2).events == full
        for status in ('planning', 'execution', 'blocked', 'stopped', 'waiting_approval', 'completed'):
            store.update_project_status('p', status=status)
            assert store.get_project_detail('p', history_limit=2).events == full


def test_milestones_survive_projection_and_pages_reconstruct_full_log(tmp_path):
    target = tmp_path / 'target'
    target.mkdir()
    session = seed(tmp_path, target=target, overrides={1: 'consult.started', 3: 'consult.completed', 5: 'work.finished',
                                                    7: 'help.routed', 44: 'approval.requested', 45: 'approval.decided'})
    with TestClient(create_app(tmp_path)) as client:
        full = client.get(URL).json()
        data = client.get(URL, headers={LIMIT: '6'}).json()
        assert [ev['seq'] for ev in data['events']] == [1, 3, 5, 7, 44, 45, *range(46, 52)]
        assert data['history']['event_offset'] == 43
        assert 'not-public' not in str(data)
        # The current tail changes between page loads. Older pages remain stable.
        client.post(URL + '/queue', json=dict(session, queue_action='add', queued_id='a' * 16, text='待发')).raise_for_status()
        for kind in ('events', 'messages'):
            offset = data['history'][kind[:-1] + '_offset']
            rows = data[kind] if kind == 'messages' else [e for e in data[kind] if e['seq'] > offset]
            while offset:
                body = dict(session, kind=kind, before_seq=offset + 1, limit=8)
                result = client.post(URL + '/history', json=body)
                result.raise_for_status()
                assert 'not-public' not in result.text and 'base_files' not in result.text
                page = result.json()
                assert page['created_at'] == session['created_at'] and page['workspace'] == str(target)
                assert page['offset'] == max(0, offset - 8)
                assert len(page['rows']) == min(offset, 8)
                rows = page['rows'] + rows
                offset = page['offset']
            assert rows == full[kind]
        stream = client.get(URL + '/events/stream?once=true')
        assert 'not-public' not in stream.text and 'base_files' not in stream.text


def test_history_rejects_stale_session_and_stream_does_not_rebind(tmp_path):
    session = seed(tmp_path)
    page = dict(session, before_seq=10, kind='messages')
    with TestClient(create_app(tmp_path, auth_token='test')) as client:
        assert client.post(URL + '/history', json=page).status_code == 401
        client.headers['X-PM-Token'] = 'test'
        assert client.post(URL + '/history', json=dict(page, workspace='another')).status_code == 409
        assert client.post(URL + '/history', json=dict(page, created_at='another')).status_code == 409
        for changes in (dict(limit=201), dict(limit=0), dict(before_seq=0), dict(before_seq=2**63), dict(kind='private')):
            assert client.post(URL + '/history', json=dict(page, **changes)).status_code == 422
        for bad in ('0', '201', 'bad'):
            assert client.get(URL, headers={LIMIT: bad}).status_code == 422
        client.post(URL + '/session', json=dict(session, action='trash')).raise_for_status()
        assert client.post(URL + '/history', json=page).status_code == 409
        client.post(URL + '/session', json=dict(session, action='purge')).raise_for_status()
        assert client.post(URL + '/history', json=page).status_code == 404
        current = seed(tmp_path)
        assert current['created_at'] != session['created_at']
        assert client.post(URL + '/history', json=page).status_code == 409
        stream = client.get(URL + '/events/stream', params=dict(after_message_seq=0, created_at=session['created_at'], once=True))
        assert 'session_closed' in stream.text and 'project_message' not in stream.text and 'project_event' not in stream.text
        assert len(client.post(URL + '/history', json=dict(page, **current)).json()['rows']) == 9


def test_history_rechecks_binding_after_resolution(tmp_path, monkeypatch):
    session = seed(tmp_path)
    read = StateStore.read_history

    def move_then_read(store, pid, *args, **kwargs):
        store.set_project_meta(pid, workspace_path=str(tmp_path / 'changed'))
        return read(store, pid, *args, **kwargs)

    monkeypatch.setattr(StateStore, 'read_history', move_then_read)
    with TestClient(create_app(tmp_path)) as client:
        reply = client.post(URL + '/history', json=dict(session, before_seq=10, kind='events'))
        assert reply.status_code == 409 and 'rows' not in reply.json()


def test_active_progress_survives_projection_without_inheriting_completed_jobs(tmp_path, monkeypatch):
    kinds = {1: 'plan.confirmed', 2: 'project.completed', 41: 'conversation.started', 51: 'conversation.completed'}
    kinds.update({i: 'harness.activity' for i in range(42, 51)})
    seed(tmp_path, overrides=kinds)
    flags = dict(running=True, executing=True, discussing=False)
    monkeypatch.setattr(ProjectJobs, 'activity', lambda *_: flags)
    with TestClient(create_app(tmp_path)) as client:
        client.headers[LIMIT] = '4'
        # A job has been admitted but has not emitted its start event yet.
        assert [e['seq'] for e in client.get(URL).json()['events']] == [1, 2, 48, 49, 50, 51]
        with StateStore(tmp_path / '.pm-agent/state.db') as store:
            for kind in ['plan.confirmed', *['harness.activity'] * 10]:
                store.append_event(m.ProjectEvent(project_id='p', actor='dev', event_type=kind))
        data = client.get(URL).json()
        assert data['history']['event_offset'] == 51
        assert [e['seq'] for e in data['events']] == [1, 2, *range(52, 63)]


def test_recall_uses_only_public_sources_from_the_right_project_across_long_history(tmp_path):
    seed(tmp_path, count=500)
    with StateStore(tmp_path / '.pm-agent/state.db') as store:
        store.create_project('other', 'other', '')
        store.save_message(m.ConversationMessage(project_id='other', message_id='msg-3', actor='pm', role='pm',
                           kind='chat', content='foreign conversation', metadata={'from_attachments': True}))
        store.save_message(m.ConversationMessage(project_id='p', message_id='attached', actor='user', role='user',
                           kind='request', content='private document', metadata={'attachments': ['doc.txt']}))
        refs = ['msg-3', 'msg-3', 'msg-995', 'missing', 'attached']
        rows = store.memory_history('p', refs)
        recent, cited = memory.recent_context(rows, {'todo': {'items': [dict(source_id=r) for r in refs]}})
        assert all(row.project_id == 'p' for row in rows)
        assert [r['source_id'] for r in recent] == [f'msg-{i}' for i in range(985, 1001)]
        assert [r['source_id'] for r in cited] == ['msg-3']
        assert store.memory_sources('p', source_id='attached') == []
        assert store.memory_sources('p', source_id='missing') == []
        assert store.memory_sources('p', source_id='msg-3')[0].text.startswith('回答 3 ')
        assert not store.memory_sources('other', source_id='msg-3')
        assert store.memory_sources('p', limit=5, offset=5) == store.memory_sources('p', limit=10)[5:]


def test_lookup_indexes_open_legacy_messages_without_rewriting_or_requiring_unique_ids(tmp_path):
    path = tmp_path / 'old.db'
    message = m.ConversationMessage(project_id='p', message_id='same', actor='pm', role='pm', kind='chat', content='old')
    original = ['invalid-json', '{}', message.model_dump_json(), message.model_dump_json()]
    with sqlite3.connect(path) as db:
        db.execute('CREATE TABLE messages(project_id TEXT, seq INTEGER, data TEXT, PRIMARY KEY(project_id, seq))')
        db.executemany('INSERT INTO messages VALUES(?,?,?)', [('p', i, body) for i, body in enumerate(original, 1)])
    db.close()
    with StateStore(path) as store:
        assert [r['data'] for r in store._rows('SELECT data FROM messages ORDER BY seq')] == original
        assert [s.text for s in store.memory_sources('p', source_id='same')] == ['old', 'old']
        assert store.memory_history('p', ['same']) == [message, message]
