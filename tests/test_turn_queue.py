"""Pending chat and draft messages survive restarts and concurrent clients."""

import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest
from fastapi.testclient import TestClient

from pm_orchestrator import conversation, models as m, server
from pm_orchestrator.interfaces import OrchestratorError
from pm_orchestrator.state import QueueChangedError, StateStore
from test_live_messages import frames
from test_mvp_workflow import URL, start_mvp, team as team


def queued(detail, nonce, text='remember'):
    return dict(queue_action='add', workspace=detail['workspace_path'], created_at=detail['created_at'],
                queued_id=nonce * 16, text=text, mode='chat')


def test_queue_survives_restart_and_receipts_are_idempotent(tmp_path, team):
    with TestClient(server.create_app(tmp_path)) as client:
        start_mvp(client)
        detail = client.get(URL).json()
        a, b = queued(detail, 'a'), queued(detail, 'b', 'another')
        for message in [a, b, a]:
            client.post(URL + '/queue', json=message).raise_for_status()
        assert client.post(URL + '/queue', json={**a, 'text': 'replacement'}).status_code == 409
        assert client.post(URL + '/queue', json={**b, 'queue_action': 'send'}).status_code == 409
        client.post(URL + '/stop?lane=discussion').raise_for_status()
        assert all(item['paused'] for item in client.get(URL).json()['pending_turns'])
    with TestClient(server.create_app(tmp_path)) as client:
        queue = client.get(URL).json()['pending_turns']
        assert [m['text'] for m in queue] == ['remember', 'another']
        body = dict(a, queue_action='send', sync=True, text='ignored')
        for _ in range(2):
            delivery = client.post(URL + '/queue', json=body)
            delivery.raise_for_status()
        assert len([msg for msg in delivery.json()['messages'] if msg['metadata'].get('queued_id') == a['queued_id']]) == 1
        assert len([p for p in team.prompts if p.get('message') == 'remember']) == 1
        assert client.post(URL + '/queue', json=a).json()['pending_turns'] == queue[1:]
        assert not client.post(URL + '/queue', json={**b, 'queue_action': 'cancel'}).json()['pending_turns']
        assert not client.post(URL + '/queue', json=b).json()['pending_turns']
    with StateStore(tmp_path / '.pm-agent/state.db') as store:
        for action in ('trash', 'purge'):
            store.change_session('mvp', action, created_at=a['created_at'])
        assert not store.pending_turns('mvp')


@pytest.mark.parametrize('change,status', [({'auto_execute': True}, 422), ({'resume': True}, 422),
    ({'approved': True}, 422), ({'deliver': True}, 422), ({'attachments': []}, 422),
    ({'automatic': True}, 422), ({'automatic': 'false'}, 422),
    ({'text': '请继续评审'}, 400), ({'created_at': 'old'}, 409), ({'workspace': '/other'}, 409)])
def test_queue_excludes_control_actions_and_wrong_session(tmp_path, team, change, status):
    with TestClient(server.create_app(tmp_path)) as client:
        start_mvp(client)
        detail = client.get(URL).json()
        result = client.post(URL + '/queue', json={**queued(detail, 'n'), **change})
        assert result.status_code == status
        assert not client.get(URL).json()['pending_turns']
        assert not team.building.is_set()


def test_idle_queue_updates_replay_without_text_or_duplicate_events(tmp_path, team):
    with TestClient(server.create_app(tmp_path)) as client:
        start_mvp(client)
        detail = client.get(URL).json()
        a, b = queued(detail, 'a', 'private draft'), queued(detail, 'b', 'second private draft')
        for item in (a, b, dict(a, queue_action='pause'), dict(b, queue_action='cancel')):
            for _ in range(2):
                client.post(URL + '/queue', json=item).raise_for_status()
        client.post(URL + '/stop?lane=discussion').raise_for_status()
        assert client.post(URL + '/queue', json=dict(a, queue_action='send', automatic=True)).status_code == 409
        assert not any(p.get('message') == a['text'] for p in team.prompts)
    with TestClient(server.create_app(tmp_path)) as client:
        cursor = detail['events'][-1]['seq']
        stream = client.get(URL + '/events/stream', params=dict(once=True, after_seq=cursor,
                                                                after_message_seq=len(detail['messages'])))
        changes = [json.loads(f['data']) for f in frames(stream.text.splitlines()) if f['event'] == 'project_event']
        assert 'private draft' not in stream.text
        assert [e['seq'] for e in changes] == list(range(cursor + 1, cursor + 5))
        assert all(e['event_type'] == 'queue.changed' and e['actor'] == 'system' for e in changes)
        assert [e['payload'] for e in changes] == [dict(action='add', queued_id=a['queued_id']),
            dict(action='add', queued_id=b['queued_id']), dict(action='pause'), dict(action='cancel', queued_id=b['queued_id'])]
        assert client.get(URL).json()['pending_turns'][0]['paused']
        result = client.post(URL + '/queue', json=dict(a, queue_action='send', automatic=False, sync=True))
        result.raise_for_status()
        sent, = [e for e in result.json()['events'] if e['seq'] > cursor + 4 and e['event_type'] == 'queue.changed']
        assert sent['payload'] == dict(action='sent', queued_id=a['queued_id'])
        assert a['text'] not in json.dumps(sent)


