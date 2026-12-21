"""Route a single PM conversation without granting authority to model outputs or deferred messages."""

import base64
import json
from pathlib import Path

from fastapi.testclient import TestClient
import pytest
import yaml

from pm_orchestrator import conversation, models as m
from pm_orchestrator.features import FeatureSettings
from pm_orchestrator.harnesses import RoutingAgentRunner
from pm_orchestrator.llm import output_schema
from pm_orchestrator.server import create_app
from pm_orchestrator.state import StateStore
from pm_orchestrator.workspace import WorkspaceManager


URL = '/api/projects/main'


@pytest.fixture
def dialogue(monkeypatch):
    monkeypatch.setenv('OPENAI_API_KEY', 'offline')
    monkeypatch.delenv('PM_AUTH_TOKEN', raising=False)
    seen = []

    def answer(self, pid, role, actor, messages, schema, images, session):
        data = json.loads(messages[-1]['content'])
        seen.append((role, data, session, messages))
        if role != 'pm':
            if data['message'] == '请看目录' and 'chunks' not in data:
                return schema(reply='收到', memory='私有笔记', reads=[dict(path='feature.txt')])
            return schema(reply=role + ' 的建议', memory='私有笔记')
        if data['message'] == '找到文件':
            if 'file_matches' not in data:
                return schema(reply='', find_files=['END.TXT', '.env', 'ignore-me'])
            if 'chunks' not in data:
                return schema(reply='', reads=[{'path': data['file_matches'][0]}])
            return schema(reply='找到文件了')
        if data['message'] in ('请看目录', '有两个问题'):
            if 'advice' in data:
                return schema(reply='已汇总')
            return schema(reply='先说结论', consult=['ui', 'implementer', 'ui'],
                consult_questions=[dict(role_id='ui', question='排版怎么适配？'),
                                   dict(role_id='implementer', question='数据怎么加载？')])
        if not issubclass(schema, conversation.AssistantReply):
            return schema(reply='只读答复', memory='保留进度')
        intent = 'plan' if data['message'] in ('请改标题', '需要确认') else 'answer'
        return schema(reply='回答本轮问题', plan='更新标题', write_scope=['src/title.ts'], intent=intent,
                      blocking_questions=['使用哪种语言？'] if data['message'] in ('需要确认', '目标不明确') else [])

    monkeypatch.setattr(RoutingAgentRunner, 'discussion', answer)
    return seen


def create(client, *, text='如何修改标题？', max_consultants=3, **kwargs):
    res = client.post('/api/projects', json=dict(project_id='main', mode='live', workflow='assistant',
        harness_config=dict(max_consultants=max_consultants), sync=True, user_request=text) | kwargs)
    assert res.status_code == 201, res.text
    return res.json()


def talk(client, text, **kwargs):
    res = client.post(URL + '/turn', json=dict(mode='assistant', text=text, sync=True) | kwargs)
    assert res.status_code == 200, res.text
    return res.json()


def test_assistant_answers_and_drafts_without_a_router_or_implicit_authority(tmp_path, dialogue):
    with TestClient(create_app(tmp_path)) as client:
        first = create(client, primary_workspace=str(tmp_path))
        assert first['workflow']['mode'] == first['view']['status'] == 'chat'
        assert first['workflow']['plan'] is None and len(dialogue) == 1
        blocked = talk(client, '需要确认')
        assert not blocked['workflow']['plan'] and '使用哪种语言' in blocked['messages'][-1]['content']
        planned = talk(client, '请改标题')
        plan = planned['workflow']['plan']
        assert planned['view']['status'] == 'plan' and plan['revision'] == 1
        assert plan['write_scope'] == ['src/title.ts'] and not planned['view']['work_orders']
        assert len(dialogue) == 3
        for text in ('只是解释', '继续评审', '直接开工'):
            state = talk(client, text)
            assert state['workflow']['plan'] == plan and state['messages'][-1]['kind'] == 'chat'
            assert not state['view']['work_orders'] and not state['grants']
        assert client.post(URL + '/turn', json=dict(text='改标题', mode='assistant', auto_execute=True)).status_code == 400
        assert not (tmp_path / 'src').exists()


