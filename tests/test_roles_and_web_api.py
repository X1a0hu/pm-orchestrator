import json
import socket
import sqlite3
import threading
import time
from contextlib import closing

import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient

from pm_orchestrator import demo_team, models as m, server as web_api
from pm_orchestrator.agent_runner import AgentRunner, _phase_for
from pm_orchestrator.cli import DEMO_REQUESTS, DemoRunner, main
from pm_orchestrator.interfaces import LLMChatResponse, OrchestratorError, PolicyViolationError, ToolCallRequest
from pm_orchestrator.orchestrator import PMOrchestrator
from pm_orchestrator.policy import PolicyEngine
from pm_orchestrator.registry import RoleRegistry
from pm_orchestrator.server import create_app
from pm_orchestrator.state import StateStore
from pm_orchestrator.workspace import WorkspaceManager, in_scope


ROLES = {'pm', 'implementer', 'qa', 'devops', 'architect', 'ui', 'security', 'docs'}


def system(path, store, scenario):
    workspace, policy = WorkspaceManager(path), PolicyEngine()
    return PMOrchestrator(RoleRegistry.load_default(), store, policy, workspace, DemoRunner(scenario, workspace, policy))


def test_security_tools_scope_and_snapshot_provenance(tmp_path):
    registry, policy, workspace = RoleRegistry.load_default(), PolicyEngine(), WorkspaceManager(tmp_path)
    assert {r.id for r in registry.list_roles()} == ROLES
    role = registry.get('security')
    assert role.default_write_scope == [] and role.phases == ['planning', 'verification']
    workspace.write_file('auth/config', 'default=deny', write_scope=['auth'])
    spec = demo_team.synthesize(demo_team.intake('p', '权限检查'), 2)
    order = m.WorkOrder(order_id='order', project_id='p', instance_id='security', role_id=role.id, title='复核',
        goal='核对配置', spec_version=2, base_snapshot=workspace.compute_snapshot(), criteria_ids=['AC2'],
        allowed_tools=['list_files', 'write_file'])
    assert _phase_for(role, order) == m.Phase.VERIFICATION
    assert policy.resolve_effective_tools(role, m.Phase.VERIFICATION, order) == ['list_files']
    with pytest.raises(PolicyViolationError):
        policy.check_operation(project_id='p', work_order=order, role=role, tool_name='write_file',
                               operation='write', target_environment='isolated', artifact_version='x')
    with pytest.raises(PolicyViolationError):
        workspace.write_file('auth/config', 'x', write_scope=order.write_scope)

    class Reader:
        def chat_with_tools(self, messages, tools, **kwargs):
            assert {tool['function']['name'] for tool in tools} == ({'read_file'} if 'read_file' in order.allowed_tools else {'list_files'})
            if messages[-1]['role'] == 'tool':
                return LLMChatResponse(content='检查完成')
            if 'read_file' in order.allowed_tools:
                return LLMChatResponse(tool_calls=[ToolCallRequest(id='read', name='read_file', arguments={'relative_path': 'auth/config'})])
            return LLMChatResponse(tool_calls=[ToolCallRequest(id='read', name='list_files', arguments={})])

        def complete_json(self, messages, schema, **kwargs):
            return schema(summary='检查清单', verification_passed=True, criteria_claimed=['AC2'])

    delivery, evidence = AgentRunner(Reader(), policy, workspace).run_member_execution(spec=spec, work_order=order, role=role)
    assert delivery.changed_files == [] and not evidence[0].passed  # File names cannot prove static review.
    order.allowed_tools = ['read_file']
    delivery, evidence = AgentRunner(Reader(), policy, workspace).run_member_execution(spec=spec, work_order=order, role=role)
    assert delivery.changed_files == [] and evidence[0].passed
    assert evidence[0].role_id == 'security' and evidence[0].snapshot_hash == delivery.result_snapshot