@pytest.mark.parametrize('action', ['pause', 'cancel'])
def test_autosend_racing_another_tab_does_not_start_a_discussion(tmp_path, team, monkeypatch, action):
    admitted, proceed = Event(), Event()
    original = StateStore.save_message

    def delay_claim(store, message):
        if message.metadata.get('queue_automatic'):
            admitted.set()
            assert proceed.wait(8)
        return original(store, message)

    monkeypatch.setattr(StateStore, 'save_message', delay_claim)
    with TestClient(server.create_app(tmp_path)) as client, ThreadPoolExecutor() as pool:
        start_mvp(client)
        before = client.get(URL).json()
        a, b = queued(before, 'a'), queued(before, 'b', 'next')
        client.post(URL + '/queue', json=a).raise_for_status()
        send = dict(a, queue_action='send', sync=True, automatic=True)
        pending = pool.submit(client.post, URL + '/queue', json=send)
        try:
            assert admitted.wait(5)
            assert client.post(URL + '/queue', json=send).status_code == 409
            client.post(URL + '/queue', json=dict(a, queue_action=action)).raise_for_status()
            client.post(URL + '/queue', json=b).raise_for_status()
            client.post(URL + '/queue', json=dict(a, queue_action=action)).raise_for_status()
        finally:
            proceed.set()
        assert pending.result(timeout=5).status_code == 409
        after = client.get(URL).json()
        assert after['messages'] == before['messages'] and after['workflow'] == before['workflow']
        assert after['view'] == before['view'] and not after['discussing']
        assert not any(p.get('message') == a['text'] for p in team.prompts)
        assert [row['paused'] for row in after['pending_turns']] == ([True, False] if action == 'pause' else [False])
        assert all(e['event_type'] == 'queue.changed' for e in after['events'][len(before['events']):])
        if action == 'pause':
            assert client.post(URL + '/queue', json=send).status_code == 409
            client.post(URL + '/queue', json=dict(send, automatic=False)).raise_for_status()
        for _ in range(2):
            client.post(URL + '/queue', json=dict(b, queue_action='send', automatic=True, sync=True)).raise_for_status()
        assert len([p for p in team.prompts if p.get('message') == 'next']) == 1


def test_receipt_and_event_are_atomic_and_observers_only_see_commits(tmp_path):
    seen = []
    path = tmp_path / 'state.db'
    with StateStore(path) as writer, StateStore(path) as reader:
        writer.create_project('p', 'request', '')
        created = writer.get_project_meta('p')['created_at']
        item = m.QueuedTurn(queued_id='x' * 16, text='sensitive', mode='chat')
        message = m.ConversationMessage(message_id='message', project_id='p', actor='user', role='user',
            kind='answer', content=item.text, metadata=dict(queued_id=item.queued_id, mode='chat'))

        def observe(event):
            seen.append((event, reader.pending_turns('p'), reader.list_messages('p')))

        writer.add_event_listener(observe)
        writer.queue_turn('p', created, item.queued_id, item)
        writer._db.execute("""CREATE TRIGGER fail_event BEFORE INSERT ON events
                              BEGIN SELECT RAISE(ABORT,'event failed'); END""")
        for action in (lambda: writer.pause_queue('p'), lambda: writer.queue_turn('p', created, item.queued_id, None),
                       lambda: writer.save_message(message)):
            with pytest.raises(OrchestratorError, match='event failed'):
                action()
            assert reader.pending_turns('p') == [item] and not reader.list_messages('p') and len(seen) == 1
        writer._db.execute('DROP TRIGGER fail_event')
        writer.save_message(message)
        with pytest.raises(QueueChangedError):
            reader.save_message(message)
        added, sent = reader.list_events('p')
        assert seen == [(added, [item], []), (sent, [], [message])]


