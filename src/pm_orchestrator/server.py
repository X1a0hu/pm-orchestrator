"""Local HTTP API for the project coordinator and its persistent event stream."""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, asynccontextmanager, contextmanager
from pathlib import Path
from threading import Lock
from typing import Literal
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.staticfiles import StaticFiles

from pm_orchestrator import __version__, models as m
from pm_orchestrator.agent_runner import AgentRunner
from pm_orchestrator.cli import DEMO_REQUESTS, DemoRunner
from pm_orchestrator.interfaces import OrchestratorError, ProjectNotFoundError
from pm_orchestrator.llm import OpenAICompatibleClient, OpenAIConfig
from pm_orchestrator.orchestrator import PMOrchestrator
from pm_orchestrator.policy import PolicyEngine
from pm_orchestrator.registry import RoleRegistry
from pm_orchestrator.state import StateStore
from pm_orchestrator.workspace import WorkspaceManager, normalize_relative


class CreateProject(m.StrictModel):
    user_request: str = ''
    project_id: str | None = None
    mode: Literal['demo', 'live'] = 'demo'
    demo_scenario: str | None = None
    interactive: bool = True
    sync: bool = False


class Answer(m.StrictModel):
    answer: str
    responder: str = 'user'
    sync: bool = False


class Approval(m.StrictModel):
    approved: bool
    approver: str
    reason: str = ''
    sync: bool = False


class Iteration(m.StrictModel):
    feedback: str
    sync: bool = False


SCENARIOS = {
    'button': ('按钮文案', '单成员交付与自测'), 'contract': ('前后端契约', '协商正常和异常返回样例'),
    'devops': ('受控发布', '人工审批后模拟发布候选版本'), 'full_team': ('全角色协作', '澄清权限需求，协商、实现并独立复核'),
}
HEARTBEAT_SECONDS = 15


class EventBroker:
    """Wake subscribers on their own event loop. SQLite retains the ordered payloads."""

    def __init__(self):
        self.lock = Lock()
        self.subscribers: dict[str, set[Callable[[], None]]] = {}

    @contextmanager
    def subscribe(self, pid):
        loop, signal = asyncio.get_running_loop(), asyncio.Event()

        def wake():
            loop.call_soon_threadsafe(signal.set)

        with self.lock:
            self.subscribers.setdefault(pid, set()).add(wake)
        try:
            yield signal
        finally:
            with self.lock:
                self.subscribers[pid].remove(wake)
                if not self.subscribers[pid]:
                    del self.subscribers[pid]

    def notify(self, pid):
        with self.lock:
            for wake in self.subscribers.get(pid, ()):
                wake()

    def on_event(self, event: m.ProjectEvent):
        self.notify(event.project_id)


class ProjectJobs:
    def __init__(self, store: StateStore, broker: EventBroker):
        self.store, self.broker = store, broker
        self.pool = ThreadPoolExecutor(thread_name_prefix='pm-project')
        self.guard = Lock()
        self.locks: dict[str, Lock] = {}
        self.running_projects: set[str] = set()

    def running(self, pid):
        with self.guard:
            return pid in self.running_projects

    def run(self, pid, sync, prepare):
        # Admission, precondition checks and work share the same per-project lock.
        with self.guard:
            lock = self.locks.setdefault(pid, Lock())
            if not lock.acquire(blocking=False):
                raise HTTPException(409, '该项目正在运行')
            self.running_projects.add(pid)

        def release():
            with self.guard:
                self.running_projects.discard(pid)
                lock.release()
                del self.locks[pid]
            self.broker.notify(pid)

        def execute():
            try:
                action()
                if sync:
                    return self.store.get_project_detail(pid, running=False)
            except Exception as exc:
                status = self.store.get_project_view(pid).status
                if status in {'created', 'planning', 'execution'}:
                    self.store.update_project_status(pid, status='blocked', code_accepted=False)
                # SDK errors can include credential-bearing URLs or raw request bodies.
                detail = f'项目执行失败（{type(exc).__name__}）'
                if isinstance(exc, OrchestratorError):
                    detail = str(exc) or detail
                self.store.save_message(m.ConversationMessage(message_id=f'msg-{uuid4().hex}', project_id=pid,
                    role='system', actor='system', kind='error', content=detail))
                self.store.append_event(m.ProjectEvent(project_id=pid, actor='system', event_type='project.error',
                                                       payload={'error': detail}))
                if sync:
                    raise HTTPException(500, detail) from exc
            finally:
                release()

        try:
            action = prepare()
            self.broker.notify(pid)
            if not sync:
                placeholder = self.store.get_project_detail(pid, running=True)
                self.pool.submit(execute)
                return placeholder
        except BaseException:
            release()
            raise
        return execute()


class SPAFiles(StaticFiles):
    async def get_response(self, path, scope):
        if Path(path).parts[:1] == ('api',):
            raise HTTPException(404)
        try:
            return await super().get_response(path, scope)
        except StarletteHTTPException as exc:
            if exc.status_code != 404:
                raise
            return await super().get_response('index.html', scope)