def test_out_of_scope_change_routes_readonly_security_review(tmp_path, monkeypatch):
    with StateStore(':memory:') as store:
        pm = system(tmp_path, store, 'button')
        original = pm.runner.run_member_execution

        def unexpected_change(**kwargs):
            if kwargs['role'].id == 'implementer':
                (tmp_path / 'auth').mkdir()
                (tmp_path / 'auth/config').write_text('unexpected')
            return original(**kwargs)

        monkeypatch.setattr(pm.runner, 'run_member_execution', unexpected_change)
        view = pm.start_project(DEMO_REQUESTS['button'], project_id='p')
        source, security = view.work_orders
        assert view.status == source.status == 'blocked' and 'auth/config' in source.blocked_reason
        assert security.instance_id == f'security@{source.order_id}' and security.write_scope == []
        assert set(security.allowed_tools) == {'read_file', 'list_files'}
        assert any(e.role_id == 'security' and e.snapshot_hash == view.current_snapshot for e in store.list_evidence('p'))


def test_full_team_negotiation_verification_and_iteration(tmp_path):
    with StateStore(':memory:') as store:
        pm = system(tmp_path, store, 'full_team')
        view = pm.start_project(DEMO_REQUESTS['full_team'], project_id='p', interactive=True)
        assert view.status == 'clarifying' and not view.work_orders and not store.list_specs('p')
        assert store.list_messages('p')[-1].metadata['questions'] == demo_team.QUESTIONS
        view = pm.answer_and_resume('p', ' 普通成员只读，更新接口文档与 CHANGELOG。 ', responder='负责人')
        detail = store.get_project_detail('p')
        assert view.status == 'completed' and view.code_accepted
        assert detail.brief.assumptions == ['用户澄清：普通成员只读，更新接口文档与 CHANGELOG。'] and not detail.brief.open_questions
        assert next(msg for msg in detail.messages if msg.kind == 'answer').actor == '负责人'
        assert '## v2' in (tmp_path / 'CHANGELOG.md').read_text(encoding='utf-8')
        assert {r.role_id for r in detail.spec_reviews['1'] if r.clause_feedbacks[0].decision == 'object'} == {'ui', 'security'}
        assert [s.version for s in detail.specs] == [1, 2] and detail.specs[-1].status == 'locked'
        assert len(detail.spec_reviews['2']) == 7 and all(r.clause_feedbacks[0].decision == 'approve' for r in detail.spec_reviews['2'])
        writers = {o.order_id for o in view.work_orders if o.instance_id in demo_team.FILES}
        for order in view.work_orders:
            if order.order_id in writers:
                path = demo_team.FILES[order.instance_id]
                assert in_scope(path, order.write_scope) and (tmp_path / path).is_file()
            else:
                assert set(order.dependencies) == writers
        assert {e.role_id for e in detail.evidence if e.passed and e.snapshot_hash == view.current_snapshot} == {'security', 'qa'}
        updated = pm.iterate('p', '更新权限页反馈文案')
        assert updated.status == 'completed' and updated.current_spec_version == 3 and updated.current_snapshot != view.current_snapshot
        assert '更新权限页反馈文案' in (tmp_path / 'CHANGELOG.md').read_text(encoding='utf-8')
        assert {e.role_id for e in store.list_evidence('p', only_fresh=True, snapshot_hash=updated.current_snapshot)} == {'security', 'qa'}
        assert {'request', 'status', 'answer', 'question', 'spec_update', 'iteration', 'review_summary'} <= {x.kind for x in store.list_messages('p')}