def test_confirmation_pauses_old_queue_and_late_plan_before_async_execution(tmp_path, team):
    with TestClient(server.create_app(tmp_path)) as client:
        plan = start_mvp(client)
        before = client.get(URL).json()
        draft = dict(queued(before, 'a', 'earlier idea'), mode='plan')
        old_chat = queued(before, 'b', 'old chat')
        for body in (draft, old_chat):
            client.post(URL + '/queue', json=body).raise_for_status()
        assert client.post(URL + '/execute', json=dict(plan=dict(plan, token='invalid'))).status_code == 409
        assert not any(q['paused'] for q in client.get(URL).json()['pending_turns'])
        try:
            accepted = client.post(URL + '/execute', json=dict(plan=plan))
            assert accepted.status_code == 202 and accepted.json()['workflow']['mode'] == 'execute'
            assert [q['paused'] for q in accepted.json()['pending_turns']] == [True, True]
            assert team.building.wait(5)
            for body in (dict(queued(before, 'c', 'late draft'), mode='plan'), queued(before, 'd', 'new follow-up')):
                client.post(URL + '/queue', json=body).raise_for_status()
            assert [q['paused'] for q in client.get(URL).json()['pending_turns']] == [True, True, True, False]
        finally:
            team.release.set()
    with TestClient(server.create_app(tmp_path)) as client:
        result = client.get(URL).json()
        assert result['view']['status'] == 'completed' and result['workflow']['plan'] == plan
        pauses = [e['seq'] for e in result['events'] if e['event_type'] == 'queue.changed' and e['payload']['action'] == 'pause']
        assert len(pauses) == 1 and pauses[0] < next(e['seq'] for e in result['events'] if e['event_type'] == 'plan.confirmed')
        send = dict(draft, queue_action='send', automatic=True, sync=True)
        assert client.post(URL + '/queue', json=send).status_code == 409
        assert client.get(URL).json()['workflow'] == result['workflow']
        assert not any(p.get('message') == draft['text'] for p in team.prompts)
        manual = client.post(URL + '/queue', json=dict(send, automatic=False)).raise_for_status().json()
        assert manual['workflow']['mode'] == 'plan' and manual['workflow']['revision'] == plan['revision'] + 1
        assert [q['paused'] for q in manual['pending_turns']] == [True, True, False]


def test_confirmation_rollback_and_concurrent_add_share_the_execution_boundary(tmp_path):
    path = tmp_path / 'state.db'
    with StateStore(path) as store, StateStore(path) as other, ThreadPoolExecutor() as pool:
        store.create_project('p', 'task', 'candidate')
        created = store.get_project_meta('p')['created_at']
        plan = m.DraftPlan(revision=1, token='one-use', snapshot='candidate', content='approved', write_scope=['src'])
        store.save_workflow('p', m.Workflow(mode='plan', revision=1, plan=plan, follow_up='keep task'))
        store.update_project_status('p', status='plan')
        item = m.QueuedTurn(queued_id='q' * 16, text='old draft', mode='plan')
        store.queue_turn('p', created, item.queued_id, item)
        observed = []
        store.add_event_listener(lambda e: observed.append((e, other.get_project_detail('p'))))
        store._db.execute("""CREATE TRIGGER fail_pause BEFORE INSERT ON events
                             BEGIN SELECT RAISE(ABORT,'pause failed'); END""")
        with pytest.raises(OrchestratorError, match='pause failed'):
            conversation.confirm_plan(store, 'p', plan)
        before = other.get_project_detail('p')
        assert before.view.status == before.workflow.mode == 'plan' and before.pending_turns == [item] and not observed
        store._db.execute('DROP TRIGGER fail_pause')
        late = item.model_copy(update={'queued_id': 'z' * 16})
        enqueue = pool.submit(other.queue_turn, 'p', created, late.queued_id, late)
        conversation.confirm_plan(store, 'p', plan)
        enqueue.result(timeout=5)
        (event, visible), = observed
        assert event.payload == {'action': 'pause'} and visible.workflow.mode == 'execute'
        assert visible.view.status == 'planning' and visible.workflow.follow_up == 'keep task'
        assert all(q.paused for q in visible.pending_turns)
        assert [q.paused for q in store.pending_turns('p')] == [True, True]
        with pytest.raises(OrchestratorError, match='计划已变更'):
            conversation.confirm_plan(other, 'p', plan)
        with pytest.raises(QueueChangedError, match='暂停'):
            other.save_message(m.ConversationMessage(message_id='old', project_id='p', actor='user', role='user',
                kind='answer', content=item.text, metadata=dict(queued_id=item.queued_id, mode='plan', queue_automatic=True)))
        assert not store.list_messages('p')
