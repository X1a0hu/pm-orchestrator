"""Confirmation reuses only the host-checked, exact draft. No model or command leaves this test."""

import copy
import json
from pathlib import Path

from fastapi.testclient import TestClient
import httpx
import openai
import pytest
import yaml

from pm_orchestrator import conversation, models as m, server
from pm_orchestrator.cli import DemoRunner
from pm_orchestrator.features import FeatureSettings
from pm_orchestrator.llm import OpenAICompatibleClient


URL = '/api/projects/preview'
PLAN = '把按钮标题改成保存'
PATH = 'frontend/result.txt'
TIERS = {'tier_bindings': {'fast': {'backend': 'custom_api', 'model': 'small', 'effort': 'low'}}}


def proposal(*, qa=False):
    members = [dict(role_id='implementer', instance_id='frontend', rationale='更新文案', routing_tier='fast',
                    routing_reason='仅一处文字', task_guidance='保留原按钮事件', deliverable_owner_for=['C1'],
                    read_scope=['frontend/**'], write_scope=[PATH], allowed_commands=['npm test'])]
    if qa:
        members.append(dict(role_id='qa', instance_id='tester', rationale='核对文案', review_focus=['C1'],
                            read_only=True, allowed_commands=['npm test']))
    return dict(summary=PLAN, risk_signals=['ui_change'], selected_members=members,
                acceptance_criteria=[dict(id='C1', description='标题显示保存', verifiable_by='qa' if qa else 'frontend')])


@pytest.fixture
def setup(monkeypatch):
    monkeypatch.setenv('OPENAI_API_KEY', 'offline')
    monkeypatch.delenv('PM_AUTH_TOKEN', raising=False)
    config = dict(reply='可以实施', plan=PLAN, write_scope=[PATH], dispatch=proposal())
    log = []

    class LocalTeam(DemoRunner):
        def __init__(self, policy, workspace, harness_config, **kwargs):
            super().__init__('button', workspace, policy)
            self.harness_config = harness_config

        def close(self):
            pass

        def discussion(self, pid, role, actor, messages, schema, images, session):
            data = json.loads(messages[-1]['content'])
            log.append(('discuss', schema, data))
            if schema is conversation.Reply:
                return schema(reply='只讨论')
            return schema(**config)

        def run_pm_intake(self, **kwargs):
            log.append(('intake',))
            return super().run_pm_intake(**kwargs)

        def run_member_execution(self, **kwargs):
            order = kwargs['work_order']
            log.append(('execute', order.role_id))
            if order.role_id != 'qa':
                return super().run_member_execution(**kwargs)
            snapshot = self.workspace.compute_snapshot()
            delivery = m.Deliverable(order_id=order.order_id, instance_id=order.instance_id, role_id='qa',
                spec_version=order.spec_version, base_snapshot=snapshot, result_snapshot=snapshot,
                criteria_claimed=order.criteria_ids, summary='已验证标题')
            return delivery, [m.VerificationEvidence(evidence_id='qa-check', produced_by=order.instance_id, role_id='qa',
                project_id=order.project_id, snapshot_hash=snapshot, artifact_version=snapshot,
                criteria_ids=order.criteria_ids, passed=True, summary='标题正确', check_kind='static_inspection')]

    monkeypatch.setattr(server, 'RoutingAgentRunner', LocalTeam)
    return config, log


def create(client, **overrides):
    res = client.post('/api/projects', json=dict(project_id='preview', mode='live', workflow='plan',
        harness_config=TIERS, user_request=PLAN, sync=True) | overrides)
    assert res.status_code == 201, res.text
    return res.json()


def execute(client, plan):
    return client.post(URL + '/execute', json={'plan': plan, 'sync': True})