def test_waiting_user_decision_resumes_next_spec(tmp_path, monkeypatch):
    with StateStore(':memory:') as store:
        pm = system(tmp_path, store, 'contract')
        synthesize = pm.runner.run_pm_synthesize_spec

        def decision_needed(**kwargs):
            spec = synthesize(**kwargs)
            if spec.version <= 2:
                spec.user_decisions_needed = ['空列表是否返回 200？']
            return spec

        monkeypatch.setattr(pm.runner, 'run_pm_synthesize_spec', decision_needed)
        pm.start_project(DEMO_REQUESTS['contract'], project_id='p')
        detail = store.get_project_detail('p')
        assert detail.view.status == 'waiting_user' and detail.current_step == 3
        assert detail.awaiting_input == {'type': 'spec_decision', 'questions': ['空列表是否返回 200？'], 'blocked_reason': detail.specs[-1].blocked_reason}
        assert detail.messages[-1].kind == 'decision_needed'
        assert pm.answer_and_resume('p', '返回 200').status == 'completed'
        assert store.get_latest_spec('p').version == 3 and store.get_latest_spec('p').status == 'locked'
        assert all('用户拍板决策：返回 200' in p.design_summary for p in store.list_proposals('p'))
        assert next(e for e in store.list_events('p') if e.event_type == 'user.answered').payload['stage'] == 'planning'
        before = store.list_messages('p')
        with pytest.raises(OrchestratorError, match='当前项目'):
            pm.answer_and_resume('p', '重复')
        assert store.list_messages('p') == before


def test_legacy_database_backfill_order_and_post_commit_listeners(tmp_path):
    path = tmp_path / 'state.db'
    event = m.ProjectEvent(project_id='old', event_type='project.started', actor='pm', seq=1)
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript('''CREATE TABLE projects(project_id TEXT PRIMARY KEY,user_request TEXT NOT NULL,status TEXT NOT NULL DEFAULT 'created',
            current_snapshot TEXT NOT NULL,code_accepted INTEGER NOT NULL DEFAULT 0,deployed_to_production INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE events(project_id TEXT,seq INTEGER,data TEXT, PRIMARY KEY(project_id,seq));
            INSERT INTO projects VALUES('old','旧项目','created','snapshot',0,0);''')
        db.execute('INSERT INTO events VALUES(?,?,?)', ('old', 1, event.model_dump_json()))
    with StateStore(path) as store, closing(sqlite3.connect(path)) as observer:
        old = store.list_projects()[0]
        assert old.mode == 'live' and old.created_at == old.updated_at == event.created_at
        store.create_project('new', '项目', 'snapshot')
        store.set_project_meta('new', mode='demo', demo_scenario='button')
        assert store.list_projects()[0].project_id == 'new'
        calls = []

        def listener(saved):
            calls.append(observer.execute('SELECT max(seq) FROM events WHERE project_id=?', (saved.project_id,)).fetchone()[0])
            raise RuntimeError('listener failed')

        store.add_event_listener(listener)
        assert store.append_event(event).seq == 2
        store.remove_event_listener(listener)
        assert store.append_event(event).seq == 3
        assert calls == [2] and [e.seq for e in store.list_events_after('old', 1)] == [2, 3]
        assert store.list_projects()[0].project_id == 'old'
        store.save_message(m.ConversationMessage(message_id='m', project_id='new', actor='pm', role='pm', kind='status', content='立项'))
        assert store.list_projects()[0].project_id == 'new'
        store.update_project_status('old', status='blocked')
        assert store.list_projects()[0].current_step == 3