def test_completed_assistant_discussion_preserves_delivery_but_can_draft_next_revision(tmp_path, dialogue):
    with TestClient(create_app(tmp_path)) as client:
        plan = create(client, text='请改标题')['workflow']['plan']
    with StateStore(tmp_path / '.pm-agent/state.db') as db:
        conversation.confirm_plan(db, 'main', m.DraftPlan.model_validate(plan))
        db.update_project_status('main', status='completed', code_accepted=True)
    with TestClient(create_app(tmp_path)) as client:
        reply = talk(client, '说明一下')
        assert reply['view']['status'] == 'completed' and reply['view']['code_accepted']
        assert reply['workflow']['mode'] == 'execute' and reply['workflow']['plan'] == plan
        assert reply['messages'][-1]['kind'] == 'chat'
        fresh = talk(client, '请改标题')
        assert fresh['workflow']['mode'] == fresh['view']['status'] == 'plan'
        assert fresh['workflow']['plan']['revision'] == 2 and fresh['workflow']['plan']['token'] != plan['token']
        assert client.post(URL + '/execute', json={'plan': plan}).status_code == 409


@pytest.mark.parametrize('request_text', ['需要确认', '目标不明确'])
def test_an_unresolved_revision_retires_the_old_confirmation(tmp_path, dialogue, request_text):
    with TestClient(create_app(tmp_path)) as client:
        previous = create(client, text='请改标题')['workflow']['plan']
        assert talk(client, '解释一下')['workflow']['plan'] == previous
        blocked = talk(client, request_text)
        assert '使用哪种语言' in blocked['messages'][-1]['content']
        assert blocked['workflow']['plan'] is None and blocked['view']['status'] == 'chat'
        assert client.post(URL + '/execute', json={'plan': previous}).status_code == 409
        assert talk(client, '请改标题')['workflow']['plan']['revision'] == previous['revision'] + 1


def test_assistant_does_not_promote_a_repair_that_switched_to_answer(tmp_path, dialogue, monkeypatch):
    turns = []

    def incomplete(self, pid, role, actor, messages, schema, images, session):
        turns.append(json.loads(messages[-1]['content']))
        if 'incomplete_reply' not in turns[-1]:
            return schema(intent='plan', reply='需要确认范围')
        return schema(intent='answer', reply='只说明文件位置', plan='旧内容', write_scope=['src'])

    monkeypatch.setattr(RoutingAgentRunner, 'discussion', incomplete)
    with TestClient(create_app(tmp_path)) as client:
        result = create(client)
        assert len(turns) == 2 and result['workflow']['plan'] is None
        assert result['messages'][-1]['content'] == '只说明文件位置'


def test_compact_context_keeps_sources_and_only_sends_an_applicable_schema(tmp_path, dialogue):
    with TestClient(create_app(tmp_path)) as client:
        project = create(client, text='记住页面的默认筛选条件')
        note = '下一版覆盖空值行为'
        client.post(URL + '/memory', json=dict(workspace=str(tmp_path), created_at=project['created_at'],
                    edit=dict(action='add', kind='todo', text=note))).raise_for_status()
        talk(client, '继续讨论')
        payload = dialogue[-1][1]
        assert payload['original_request'] == project['view']['user_request']
        assert payload['recent'][0] == {'role': 'user', 'source_id': project['messages'][0]['message_id'], 'see': 'original_request'}
        assert payload['project_notes']['todos']['items'][0]['text'] == note and not payload['follow_up']
        assert 'available_tiers' in payload
        talk(client, '请改标题', attachments=[dict(name='note.txt', mime='text/plain', data='YWJj')])
        assert 'available_tiers' not in dialogue[-1][1]
        assert '结构化派工草稿' not in dialogue[-1][3][0]['content']
    small, full = (output_schema(schema) for schema in (conversation.AssistantReply, conversation.AssistantPlanReply))
    assert small['title'] == full['title'] == 'Reply'
    assert 'intent' in small['properties'] and 'dispatch' not in small['properties']
    assert 'dispatch' in full['properties'] and 'title' not in full['properties']['write_scope']
    assert full['$defs']['DispatchProposal']['additionalProperties'] is False