def test_primary_turn_through_sdk_dispatch_and_usage_ledger(tmp_path, monkeypatch):
    """Keep the actual client, coordinator, tool checks and database. Only the HTTP transport is fake."""
    monkeypatch.setenv('OPENAI_API_KEY', 'offline')
    monkeypatch.delenv('PM_AUTH_TOKEN', raising=False)
    seen = []
    dispatch = proposal()
    dispatch['selected_members'][0].update(allowed_tools=['write_file'], allowed_commands=[])

    def completion(request):
        payload = json.loads(request.content)
        seen.append(payload)
        index = len(seen)
        message = {'role': 'assistant'}
        if index == 1:
            answer = {'intent': 'answer', 'reply': '这是一个保存按钮', 'memory': '保留原交互'}
        elif index == 2:
            answer = {'intent': 'plan', 'reply': '请核对', 'plan': PLAN, 'write_scope': [PATH], 'dispatch': dispatch}
        elif index == 3:
            answer = None
            message['tool_calls'] = [{'id': 'call-1', 'type': 'function', 'function': {
                'name': 'write_file', 'arguments': json.dumps({'relative_path': PATH, 'content': '保存'})}}]
        elif index == 4:
            answer = None
        else:
            answer = {'summary': '已更新标题', 'criteria_claimed': ['C1']}
        message['content'] = json.dumps(answer, ensure_ascii=False) if answer else ''
        return httpx.Response(200, json={
            'id': f'test-{index}', 'object': 'chat.completion', 'created': 1000, 'model': payload['model'] + '-observed',
            'choices': [{'index': 0, 'message': message, 'finish_reason': 'tool_calls' if index == 3 else 'stop'}],
            'usage': {'prompt_tokens': 100, 'completion_tokens': 25, 'total_tokens': 125,
                      'prompt_tokens_details': {'cached_tokens': 0 if index == 1 else 80}}})

    def offline(config):
        sdk = openai.OpenAI(api_key='offline', base_url='https://model.invalid/v1', max_retries=0,
                            http_client=httpx.Client(transport=httpx.MockTransport(completion)))
        return OpenAICompatibleClient(config, client=sdk)

    monkeypatch.setattr(server, 'OpenAICompatibleClient', offline)
    headers = {'X-PM-History-Limit': '80'}
    with TestClient(server.create_app(tmp_path, features=FeatureSettings()), headers=headers) as client:
        first = create(client, workflow='assistant', user_request='按钮有什么用？', primary_workspace=str(tmp_path),
                       harness_config={**TIERS, 'default_model': 'coordinator'})
        assert len(seen) == 1 and first['workflow']['mode'] == 'chat'
        client.headers['X-PM-Session-Created-At'] = first['created_at']
        next_turn = client.post(URL + '/turn', json={'mode': 'assistant', 'text': PLAN, 'sync': True}).raise_for_status().json()
        draft = next_turn['workflow']['plan']
        assert draft['dispatch_preview']['routes'][0]['binding']['model'] == 'small'
        assert not (tmp_path / PATH).exists() and len(seen) == 2
        assert json.loads(seen[1]['messages'][-1]['content'])['memory'] == '保留原交互'
        outcome = execute(client, draft).raise_for_status().json()
        assert (tmp_path / PATH).read_text() == '保存'
        assert [r['model'] for r in seen] == ['coordinator'] * 2 + ['small'] * 3
        assert all(r['reasoning_effort'] == 'low' for r in seen[2:])
        assert [t['function']['name'] for t in seen[2]['tools']] == ['write_file']
        assert seen[3]['messages'][-1]['role'] == 'tool'
        assert outcome['grants'][0]['revoked_at'] and outcome['grants'][0]['allowed_tools'] == ['write_file']
        route, = [e['payload'] for e in outcome['events'] if e['event_type'] == 'work.routed']
        assert route['model'] == 'small' and route['attempt_id'] == outcome['grants'][0]['attempt_id']
        session = {'workspace': str(tmp_path), 'created_at': first['created_at']}
        data = client.post(URL + '/usage', json={**session, 'group_by': 'model'}).raise_for_status().json()
        assert {g['model']: g['calls'] for g in data['groups']} == {'coordinator-observed': 2, 'small-observed': 3}
        assert data['totals']['total_tokens'] == 625 and data['totals']['cached_input_tokens'] == 320
        assert data['totals']['cache_sample_input'] == 500 and '保留原交互' not in str(data)