def test_config_roles_cors_and_live_validation(tmp_path, monkeypatch):
    for name in ('OPENAI_API_KEY', 'OPENAI_BASE_URL', 'OPENAI_MODEL'):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv('PM_CORS_ORIGINS', 'http://localhost:3000')
    env = tmp_path / 'config.env'
    with TestClient(create_app(tmp_path, env_file=env, static_dir=tmp_path / 'missing')) as client:
        assert client.get('/api/health').json() == {'status': 'ok', 'workspace': str(tmp_path.resolve()),
                                                    'version': web_api.__version__}
        assert client.get('/').json()['message'] and client.get('/api/projects').json() == {'projects': []}
        config = client.get('/api/config').json()
        assert config['llm'] == {'configured': False, 'provider_mode': 'unconfigured', 'base_url': None, 'model': 'gpt-4.1-mini'}
        assert [s['id'] for s in config['demo_scenarios']] == list(DEMO_REQUESTS)
        assert [s['id'] for s in config['demo_scenarios'] if s['supports_interactive']] == ['full_team']
        assert {r['id'] for r in client.get('/api/roles').json()['roles']} == ROLES
        for origin in ('http://localhost:5173', 'http://127.0.0.1:5173', 'http://localhost:3000'):
            result = client.options('/api/projects', headers={'Origin': origin, 'Access-Control-Request-Method': 'POST'})
            assert result.headers['Access-Control-Allow-Origin'] == origin
        for body in ({'mode': 'live'}, {'demo_scenario': 'unknown'}, {'project_id': '../outside'}):
            assert client.post('/api/projects', json=body).status_code == 400
        result = client.post('/api/projects', json={'mode': 'live', 'user_request': '启动项目'})
        assert result.status_code == 400 and 'OPENAI_API_KEY' in result.json()['detail']
        assert client.get('/api/projects').json() == {'projects': []}
        assert client.get('/api/projects/missing').status_code == client.get('/api/projects/missing/events/stream').status_code == 404
        env.write_text('OPENAI_API_KEY=example-credential\n', encoding='utf-8')
        assert client.get('/api/config').json()['llm']['provider_mode'] == 'openai_official'
        monkeypatch.setenv('OPENAI_BASE_URL', 'https://user:private@compatible.example/v1?token=query-secret')
        public = client.get('/api/config')
        assert public.json()['llm'] == {'provider_mode': 'openai_compatible', 'configured': True,
                                        'base_url': 'https://compatible.example/v1', 'model': 'gpt-4.1-mini'}
        assert all(s not in public.text for s in ('api_key', 'private', 'example-credential', 'query-secret'))