def test_assistant_cannot_replace_an_execution_or_replay_review_via_queue(tmp_path, dialogue):
    (tmp_path / 'feature.txt').write_text('workspace only')
    with TestClient(create_app(tmp_path)) as client:
        first = create(client, text='请改标题')
    with StateStore(tmp_path / '.pm-agent/state.db') as db:
        conversation.confirm_plan(db, 'main', m.DraftPlan.model_validate(first['workflow']['plan']))
        db.update_project_status('main', status='waiting_approval')
    with TestClient(create_app(tmp_path)) as client:
        response = talk(client, '请改标题')
        assert response['view']['status'] == 'waiting_approval' and dialogue[-1][1]['files'] == []
        assert response['workflow']['plan'] == first['workflow']['plan']
        values = dict(queued_id='a' * 24, workspace=str(tmp_path), created_at=first['created_at'], sync=True)
        denied = client.post(URL + '/queue', json=dict(**values, queue_action='add', mode='assistant', text='继续评审'))
        assert denied.status_code == 400 and client.get(URL).json()['pending_turns'] == []
        queued = client.post(URL + '/queue', json=dict(**values, queue_action='add', mode='assistant', text='请改标题'))
        assert queued.raise_for_status().json()['pending_turns'][0]['paused']
        assert client.post(URL + '/queue', json=dict(**values, queue_action='send', automatic=True)).status_code == 409
        result = client.post(URL + '/queue', json=dict(**values, queue_action='send', automatic=False)).json()
        assert result['view']['status'] == 'waiting_approval' and result['pending_turns'] == []
        assert not result['approval_decisions'] and not result['grants']
        assert dialogue[-1][1]['files'] == [] and result['messages'][-1]['metadata']['follow_up']


def test_status_chat_does_not_consume_snapshot_change_and_queued_assistant_can_draft_after_completion(tmp_path, dialogue):
    path = tmp_path / 'feature.txt'
    path.write_text('before')
    with TestClient(create_app(tmp_path)) as client:
        first = create(client, text='请改标题')
    plan = m.DraftPlan.model_validate(first['workflow']['plan'])
    path.write_text('after')
    current = WorkspaceManager(tmp_path).compute_snapshot()
    assert current != plan.snapshot
    with StateStore(tmp_path / '.pm-agent/state.db') as db:
        conversation.confirm_plan(db, 'main', plan)
        db.update_project_status('main', status='execution', current_snapshot=current)
    with TestClient(create_app(tmp_path)) as client:
        talk(client, '进度如何')
        talk(client, '目前在做什么')
        assert not dialogue[-1][1]['files'] and dialogue[-1][1]['changed']
        assert dialogue[-2][2] == dialogue[-1][2] != dialogue[0][2]
    with StateStore(tmp_path / '.pm-agent/state.db') as db:
        assert db.memory('main', 'pm').snapshot == plan.snapshot
        db.update_project_status('main', status='completed', code_accepted=True)
    with TestClient(create_app(tmp_path)) as client:
        values = dict(queued_id='done' * 6, workspace=str(tmp_path), created_at=first['created_at'], sync=True)
        queued = client.post(URL + '/queue', json=dict(**values, queue_action='add', mode='assistant', text='请改标题'))
        assert not queued.raise_for_status().json()['pending_turns'][0]['paused']
        result = client.post(URL + '/queue', json=dict(**values, queue_action='send', automatic=True)).raise_for_status().json()
        assert not result['pending_turns'] and result['view']['status'] == 'plan'
        assert result['workflow']['plan']['revision'] == 2 and result['workflow']['plan']['snapshot'] == current
        assert dialogue[-1][1]['files'] == ['feature.txt'] and dialogue[-1][1]['changed']
        assert dialogue[-1][1]['memory'] == '保留进度' and dialogue[-1][2] != dialogue[-2][2]
        assert not result['grants'] and not result['view']['work_orders']