@pytest.mark.parametrize('qa', [True, False])
def test_valid_dispatch_skips_duplicate_intake_and_preserves_grants_across_restart(tmp_path, setup, qa):
    config, log = setup
    config['dispatch'] = proposal(qa=qa)
    features = FeatureSettings.full() if qa else FeatureSettings()
    with TestClient(server.create_app(tmp_path, features=features)) as client:
        detail = create(client)
        plan = detail['workflow']['plan']
        assert not detail['view']['work_orders'] and not (tmp_path / PATH).exists()
        assert log[0][2]['available_tiers'] == ['fast'] and log[0][2]['independent_qa'] == qa
        preview = plan['dispatch_preview']
        assert preview['routes'][0] == dict(instance_id='frontend', source='tier', binding=TIERS['tier_bindings']['fast'])
        writer = preview['proposal']['selected_members'][0]
        assert writer['allowed_environments'] == ['isolated'] and 'run_command' in writer['allowed_tools']
        assert 'delete_file' not in writer['allowed_tools']
        if qa:
            inspector = preview['proposal']['selected_members'][1]
            assert inspector['allowed_commands'] == [] and 'run_command' not in inspector['allowed_tools']
    with TestClient(server.create_app(tmp_path, features=features)) as client:
        assert client.get(URL).json()['workflow']['plan'] == plan
        response = execute(client, plan)
        assert response.status_code == 200, response.text
        result = response.json()
        assert [call[0] for call in log] == ['discuss', 'execute'] + (['execute'] if qa else [])
        assert (tmp_path / PATH).read_text() == '保存'
        assert any(e['event_type'] == 'plan.dispatch_reused' for e in result['events'])
        grant = result['grants'][0]
        assert grant['revoked_at'] and grant['allowed_tools'] == writer['allowed_tools']
        assert grant['allowed_commands'] == ['npm test'] and grant['write_scope'] == [PATH]
        order = result['view']['work_orders'][0]
        assert order['routing_tier'] == 'fast' and order['task_guidance'] == '保留原按钮事件'
        if qa:
            assert result['view']['code_accepted'] and result['evidence']
            assert result['view']['work_orders'][1]['write_scope'] == []
        assert execute(client, plan).status_code == 409


@pytest.mark.parametrize('changes', [
    {'allowed_environments': ['production']}, {'allowed_environments': []}, {'write_scope': ['frontend/**']}, {'read_scope': ['.env']},
    {'instance_id': 'pm'}, {'role_id': 'qa'}, {'allowed_tools': ['run_command']}, {'read_only': True},
    {'read_scope': []}, {'read_scope': ['frontend/some-other-file']},
    {'allowed_commands': ['deploy now']}, {'deliverable_owner_for': ['unknown']}, {'role_id': 'uninstalled'},
    {'routing_tier': 'unconfigured'}, {'model': 'made-up-model'}, {'write_scope': ['frontend/../other']},
])
def test_incomplete_or_untrusted_advice_never_becomes_a_dispatch(tmp_path, setup, changes):
    config, log = setup
    config['dispatch']['selected_members'][0].update(changes)
    with TestClient(server.create_app(tmp_path, features=FeatureSettings())) as client:
        detail = create(client)
        plan = detail['workflow']['plan']
        assert plan['content'] == PLAN and not plan.get('dispatch_preview')
        assert not detail['view']['work_orders'] and len(log) == 1
        assert not (tmp_path / PATH).exists()


def test_custom_qa_without_write_defaults_gets_the_same_read_only_tools_in_preview_and_grant(tmp_path, setup):
    config, _ = setup
    config['dispatch'] = proposal(qa=True)
    config['dispatch']['selected_members'][1]['read_only'] = False
    roles = tmp_path / '.pm-agent/roles'
    roles.mkdir(parents=True)
    manifest = yaml.safe_load((Path(conversation.__file__).parent / 'roles/qa.yaml').read_text())
    manifest['default_write_scope'] = []
    (roles / 'qa.yaml').write_text(yaml.safe_dump(manifest))
    with TestClient(server.create_app(tmp_path, features=FeatureSettings.full())) as client:
        draft = create(client)['workflow']['plan']
        qa = draft['dispatch_preview']['proposal']['selected_members'][1]
        assert 'run_command' not in qa['allowed_tools'] and qa['allowed_commands'] == []
        outcome = execute(client, draft).raise_for_status().json()
        grant = next(item for item in outcome['grants'] if item['instance_id'] == 'tester')
        assert qa['allowed_tools'] == grant['allowed_tools'] and qa['allowed_commands'] == grant['allowed_commands']