def test_http_persistence_answer_approval_iteration_and_sse_replay(tmp_path):
    with TestClient(create_app(tmp_path)) as client:
        create = client.post('/api/projects', json={'project_id': 'team', 'sync': True})
        assert create.status_code == 201
        team = create.json()
        assert team['mode'] == 'demo' and team['demo_scenario'] == 'full_team'
        assert team['current_step'] == 2 and team['awaiting_input'] == {'type': 'clarification', 'questions': demo_team.QUESTIONS}
        assert not team['running'] and team['view']['user_request'] == DEMO_REQUESTS['full_team']
        assert client.post('/api/projects', json={'project_id': 'team'}).status_code == 409
        assert client.post('/api/projects/team/answer', json={'answer': ' '}).status_code == 400
        assert client.post('/api/projects/team/iterate', json={'feedback': '调整文案'}).status_code == 400
        release = client.post('/api/projects', json={'project_id': 'release', 'demo_scenario': 'devops', 'sync': True}).json()
        pending = release['view']['pending_approvals'][0]
        assert release['current_step'] == 4 and release['awaiting_input'] == {'type': 'approval', 'approval_ids': [pending['approval_id']]}
        message = next(msg for msg in release['messages'] if msg['kind'] == 'approval_request')
        for key in ('approval_id', 'operation', 'target_environment', 'artifact_version', 'impact', 'rollback_plan'):
            assert message['metadata'][key] == pending[key]
        summaries = client.get('/api/projects').json()['projects']
        assert [(p['project_id'], p['pending_approval_count']) for p in summaries] == [('release', 1), ('team', 0)]
        assert summaries[0]['work_order_counts']['blocked'] == 1 and 'devops' in summaries[0]['active_roles']

    with TestClient(create_app(tmp_path)) as client:
        res = client.post('/api/projects/team/answer', json={'answer': '仅管理员，可更新文档', 'sync': True})
        assert res.status_code == 200
        done = res.json()
        assert done['view']['code_accepted'] and done['current_step'] == 5 and done['awaiting_input'] is None
        assert done['spec_reviews'].keys() == {'1', '2'} and not done['running']
        assert client.post('/api/projects/team/answer', json={'answer': '重复'}).status_code == 400
        assert client.post('/api/projects/team/iterate', json={'feedback': '  '}).status_code == 400
        assert client.post('/api/projects/team/iterate', json={'feedback': '更新样式', 'sync': True}).json()['view']['current_spec_version'] == 3
        approval = client.post(f"/api/projects/release/approvals/{pending['approval_id']}", json={'approved': True, 'approver': '发布负责人', 'sync': True})
        assert approval.status_code == 200
        detail = approval.json()
        assert detail['view']['deployed_to_production'] and detail['external_operations'][0]['status'] == 'confirmed_succeeded'
        assert next(msg for msg in detail['messages'] if msg['kind'] == 'approval_decision')['actor'] == 'local-owner'
        assert detail['approval_decisions'][0]['approved']
        compressed = client.get('/api/projects/release', headers={'Accept-Encoding': 'gzip'})
        assert compressed.headers['content-encoding'] == 'gzip' and compressed.json() == detail
        plain = client.get('/api/projects/release', headers={'Accept-Encoding': 'identity'})
        assert 'content-encoding' not in plain.headers and plain.json() == detail
        events = detail['events']
        after = events[-4]['seq']
        stream = client.get(f'/api/projects/release/events/stream?after_seq={after}&once=true')
        assert 'content-encoding' not in stream.headers
        assert stream.headers['content-type'].startswith('text/event-stream')
        assert stream.headers['cache-control'] == 'no-cache' and stream.headers['x-accel-buffering'] == 'no'
        frames = stream.text.strip().split('\n\n')
        for frame, event in zip(frames[:-1], events[-3:], strict=True):
            tag, seq, data = frame.splitlines()
            assert tag == 'event: project_event' and seq == f"id: {event['seq']}" and json.loads(data[6:]) == event
        assert json.loads(frames[-1].splitlines()[1][6:]) == {
            'project_id': 'release', 'status': 'completed', 'running': False, 'current_step': 5,
            'executing': False, 'discussing': False}
        resumed = client.get('/api/projects/release/events/stream?once=true', headers={'Last-Event-ID': str(events[-1]['seq'])})
        assert resumed.text.startswith('event: project_state')
    assert (tmp_path / '.pm-agent/demos/team/frontend/matrix.json').is_file()
    assert (tmp_path / '.pm-agent/demos/release/frontend/result.txt').is_file()
    assert not (tmp_path / 'frontend').exists()


def wait_idle(client, pid):
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        detail = client.get(f'/api/projects/{pid}').json()
        if not detail['running']:
            return detail
        time.sleep(0.01)
    pytest.fail('后台项目未按期结束')


def test_async_admission_parallel_projects_and_background_error(tmp_path, monkeypatch):
    entered, finish = threading.Event(), threading.Event()
    original = DemoRunner.run_pm_intake

    def intake(self, **kwargs):
        if kwargs['project_id'] == 'busy':
            entered.set()
            assert finish.wait(10)
            raise RuntimeError('simulated failure')
        return original(self, **kwargs)

    monkeypatch.setattr(DemoRunner, 'run_pm_intake', intake)
    with TestClient(create_app(tmp_path)) as client:
        try:
            start = client.post('/api/projects', json={'project_id': 'busy'})
            assert start.status_code == 202 and start.json()['running'] and start.json()['view']['status'] == 'created'
            assert entered.wait(5) and client.get('/api/projects/busy').json()['running']
            for path, body in [('answer', {'answer': '回答'}), ('approvals/missing', {'approved': False, 'approver': '用户'}), ('iterate', {'feedback': '意见'})]:
                assert client.post('/api/projects/busy/' + path, json=body).status_code == 409
            pending = client.post('/api/projects', json={'project_id': 'other', 'sync': True}).json()
            assert pending['view']['status'] == 'clarifying'
        finally:
            finish.set()
        error = wait_idle(client, 'busy')
        assert error['view']['status'] == 'blocked' and error['current_step'] == 3
        assert error['messages'][-1]['kind'] == 'error' and error['events'][-1]['event_type'] == 'project.error'
        for path, body in [('answer', {'answer': '管理员可访问'}), ('iterate', {'feedback': '检查文案'})]:
            response = client.post('/api/projects/other/' + path, json=body)
            assert response.status_code == 202 and response.json()['running']
            assert wait_idle(client, 'other')['view']['status'] == 'completed'
        devops = client.post('/api/projects', json={'project_id': 'release', 'demo_scenario': 'devops', 'sync': True}).json()
        approval_id = devops['view']['pending_approvals'][0]['approval_id']
        response = client.post(f'/api/projects/release/approvals/{approval_id}', json={'approved': False, 'approver': '用户'})
        assert response.status_code == 202 and response.json()['running']
        assert wait_idle(client, 'release')['view']['status'] == 'blocked'