def create_app(workspace_dir: Path | str, *, env_file: Path | str | None = None, db_path: Path | str | None = None,
               static_dir: Path | str | None = None) -> FastAPI:
    root = Path(workspace_dir).resolve()
    settings_file = env_file or root / '.env'
    store = StateStore(db_path or root / '.pm-agent' / 'state.db')
    registry = RoleRegistry.load_default([root / '.pm-agent' / 'roles'])
    broker = EventBroker()
    jobs = ProjectJobs(store, broker)
    store.add_event_listener(broker.on_event)

    @asynccontextmanager
    async def lifespan(app):
        try:
            yield
        finally:
            await run_in_threadpool(jobs.pool.shutdown)
            store.remove_event_listener(broker.on_event)
            store.close()

    app = FastAPI(title='PM Orchestrator', version=__version__, lifespan=lifespan,
                  docs_url='/api/docs', redoc_url=None, openapi_url='/api/openapi.json')
    origins = ['http://localhost:5173', 'http://127.0.0.1:5173']
    origins.extend(s.strip() for s in os.getenv('PM_CORS_ORIGINS', '').split(',') if s.strip())
    app.add_middleware(CORSMiddleware, allow_origins=origins, allow_methods=['GET', 'POST'], allow_headers=['*'])

    def get_meta(pid):
        try:
            return store.get_project_meta(pid)
        except ProjectNotFoundError as exc:
            raise HTTPException(404, '项目不存在') from exc

    def llm_config():
        try:
            return OpenAIConfig.from_env(settings_file)
        except OrchestratorError as exc:
            raise HTTPException(400, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(400, 'OpenAI 配置格式无效，请核对模型与连接参数') from exc

    def demo_path(pid):
        try:
            if normalize_relative(pid) != pid or '/' in pid or pid in {'.git', '.pm-agent'}:
                raise ValueError
            path = root / '.pm-agent' / 'demos' / pid
            if path.resolve() != path:
                raise ValueError
        except (OrchestratorError, ValueError, OSError) as exc:
            raise HTTPException(400, '项目编号必须是安全的单个目录名') from exc
        return path

    def project_action(pid, mode, scenario, action):
        config = llm_config() if mode == 'live' else None

        def run():
            policy = PolicyEngine()
            with ExitStack() as resources:
                if config is None:
                    workspace = WorkspaceManager(demo_path(pid))
                    runner = DemoRunner(scenario, workspace, policy)
                else:
                    workspace = WorkspaceManager(root)
                    client = OpenAICompatibleClient(config)
                    resources.callback(client.client.close)
                    runner = AgentRunner(client, policy, workspace, pm_role=registry.get('pm'))
                return action(PMOrchestrator(registry, store, policy, workspace, runner))

        return run

    @app.get('/api/health')
    def health():
        return {'status': 'ok', 'workspace': str(root), 'version': __version__}

    @app.get('/api/config')
    def config():
        llm = {'configured': False, 'provider_mode': 'unconfigured', 'base_url': None, 'model': 'gpt-4.1-mini'}
        try:
            cfg = llm_config()
            url = urlsplit(cfg.base_url or '')
            public_url = urlunsplit((url.scheme, url.netloc.rpartition('@')[2], url.path, '', '')) if cfg.base_url else None
            official = not cfg.base_url or url.hostname == 'api.openai.com'
            llm = {'configured': True, 'provider_mode': 'openai_official' if official else 'openai_compatible',
                   'base_url': public_url.replace(cfg.api_key, '***') if public_url else None,
                   'model': cfg.model.replace(cfg.api_key, '***')}
        except (HTTPException, ValueError):
            pass
        return {'workspace': str(root), 'llm': llm, 'demo_scenarios': [
            {'id': key, 'title': title, 'request': DEMO_REQUESTS[key], 'description': text, 'supports_interactive': key == 'full_team'}
            for key, (title, text) in SCENARIOS.items()]}

    @app.get('/api/roles')
    def roles():
        return {'roles': registry.list_roles()}

    @app.get('/api/projects')
    def projects():
        return {'projects': store.list_projects()}

    @app.post('/api/projects', status_code=201, responses={202: {'model': m.ProjectDetailResponse}})
    def create(body: CreateProject, response: Response) -> m.ProjectDetailResponse:
        pid = body.project_id if body.project_id is not None else f'project-{uuid4().hex}'
        scenario = (body.demo_scenario if body.demo_scenario is not None else 'full_team') if body.mode == 'demo' else None
        request = body.user_request.strip()
        if not pid.strip() or '/' in pid or '\\' in pid or pid in {'.', '..'}:
            raise HTTPException(400, '项目编号必须是非空的单个路径段')
        if body.mode == 'demo':
            if scenario not in DEMO_REQUESTS:
                raise HTTPException(400, '未知演示场景')
            request = request or DEMO_REQUESTS[scenario]
        elif not request:
            raise HTTPException(400, '需求不能为空')

        def prepare():
            try:
                store.get_project_meta(pid)
            except ProjectNotFoundError:
                pass
            else:
                raise HTTPException(409, '项目编号已存在')
            if body.mode == 'demo':
                try:
                    demo_path(pid).mkdir(parents=True, exist_ok=False)
                except FileExistsError as exc:
                    raise HTTPException(409, '演示目录已存在') from exc
            action = project_action(pid, body.mode, scenario, lambda pm: pm.start_project(
                request, project_id=pid, interactive=body.interactive, resume_created=True))
            store.create_project(pid, request, '', mode=body.mode, demo_scenario=scenario)
            return action

        response.status_code = 201 if body.sync else 202
        return jobs.run(pid, body.sync, prepare)

    @app.get('/api/projects/{project_id}')
    def project(project_id: str) -> m.ProjectDetailResponse:
        get_meta(project_id)
        return store.get_project_detail(project_id, running=jobs.running(project_id))

    def mutate(pid, sync, response, validate, action):
        def prepare():
            meta = get_meta(pid)
            validate(store.get_project_view(pid))
            return project_action(pid, meta['mode'], meta['demo_scenario'], action)

        response.status_code = 200 if sync else 202
        return jobs.run(pid, sync, prepare)

    @app.post('/api/projects/{project_id}/answer', responses={202: {'model': m.ProjectDetailResponse}})
    def answer(project_id: str, body: Answer, response: Response) -> m.ProjectDetailResponse:
        def validate(view):
            if not body.answer.strip() or not body.responder.strip():
                raise HTTPException(400, '回答及回答人不能为空')
            if view.status not in {'clarifying', 'waiting_user'}:
                raise HTTPException(400, '当前项目不在等待用户澄清或方案拍板状态')

        return mutate(project_id, body.sync, response, validate,
                      lambda pm: pm.answer_and_resume(project_id, body.answer, responder=body.responder))

    @app.post('/api/projects/{project_id}/approvals/{approval_id}', responses={202: {'model': m.ProjectDetailResponse}})
    def approve(project_id: str, approval_id: str, body: Approval, response: Response) -> m.ProjectDetailResponse:
        def validate(view):
            if not body.approver.strip():
                raise HTTPException(400, '审批人不能为空')
            if not any(r.approval_id == approval_id for r in store.list_approval_requests(project_id)):
                raise HTTPException(400, '项目中没有该审批申请')

        return mutate(project_id, body.sync, response, validate, lambda pm: pm.approve_and_resume(
            project_id, approval_id, approved=body.approved, approver=body.approver, reason=body.reason))

    @app.post('/api/projects/{project_id}/iterate', responses={202: {'model': m.ProjectDetailResponse}})
    def iterate(project_id: str, body: Iteration, response: Response) -> m.ProjectDetailResponse:
        def validate(view):
            if view.status != 'completed' or not body.feedback.strip():
                raise HTTPException(400, '增量迭代需要已交付项目和非空反馈')

        return mutate(project_id, body.sync, response, validate, lambda pm: pm.iterate(project_id, body.feedback))

    def stream_batch(pid, cursor):
        running = jobs.running(pid)
        events, status, step = store.read_event_batch(pid, cursor)
        return events, {'project_id': pid, 'status': status, 'running': running, 'current_step': step}

    @app.get('/api/projects/{project_id}/events/stream', response_class=StreamingResponse)
    async def events(project_id: str, request: Request, after_seq: int = 0, once: bool = False):
        await run_in_threadpool(get_meta, project_id)
        last_id = request.headers.get('Last-Event-ID', '')
        cursor = max(after_seq, int(last_id) if last_id.isdecimal() else 0)

        async def stream():
            nonlocal cursor
            previous = None
            with broker.subscribe(project_id) as signal:
                while True:
                    signal.clear()
                    batch, state = await run_in_threadpool(stream_batch, project_id, cursor)
                    for event in batch:
                        cursor = event.seq
                        yield f'event: project_event\nid: {cursor}\ndata: {event.model_dump_json()}\n\n'
                    if state != previous:
                        previous = state
                        yield f'event: project_state\ndata: {json.dumps(state)}\n\n'
                    if once:
                        return
                    try:
                        await asyncio.wait_for(signal.wait(), timeout=HEARTBEAT_SECONDS)
                    except TimeoutError:
                        yield ': heartbeat\n\n'

        return StreamingResponse(stream(), media_type='text/event-stream', headers={
            'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'})

    dist = Path(static_dir) if static_dir is not None else Path(__file__).resolve().parents[2] / 'web' / 'dist'
    if (dist / 'index.html').is_file():
        app.mount('/', SPAFiles(directory=dist, html=True))
    else:
        @app.get('/')
        def index():
            return {'message': 'PM Orchestrator API 已启动，构建 web/dist 后即可使用前端。'}
    return app