def test_risk_or_missing_qa_and_legacy_replies_use_intake(tmp_path, setup):
    config, log = setup
    with TestClient(server.create_app(tmp_path, features=FeatureSettings.full())) as client:
        assert not create(client)['workflow']['plan'].get('dispatch_preview')  # missing QA
        for changes in [{'risk_signals': ['core_flow']}, {'change_intent': 'refactor'}]:
            config['dispatch'] = proposal(qa=True) | changes
            draft = client.post(URL + '/turn', json=dict(text=PLAN, mode='plan', sync=True)).json()['workflow']['plan']
            assert not draft.get('dispatch_preview')
        config['dispatch'] = proposal(qa=True)
        for description in ('改动鉴权流程', '重构按钮逻辑', '更改共享契约', '调整接口格式', 'update the core flow'):
            config['plan'] = description
            draft = client.post(URL + '/turn', json=dict(text=PLAN, mode='plan', sync=True)).json()['workflow']['plan']
            assert not draft.get('dispatch_preview')
        config.pop('dispatch')
        config['plan'] = PLAN
        old = client.post(URL + '/turn', json=dict(text=PLAN, mode='plan', sync=True)).json()['workflow']['plan']
        assert not old.get('dispatch_preview')
        execute(client, old).raise_for_status()
        assert ('intake',) in log


def test_preview_and_approved_context_cannot_be_swapped_before_confirmation(tmp_path, setup):
    _, log = setup
    with TestClient(server.create_app(tmp_path, features=FeatureSettings())) as client:
        detail = create(client)
        plan = detail['workflow']['plan']
        for change in ('route', 'command', 'omit'):
            bad = copy.deepcopy(plan)
            if change == 'route':
                bad['dispatch_preview']['routes'][0]['binding']['model'] = 'other'
            if change == 'command':
                bad['dispatch_preview']['proposal']['selected_members'][0]['allowed_commands'] = ['another check']
            if change == 'omit':
                del bad['dispatch_preview']
            assert execute(client, bad).status_code == 409
        session = dict(workspace=str(tmp_path), created_at=detail['created_at'])
        client.post(URL + '/harness', json={**session, 'config': {'default_model': 'replacement'}}).raise_for_status()
        assert '模型' in client.get(URL).json()['dispatch_issue']
        assert execute(client, plan).status_code == 409
        client.post(URL + '/harness', json={**session, 'config': {**TIERS, 'max_consultants': 0}}).raise_for_status()
        assert not client.get(URL).json().get('dispatch_issue')
        client.post(URL + '/harness', json={**session, 'config': TIERS}).raise_for_status()
        decision = client.post(URL + '/memory', json=dict(**session, edit=dict(action='add', kind='decision', text='使用中文'))).json()
        client.post(URL + '/memory', json=dict(**session, edit=dict(action='confirm', kind='decision',
                    item_id=decision['item_id'], version=1))).raise_for_status()
        assert '团队决策' in client.get(URL).json()['dispatch_issue']
        assert execute(client, plan).status_code == 409
        assert client.get(URL).json()['workflow']['mode'] == 'plan'
        assert not (tmp_path / PATH).exists() and len(log) == 1
        replacement = client.post(URL + '/turn', json=dict(text=PLAN, mode='plan', sync=True)).json()['workflow']['plan']
        assert replacement['dispatch_preview']['decision_refs'] == {decision['item_id']: 2}
        assert log[-1][2]['previous_members'] == [{'role_id': 'implementer', 'instance_id': 'frontend'}]
        (tmp_path / 'drift.txt').write_text('another revision')
        assert execute(client, replacement).status_code == 409
        assert not (tmp_path / PATH).exists()