def test_serve_static_assets_and_spa_fallback(tmp_path, monkeypatch):
    dist = tmp_path / 'dist'
    (dist / 'assets').mkdir(parents=True)
    (dist / 'index.html').write_text('<main>PM</main>')
    (dist / 'assets/main.js').write_text('const ready = true')

    def run(app, host, port, *, timeout_graceful_shutdown):
        assert (host, port) == ('127.0.0.1', 8765)
        with TestClient(app) as client:
            assert client.get('/').text == client.get('/projects/deep/link').text == '<main>PM</main>'
            assert client.get('/projects/deep/link').headers['cache-control'] == 'no-cache'
            assert client.get('/assets/main.js').text == 'const ready = true'
            assert client.get('/assets/missing.js').status_code == 404
            assert client.get('/api/unknown').status_code == 404

    monkeypatch.setattr(uvicorn, 'run', run)
    assert main(['serve', '--workspace', str(tmp_path), '--static-dir', str(dist)]) == 0


def test_live_event_stream_delivers_new_events_and_idle_state(tmp_path, monkeypatch):
    assert web_api.HEARTBEAT_SECONDS == 15
    monkeypatch.setattr(web_api, 'HEARTBEAT_SECONDS', 0.1)

    def frames(lines):
        frame = {}
        for line in lines:
            if line.startswith(':'):
                frame['comment'] = line[1:].strip()
            elif line:
                key, _, value = line.partition(': ')
                frame[key] = value
            elif frame:
                yield frame
                frame = {}

    with closing(socket.socket()) as sock:
        sock.bind(('127.0.0.1', 0))
        server = uvicorn.Server(uvicorn.Config(create_app(tmp_path), log_level='error'))
        thread = threading.Thread(target=server.run, kwargs={'sockets': [sock]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 5
            while not server.started and time.monotonic() < deadline:
                time.sleep(0.01)
            assert server.started
            with httpx.Client(base_url=f'http://127.0.0.1:{sock.getsockname()[1]}', timeout=10, trust_env=False) as client:
                detail = client.post('/api/projects', json={'project_id': 'p', 'sync': True}).json()
                cursor = detail['events'][-1]['seq']
                with client.stream('GET', f'/api/projects/p/events/stream?after_seq={cursor}') as stream:
                    incoming = frames(stream.iter_lines())
                    assert json.loads(next(incoming)['data'])['status'] == 'clarifying'
                    assert next(incoming) == {'comment': 'heartbeat'}
                    assert client.post('/api/projects/p/answer', json={'answer': '只读，更新文档'}).status_code == 202
                    sequences = []
                    for frame in incoming:
                        if 'comment' in frame:
                            continue
                        data = json.loads(frame['data'])
                        if frame['event'] == 'project_event':
                            sequences.append(int(frame['id']))
                        elif data['status'] == 'completed' and not data['running']:
                            break
                    after = client.get('/api/projects/p').json()['events']
                    assert sequences == [e['seq'] for e in after if e['seq'] > cursor]
        finally:
            server.should_exit = True
            thread.join(8)
            assert not thread.is_alive()


def test_reverify_changed_snapshot_and_reset_both_verifiers_after_rework(tmp_path, monkeypatch):
    with StateStore(':memory:') as store:
        pm = system(tmp_path, store, 'full_team')
        execute, review = pm.runner.run_member_execution, pm.runner.run_pm_review

        def add_qa_fixture(**kwargs):
            order = kwargs['work_order']
            if order.role_id == 'qa':
                pm.workspace.write_file('tests/matrix.txt', 'matrix fixture', write_scope=order.write_scope)
            return execute(**kwargs)

        def one_rework(**kwargs):
            report = review(**kwargs)
            if store.get_latest_review('p') is None:
                order = next(o for o in kwargs['work_orders'] if o.instance_id == 'backend')
                report.verdict = m.AuditVerdict.CHANGES_REQUESTED
                report.rework_instructions = [m.ReworkInstruction(order_id=order.order_id, instance_id='backend',
                    reason='复查实现', required_changes=['重新核对契约'])]
            return report

        monkeypatch.setattr(pm.runner, 'run_member_execution', add_qa_fixture)
        monkeypatch.setattr(pm.runner, 'run_pm_review', one_rework)
        view = pm.start_project(DEMO_REQUESTS['full_team'], project_id='p')
        assert view.status == 'completed'
        events = store.list_events('p')
        assert [e.actor for e in events if e.event_type == 'work.reverify'] == ['security']
        calls = [e.actor for e in events if e.event_type == 'work.started']
        assert calls.count('qa') == 2 and calls.count('security') == 3
        fresh = store.list_evidence('p', only_fresh=True)
        assert {e.role_id for e in fresh} == {'qa', 'security'} and all(e.snapshot_hash == view.current_snapshot for e in fresh)


def test_live_mode_uses_workspace_and_openai_configuration(tmp_path, monkeypatch):
    monkeypatch.setenv('OPENAI_API_KEY', 'offline-example-key')
    monkeypatch.setenv('OPENAI_BASE_URL', 'https://example.invalid/v1')
    (tmp_path / 'existing.txt').write_text('existing')

    def intake(client, messages, schema, **kwargs):
        assert client.config.base_url == 'https://example.invalid/v1' and schema is web_api.conversation.Reply
        prompt = json.loads(messages[-1]['content'])
        assert prompt['files'] == ['existing.txt']
        return schema(reply='你的目标是什么？')

    monkeypatch.setattr(web_api.OpenAICompatibleClient, 'complete_json', intake)
    with TestClient(create_app(tmp_path)) as client:
        response = client.post('/api/projects', json={'mode': 'live', 'workflow': 'chat',
                                                       'user_request': '工作区权限重构', 'sync': True})
        assert response.status_code == 201
        detail = response.json()
        assert detail['view']['status'] == 'chat' and detail['mode'] == 'live' and detail['demo_scenario'] is None
        assert detail['brief'] is None and detail['messages'][-1]['content'] == '你的目标是什么？'
        assert not (tmp_path / '.pm-agent/demos').exists()


def test_failed_security_evidence_blocks_qa_approved_criterion(tmp_path, monkeypatch):
    with StateStore(':memory:') as store:
        pm = system(tmp_path, store, 'full_team')
        run = pm.runner.run_member_execution

        def security_finding(**kwargs):
            deliverable, evidence = run(**kwargs)
            if kwargs['role'].id == 'security':
                evidence.append(evidence[0].model_copy(update={'evidence_id': 'failed-review', 'passed': False,
                    'criteria_ids': ['AC1'], 'summary': '界面展示了受限信息'}))
            return deliverable, evidence

        monkeypatch.setattr(pm.runner, 'run_member_execution', security_finding)
        view = pm.start_project(DEMO_REQUESTS['full_team'], project_id='p')
        assert not view.code_accepted and view.status == 'blocked'
        criterion = next(c for c in view.latest_review.criteria_statuses if c.criterion_id == 'AC1')
        assert criterion.status == 'failed' and criterion.evidence_ids == ['failed-review']
