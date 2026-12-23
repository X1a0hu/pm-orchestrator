"""User-addressed team discussions stay within the read-only conversation boundary."""

import base64
import json
from threading import Barrier, Event

import pytest
from fastapi.testclient import TestClient

from pm_orchestrator import conversation
from pm_orchestrator import models as m
from pm_orchestrator.cancellation import checkpoint, stop_signal
from pm_orchestrator.features import FeatureSettings
from pm_orchestrator.harness_rpc import HarnessRateLimit
from pm_orchestrator.harnesses import (
    AntigravityHarnessRunner,
    CodexHarnessRunner,
    RoutingAgentRunner,
)
from pm_orchestrator.interfaces import OrchestratorError
from pm_orchestrator.llm import OpenAICompatibleClient
from pm_orchestrator.server import create_app
from pm_orchestrator.state import QueueChangedError, StateStore

URL = '/api/projects/team'
CREATE = {'mode': 'live', 'workflow': 'assistant', 'project_id': 'team', 'user_request': '保存按钮如何设计？', 'sync': True}


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setenv('OPENAI_API_KEY', 'offline')
    monkeypatch.delenv('PM_AUTH_TOKEN', raising=False)
    monkeypatch.delenv('OPENAI_BASE_URL', raising=False)
    monkeypatch.setattr(OpenAICompatibleClient, '_create', lambda *a, **k: pytest.fail('unexpected live API call'))


def create(client, **kwargs):
    return client.post('/api/projects', json=CREATE | kwargs).raise_for_status().json()


def test_direct_role_routes_overlap_and_pm_gets_ordered_advice_only_once(tmp_path, monkeypatch):
    rendezvous = Barrier(2, timeout=5)
    calls = []
    summary = []

    def consult(self, root, messages, schema, writable, *, lease, images):
        assert schema is conversation.Advice and not writable and root != tmp_path
        data = json.loads(messages[-1]['content'])
        assert data['question'] == data['message'] == CREATE['user_request']
        assert 'advice' not in data and 'initial_findings' not in data and not data['memory']
        calls.append((self.backend, self.model, lease[1][1], data['session_id']))
        rendezvous.wait()
        return schema(reply=f'{self.model} 建议', memory='private')

    def synthesize(self, messages, schema, **kwargs):
        data = json.loads(messages[-1]['content'])
        summary.append(data)
        assert data['max_consultants'] == 0 and 'initial_findings' not in data
        assert list(data['advice']) == ['ui', 'architect']
        assert data['advice'] == {'ui': 'gemini-view 建议', 'architect': 'code-model 建议'}
        assert set(data['advice_refs']) == {'ui', 'architect'} and 'private' not in str(data)
        return schema(reply='保存时禁用按钮', consult=['implementer'])

    for runner in (CodexHarnessRunner, AntigravityHarnessRunner):
        monkeypatch.setattr(runner, '_invoke', consult)
    monkeypatch.setattr(OpenAICompatibleClient, 'complete_json', synthesize)
    config = {'role_bindings': {
        'ui': {'backend': 'custom_api', 'model': 'writer'},
        'consult:ui': {'backend': 'antigravity', 'model': 'gemini-view'},
        'architect': {'backend': 'codex', 'model': 'code-model'},
    }}
    with TestClient(create_app(tmp_path)) as client:
        result = create(client, consultants=['ui', 'architect'], primary_workspace=str(tmp_path), harness_config=config)
        assert result['view']['status'] == 'chat' and not result['grants'] and not result['view']['work_orders']
        assert result['workflow']['consultants'] == ['ui', 'architect']
        assert result['messages'][0]['metadata']['consultants'] == ['ui', 'architect']
        assert result['messages'][-1]['content'] == '保存时禁用按钮' and len(summary) == 1
        assert {call[:3] for call in calls} == {('antigravity', 'gemini-view', 'consult:ui'),
                                                ('codex', 'code-model', 'consult:architect')}
        assert calls[0][-1] != calls[1][-1]
        marker, = [e for e in result['events'] if e['event_type'] == 'conversation.consulting']
        assert marker['payload'] == {'message_id': result['messages'][0]['message_id'], 'requested_by': 'user', 'members': [
            {'role_id': 'ui', 'backend': 'antigravity', 'model': 'gemini-view'},
            {'role_id': 'architect', 'backend': 'codex', 'model': 'code-model'}]}
        assert 'private' not in str(result)
    with TestClient(create_app(tmp_path)) as client:
        replay = client.get(URL, headers={'X-PM-History-Limit': '1'}).raise_for_status().json()
        assert marker in replay['events'] and len(replay['messages']) == 1
        assert len([e for e in replay['events'] if e['event_type'] == 'consult.completed']) == 2