@pytest.mark.parametrize('limit', [0, 1, 2, 3])
def test_consultation_cap_and_per_recipient_question(tmp_path, dialogue, limit):
    with TestClient(create_app(tmp_path, features=FeatureSettings())) as client:
        detail = create(client, text='有两个问题', max_consultants=limit)
        targets = ['ui', 'implementer'][:limit]
        assert detail['workflow']['consultants'] == targets
        assert sorted(r for r, *_ in dialogue if r != 'pm') == sorted(targets)
        assert len(dialogue) == (2 + len(targets) if targets else 1)
        assert dialogue[0][1]['max_consultants'] == limit
        for role, data, session, messages in dialogue:
            if role == 'pm':
                continue
            expected, other = (('排版怎么适配？', '数据怎么加载？') if role == 'ui' else ('数据怎么加载？', '排版怎么适配？'))
            assert data['question'] == expected and other not in str(data)
            event = next(e for e in detail['events'] if e['actor'] == role and e['event_type'] == 'consult.started')
            assert event['payload']['excerpt'] == expected
        assert '私有笔记' not in str(detail)
        assert ('consult.limited' in [e['event_type'] for e in detail['events']]) == (limit < 2)
        for invalid in (-1, 4, True, '1'):
            assert client.post(URL + '/harness', json=dict(workspace=str(tmp_path), created_at=detail['created_at'],
                               config=dict(max_consultants=invalid))).status_code == 422


def test_limited_directory_search_and_stable_prefix(tmp_path, dialogue):
    for i in range(525):
        (tmp_path / f'file-{i:04d}.txt').touch()
    (tmp_path / 'zzz-end.txt').write_text('a real answer')
    (tmp_path / '.env').write_text('SKIP=test')
    (tmp_path / '.gitignore').write_text('ignore-me.txt')
    (tmp_path / 'ignore-me.txt').touch()
    with TestClient(create_app(tmp_path)) as client:
        create(client, text='找到文件')
        assert len(dialogue) == 3
        assert len(dialogue[0][1]['files']) <= 500 and 'zzz-end.txt' not in dialogue[0][1]['files']
        assert dialogue[1][1]['file_matches'] == ['zzz-end.txt']
        assert 'a real answer' in dialogue[2][1]['chunks'][0]['numbered_content']
        assert all('ignore-me.txt' not in str(p) and '.env' not in str(p) for _, p, *_ in dialogue)
        talk(client, '还有一件事')
        first, last = dialogue[0][3], dialogue[-1][3]
        assert first[0] == last[0]
        start = first[-1]['content'].split('"execution_status"')[0]
        assert len(start) > 6000 and last[-1]['content'].startswith(start)
        assert len(str(conversation._file_index(['z' * 480 + str(i) for i in range(500)]))) <= 12000


def test_attachment_and_role_access_changes_do_not_reuse_native_context(tmp_path, dialogue):
    (tmp_path / 'feature.txt').write_text('OK')
    with TestClient(create_app(tmp_path)) as client:
        create(client, text='请看目录')
        start = dialogue[0][2]
        talk(client, '查看附件', attachments=[dict(name='note.txt', mime='text/plain', data=base64.b64encode(b'private attachment').decode())])
        attached = dialogue[-1][2]
        talk(client, '继续讨论')
        assert len({start, attached, dialogue[-1][2]}) == 3
        assert 'private attachment' not in str(dialogue[-1][1])
        roles = tmp_path / '.pm-agent' / 'roles'
        roles.mkdir(exist_ok=True)
        role = yaml.safe_load((Path(conversation.__file__).parent / 'roles/ui.yaml').read_text())
        role['requested_tools_by_phase']['planning'] = []
        (roles / 'ui.yaml').write_text(yaml.safe_dump(role))
        dialogue.clear()
        talk(client, '请看目录')
        ui = [data for r, data, *_ in dialogue if r == 'ui']
        assert len(ui) == 1 and not ui[0]['files'] and not ui[0]['memory']
        assert 'chunks' not in ui[0]