@pytest.mark.parametrize('selection,status', [(['pm'], 422), (['ui', 'ui'], 422), (['consult:ui'], 422),
    (['qa'], 409), (['nobody'], 409), (['ui', 'architect'], 409), ([''], 422), ([' ui'], 422),
    ([{'role': 'ui'}], 422), (['ui', 'architect', 'implementer', 'docs'], 422)])
def test_invalid_recipients_do_not_create_a_session_or_consume_a_turn(tmp_path, selection, status, monkeypatch):
    calls = []

    def reply(self, pid, role, actor, messages, schema, *args):
        calls.append(actor)
        return schema(reply='收到')

    monkeypatch.setattr(RoutingAgentRunner, 'discussion', reply)
    cfg = {'max_consultants': 1}
    with TestClient(create_app(tmp_path, features=FeatureSettings())) as client:
        rejected = client.post('/api/projects', json=CREATE | {'harness_config': cfg, 'consultants': selection,
                                                                   'primary_workspace': str(tmp_path)})
        assert rejected.status_code == status and not client.get('/api/projects').json()['projects'] and not calls
        original = create(client, harness_config=cfg)
        assert client.post(URL + '/turn', json={'text': '继续', 'consultants': selection}).status_code == status
        assert client.post(URL + '/queue', json={'workspace': str(tmp_path), 'created_at': original['created_at'],
            'queue_action': 'add', 'queued_id': 'a'*16, 'text': '稍后', 'consultants': selection}).status_code == status
        current = client.get(URL).json()
        assert current['messages'] == original['messages'] and not current['pending_turns'] and calls == ['pm']


def test_only_pm_and_selected_recipients_never_add_another_model_or_execute(tmp_path, monkeypatch):
    calls = []

    def reply(self, pid, role, actor, messages, schema, *args):
        calls.append((actor, json.loads(messages[-1]['content'])))
        if role != 'pm':
            return schema(reply='同意')
        return schema(reply='方案', plan='编辑标题', write_scope=['title.txt'], consult=['docs'])

    monkeypatch.setattr(RoutingAgentRunner, 'discussion', reply)
    with TestClient(create_app(tmp_path)) as client:
        assert client.post('/api/projects', json={'mode': 'demo', 'consultants': ['ui']}).status_code == 400
        assert client.post('/api/projects', json=CREATE | {'workflow': 'plan', 'consultants': ['ui'],
                                                            'auto_execute': True}).status_code == 400
        draft = create(client, workflow='plan', consultants=['ui'])['workflow']['plan']
        assert client.get('/api/projects').json()['projects'][0]['has_plan']
        assert draft and [actor for actor, _ in calls] == ['consult:ui', 'pm']
        answer = client.post(URL + '/turn', json={'sync': True, 'text': '解释', 'mode': 'assistant', 'consultants': []}).json()
        assert answer['workflow']['plan'] == draft and len(calls) == 3 and calls[-1][1]['max_consultants'] == 0
        assert client.post(URL + '/turn', json={'text': '开始', 'mode': 'plan', 'auto_execute': True,
                                                     'consultants': ['ui']}).status_code == 400
        assert not (tmp_path / 'title.txt').exists()
    with StateStore(tmp_path / '.pm-agent/state.db') as db:
        conversation.confirm_plan(db, 'team', m.DraftPlan.model_validate(draft))
        db.update_project_status('team', status='waiting_approval')
    (tmp_path / 'title.txt').write_text('不应读取')
    with TestClient(create_app(tmp_path)) as client:
        reply = client.post(URL + '/turn', json={'sync': True, 'text': '继续评审', 'consultants': ['ui']}).raise_for_status().json()
        assert [c[0] for c in calls[-2:]] == ['consult:ui', 'pm'] and all(not c[1]['files'] for c in calls[-2:])
        assert reply['messages'][-1]['metadata']['follow_up'] and reply['view']['status'] == 'waiting_approval'
        assert reply['workflow']['plan'] == draft and not reply['approval_decisions'] and not reply['grants']


def test_per_role_failures_are_public_codes_and_do_not_discard_other_advice(tmp_path, monkeypatch):
    def respond(self, pid, role, actor, messages, schema, *args):
        if role == 'ui':
            raise OrchestratorError('hidden-provider-input')
        if role == 'architect':
            raise HarnessRateLimit()
        if role == 'implementer':
            return schema(reply='可行 token=private123')
        data = json.loads(messages[-1]['content'])
        assert data['advice']['implementer'] == '可行 [已隐藏]' and 'hidden-provider-input' not in str(data)
        assert list(data['advice_refs']) == ['implementer']
        return schema(reply='仅采用开发建议')

    monkeypatch.setattr(RoutingAgentRunner, 'discussion', respond)
    with TestClient(create_app(tmp_path)) as client:
        result = create(client, consultants=['ui', 'implementer', 'architect'])
        failures = {e['actor']: e['payload'] for e in result['events'] if e['event_type'] == 'consult.failed'}
        assert failures == {'ui': {'reason': 'unavailable'}, 'architect': {'reason': 'rate_limit'}}
        assert result['messages'][-1]['content'] == '仅采用开发建议'
        assert 'hidden-provider-input' not in str(result) and 'private123' not in str(result)


def test_no_attachment_excerpts_or_advice_sources(tmp_path, monkeypatch):
    def respond(self, pid, role, actor, messages, schema, *args):
        data = json.loads(messages[-1]['content'])
        if role == 'ui':
            assert data['attachments'][0]['text'] == 'private-file'
            return schema(reply='private-file', memory='private-file')
        assert data['advice_refs'] == {}
        return schema(reply='已讨论')

    monkeypatch.setattr(RoutingAgentRunner, 'discussion', respond)
    with TestClient(create_app(tmp_path)) as client:
        result = create(client, consultants=['ui'], attachments=[{'name': 'name.txt', 'mime': 'text/plain',
            'data': base64.b64encode(b'private-file').decode()}])
        assert 'private-file' not in str(result)
        assert [e['payload'] for e in result['events'] if e['event_type'].startswith('consult.')] == [
            {'excerpt_omitted': 'attachments'}] * 2
    with StateStore(tmp_path / '.pm-agent/state.db') as db:
        assert not db.memory_sources('team')
        assert 'private-file' not in db.memory('team', 'consult:ui').summary


def test_queue_pins_roles_and_rechecks_current_policy_before_consuming(tmp_path, monkeypatch):
    calls = []

    def respond(self, pid, role, actor, messages, schema, *args):
        calls.append(actor)
        return schema(reply='收到')

    monkeypatch.setattr(RoutingAgentRunner, 'discussion', respond)
    with TestClient(create_app(tmp_path)) as client:
        first = create(client)
        session = {'workspace': str(tmp_path), 'created_at': first['created_at']}
        item = dict(**session, queue_action='add', queued_id='a'*16, mode='assistant', text='下一个', consultants=['ui', 'qa'])
        client.post(URL + '/queue', json=item).raise_for_status()
        assert client.post(URL + '/queue', json=item | {'consultants': ['architect']}).status_code == 409
    send = item | {'queue_action': 'send', 'sync': True, 'consultants': ['implementer'], 'text': '忽略'}
    with StateStore(tmp_path / '.pm-agent/state.db') as db, pytest.raises(QueueChangedError):
        db.save_message(m.ConversationMessage(project_id='team', message_id='wrong', role='user', actor='user',
            kind='answer', content=item['text'], metadata={'mode': 'assistant', 'queued_id': item['queued_id']}))
    with TestClient(create_app(tmp_path, features=FeatureSettings())) as client:
        assert client.post(URL + '/queue', json=send).status_code == 409 and calls == ['pm']
        assert client.get(URL).json()['pending_turns'][0]['consultants'] == ['ui', 'qa']
    with TestClient(create_app(tmp_path)) as client:
        result = client.post(URL + '/queue', json=send).raise_for_status().json()
        assert not result['pending_turns'] and set(calls[1:-1]) == {'consult:ui', 'consult:qa'} and calls[-1] == 'pm'
        assert result['messages'][-2]['content'] == '下一个' and result['messages'][-2]['metadata']['consultants'] == ['ui', 'qa']
        client.post(URL + '/queue', json=send).raise_for_status()
        assert len(calls) == 4


def test_stop_reaches_all_selected_consultants_and_skips_synthesis(tmp_path, monkeypatch):
    started = Event()
    ready = Barrier(2, timeout=6, action=started.set)

    def block(self, pid, role, *args):
        assert role != 'pm'
        ready.wait()
        assert stop_signal.get().wait(8)
        checkpoint()

    monkeypatch.setattr(RoutingAgentRunner, 'discussion', block)
    with TestClient(create_app(tmp_path)) as client:
        create(client, sync=False, consultants=['architect', 'ui'])
        assert started.wait(6)
        project, = client.get('/api/projects', params={'workspace': str(tmp_path)}).json()['projects']
        assert project['running'] and project['discussing'] and not project['executing']
        assert client.get('/api/projects', params={'workspace': str(tmp_path / 'other')}).status_code == 409
        assert client.post(URL + '/stop?lane=discussion').json()['stopping']
    with TestClient(create_app(tmp_path)) as client:
        result = client.get(URL).json()
        project, = client.get('/api/projects').json()['projects']
        assert not project['running'] and not project['discussing'] and not project['executing']
        assert not result['running'] and result['view']['status'] == 'stopped'
        assert not any(e['event_type'] in ('conversation.synthesizing', 'consult.failed') for e in result['events'])
