"""Local HTTP API for the project coordinator and its persistent event stream."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import secrets
import time
from collections import deque
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, asynccontextmanager, contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Event, Lock
from typing import Literal, NamedTuple
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

import dotenv
from pydantic import Field
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.staticfiles import StaticFiles

from pm_orchestrator import __version__, models as m
from pm_orchestrator import conversation
from pm_orchestrator.cancellation import Stopped, checkpoint, stop_signal
from pm_orchestrator.harness_login import HarnessLogins, LoginRequest
from pm_orchestrator.harness_rpc import DiscussionSessions
from pm_orchestrator.harnesses import (
    CUSTOM_API_PRESETS, CustomAPIConfigStore, RoutingAgentRunner, list_harness_models, mask_api_key,
    Sub2APICatalog, check_engine, codex_sandbox, probe_antigravity, probe_codex,
)
from pm_orchestrator.cli import DEMO_REQUESTS, DemoRunner
from pm_orchestrator.interfaces import OrchestratorError, ProjectNotFoundError
from pm_orchestrator.llm import OpenAICompatibleClient, OpenAIConfig
from pm_orchestrator.orchestrator import PMOrchestrator
from pm_orchestrator.policy import PolicyEngine
from pm_orchestrator.registry import RoleRegistry
from pm_orchestrator.state import StateStore
from pm_orchestrator.workspace import WorkspaceManager, normalize_relative


class TokenLogin(m.StrictModel):
    token: str


class SwitchWorkspace(m.StrictModel):
    workspace: str
    create_if_missing: bool = False


class UpdateCustomAPI(m.StrictModel):
    preset: str | None = None
    base_url: str | None = None
    model: str | None = None
    api_key: str | None = None
    timeout_seconds: float | None = None


class CreateProject(m.StrictModel):
    workflow: Literal['chat', 'plan'] = 'chat'
    attachments: list[conversation.Attachment] = Field(default_factory=list, max_length=3)
    harness_config: m.ProjectHarnessConfig | None = None
    workspace_path: str | None = None
    create_workspace_if_missing: bool = False
    change_intent: m.ChangeIntent | None = None
    user_request: str = Field(default='', max_length=32000)
    project_id: str | None = None
    mode: Literal['demo', 'live'] = 'demo'
    demo_scenario: str | None = None
    interactive: bool = True
    sync: bool = False


class HarnessDefaults(m.StrictModel):
    workspace: str
    config: m.ProjectHarnessConfig | None


class SessionHarness(m.StrictModel):
    workspace: str
    created_at: str
    config: m.ProjectHarnessConfig


class SessionChange(m.StrictModel):
    action: m.SessionAction
    workspace: str
    created_at: str
    title: str = ''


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
        self.running_projects: dict[str, Event] = {}

    def running(self, pid):
        with self.guard:
            return pid in self.running_projects

    def run(self, pid, sync, prepare):
        # Admission, precondition checks and work share the same per-project lock.
        with self.guard:
            lock = self.locks.setdefault(pid, Lock())
            if not lock.acquire(blocking=False):
                raise HTTPException(409, '该项目正在运行')
            cancel = self.running_projects[pid] = Event()

        def release():
            with self.guard:
                self.running_projects.pop(pid)
                lock.release()
                del self.locks[pid]
            self.broker.notify(pid)

        def execute():
            token = stop_signal.set(cancel)
            try:
                action()
                if sync:
                    return self.store.get_project_detail(pid, running=False)
            except Stopped:
                status = self.store.get_project_view(pid).status
                if status not in {'waiting_approval', 'reconciling_operation', 'completed'}:
                    self.store.update_project_status(pid, status='stopped')
                self.store.save_message(m.ConversationMessage(message_id=f'msg-{uuid4().hex}', project_id=pid,
                    role='system', actor='system', kind='status', content='已停止。已写入的改动保留，可继续讨论或重新规划。'))
                self.store.append_event(m.ProjectEvent(project_id=pid, actor='system', event_type='project.stopped'))
                if sync:
                    return self.store.get_project_detail(pid)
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
                stop_signal.reset(token)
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


class WorkspaceContext(NamedTuple):
    root: Path
    registry: RoleRegistry
    jobs: ProjectJobs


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


def _resolve_token(root: Path, token: str | None, file: Path | str | None, auto: bool) -> str | None:
    token = (token or '').strip() or os.getenv('PM_AUTH_TOKEN', '').strip()
    if token:
        return token
    file = file or os.getenv('PM_AUTH_TOKEN_FILE')
    if not file and not auto:
        return None
    path = Path(file) if file else root / '.pm-agent' / 'auth_token'
    if path.exists() and (token := path.read_text(encoding='utf-8').strip()):
        return token
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    token = 'pm_' + secrets.token_urlsafe(24)
    with NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        temp = Path(tmp.name)
        try:
            os.fchmod(tmp.fileno(), 0o600)
            tmp.write(token.encode())
            tmp.flush()
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)
    return token


def create_app(workspace_dir: Path | str, *, env_file: Path | str | None = None, db_path: Path | str | None = None,
               static_dir: Path | str | None = None, allowed_workspace_roots: list[Path | str] | None = None,
               auth_token: str | None = None, auth_token_file: Path | str | None = None,
               auto_token: bool = False) -> FastAPI:
    initial_root = Path(workspace_dir).resolve()
    custom_api_store = CustomAPIConfigStore(initial_root, env_file or initial_root / '.env')
    sub2api_catalog = Sub2APICatalog()
    expected_token = _resolve_token(initial_root, auth_token, auth_token_file, auto_token)
    if allowed_workspace_roots is None:
        allowed_workspace_roots = [p for p in os.getenv('PM_ALLOWED_WORKSPACE_ROOTS', '').split(os.pathsep) if p]
    allowed = [Path(p).expanduser().resolve() for p in allowed_workspace_roots]
    broker = EventBroker()
    guard = Lock()
    stores: dict[Path, tuple[Path, ProjectJobs]] = {}
    recent = [str(initial_root)]

    def resolve_workspace(value: str, base: Path, create=False, *, allow_missing=False):
        if not value.strip() or any(ord(c) < 32 or 127 <= ord(c) <= 159 for c in value):
            raise HTTPException(400, '工作区路径不能为空或包含控制字符')
        try:
            raw = base / Path(value).expanduser()
            target = raw.resolve()
            for path in (raw, target):
                if {'.git', '.pm-agent'}.intersection(path.parts) or path.parts[1:2] in [('proc',), ('sys',), ('dev',)]:
                    raise HTTPException(400, '不能选择系统或内部目录')
            if allowed and not any(target.is_relative_to(root) for root in allowed):
                raise HTTPException(403, '工作区路径超出允许范围')
            if not target.exists():
                if create and target.parent.is_dir():
                    target.mkdir(exist_ok=True)
                elif allow_missing:
                    return target
                else:
                    raise HTTPException(400, '目录不存在，请检查父目录或启用自动新建')
            if not target.is_dir():
                raise HTTPException(400, '工作区路径必须是目录')
            state_path = target / '.pm-agent' / 'state.db'
            if state_path.resolve() != state_path:
                raise HTTPException(403, '工作区状态目录或数据库不能是符号链接')
            return target
        except (OSError, RuntimeError, ValueError) as exc:
            raise HTTPException(400, '无法访问或创建工作区目录') from exc

    def remember(root):
        recent[:] = list(dict.fromkeys([str(root), *recent]))[:10]

    active: WorkspaceContext

    def activate(root):
        nonlocal active
        registry = RoleRegistry.load_default([root / '.pm-agent' / 'roles'])
        path = Path(db_path) if db_path is not None else root / '.pm-agent' / 'state.db'
        with guard:
            if path not in stores:
                store = StateStore(path)
                store.add_event_listener(broker.on_event)
                stores[path] = (root, ProjectJobs(store, broker))
            remember(root)
            active = WorkspaceContext(root, registry, stores[path][1])
            return recent.copy()

    activate(initial_root)
    logins = HarnessLogins()
    sessions = DiscussionSessions()

    def lookup(pid):
        with guard:
            candidates = sorted(stores.values(), key=lambda pair: pair[1] is not active.jobs)
        for root, jobs in candidates:
            try:
                return root, jobs, jobs.store.get_project_meta(pid)
            except ProjectNotFoundError:
                continue
        raise HTTPException(404, '项目不存在')

    @asynccontextmanager
    async def lifespan(app):
        try:
            yield
        finally:
            await logins.close()
            for _, jobs in stores.values():
                await run_in_threadpool(jobs.pool.shutdown)
                jobs.store.remove_event_listener(broker.on_event)
                jobs.store.close()
            sessions.close()

    app = FastAPI(title='PM Orchestrator', version=__version__, lifespan=lifespan,
                  docs_url='/api/docs', redoc_url=None, openapi_url='/api/openapi.json')
    session = (hmac.new(expected_token.encode(), b'pm-orchestrator-web-session-v1', hashlib.sha256).hexdigest()
               if expected_token else None)
    failures: deque[tuple[float, str]] = deque()

    def authenticated(request: Request) -> bool:
        if expected_token is None:
            return True
        scheme, _, value = request.headers.get('authorization', '').partition(' ')
        return ((scheme.lower() == 'bearer' and hmac.compare_digest(value.strip().encode(), expected_token.encode()))
                or hmac.compare_digest(request.headers.get('x-pm-token', '').encode(), expected_token.encode())
                or hmac.compare_digest(request.cookies.get('pm_session', '').encode(), session.encode()))

    public = {('GET', '/api/health'), ('GET', '/api/auth/status'),
              ('POST', '/api/auth/login'), ('POST', '/api/auth/logout')}

    if expected_token:
        @app.middleware('http')
        async def require_token(request: Request, call_next):
            path = request.scope['path']
            if (path.startswith('/api/') and request.method != 'OPTIONS'
                    and (request.method, path) not in public and not authenticated(request)):
                return JSONResponse({'detail': '未授权访问，请输入有效的访问 Token'}, status_code=401)
            return await call_next(request)

    @app.get('/api/auth/status')
    def auth_status(request: Request):
        return {'auth_required': bool(expected_token), 'authenticated': authenticated(request)}

    @app.post('/api/auth/login')
    async def login(body: TokenLogin, request: Request, response: Response):
        if not expected_token:
            return {'auth_required': False, 'authenticated': True}
        ip = request.client.host if request.client else 'unknown'
        now = time.monotonic()
        while failures and failures[0][0] <= now - 60:
            failures.popleft()
        if sum(host == ip for _, host in failures) >= 10:
            raise HTTPException(429, '尝试过于频繁，请稍后再试')
        if not hmac.compare_digest(body.token.strip().encode(), expected_token.encode()):
            failures.append((now, ip))
            raise HTTPException(401, '访问 Token 无效')
        forwarded = request.headers.get('x-forwarded-proto', '').split(',')[0].strip().lower()
        response.set_cookie('pm_session', session, httponly=True, samesite='lax', path='/', max_age=30 * 24 * 3600,
                            secure=request.url.scheme == 'https' or forwarded == 'https')
        return {'auth_required': True, 'authenticated': True}

    @app.post('/api/auth/logout')
    def logout(response: Response):
        response.delete_cookie('pm_session', path='/')
        return {'auth_required': bool(expected_token), 'authenticated': not bool(expected_token)}

    origins = ['http://localhost:5173', 'http://127.0.0.1:5173']
    origins.extend(s.strip() for s in os.getenv('PM_CORS_ORIGINS', '').split(',') if s.strip())
    app.add_middleware(CORSMiddleware, allow_origins=origins, allow_methods=['GET', 'POST'], allow_headers=['*'])

    def llm_config(root):
        try:
            settings_file = env_file
            if settings_file is None:
                local = root / '.env'
                has_key = os.getenv('OPENAI_API_KEY') or (local.is_file() and
                    (dotenv.dotenv_values(local).get('OPENAI_API_KEY') or '').strip())
                settings_file = local if has_key else initial_root / '.env'
            return OpenAIConfig.from_env(settings_file)
        except OrchestratorError as exc:
            raise HTTPException(400, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(400, 'OpenAI 配置格式无效，请核对模型与连接参数') from exc

    def resolve_custom_api(root):
        try:
            if (custom_api_store._read().get('api_key') or '').strip():
                return custom_api_store.resolve()
            return llm_config(root)
        except (OrchestratorError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from exc

    def custom_view(root):
        try:
            cfg = resolve_custom_api(root)
            url = urlsplit(cfg.base_url or '')
            public_url = urlunsplit((url.scheme, url.netloc.rpartition('@')[2], url.path, '', '')) if cfg.base_url else None
            return m.CustomAPIConfigView(configured=True, preset=custom_api_store._read().get('preset', 'custom'),
                base_url=public_url.replace(cfg.api_key, '***') if public_url else None,
                model=cfg.model.replace(cfg.api_key, '***'), timeout_seconds=cfg.timeout_seconds,
                masked_api_key=mask_api_key(cfg.api_key))
        except (HTTPException, ValueError):
            return m.CustomAPIConfigView(configured=False)

    @app.get('/api/harnesses')
    def harnesses():
        root, _, jobs = active
        view = custom_view(root)
        names = {'deepseek': 'DeepSeek', 'openrouter': 'OpenRouter', 'siliconflow': '硅基流动 SiliconFlow',
                 'openai': 'OpenAI 官方', 'custom': '自定义兼容网关'}
        api = m.HarnessStatus(backend='custom_api', display_name='自定义兼容接口', available=True,
            authenticated=view.configured, default_model=view.model,
            detail='已配置（未联网验证）' if view.configured else '请配置 API Key')
        return {'harnesses': [probe_codex(), probe_antigravity(), api], 'custom_api': view,
                'defaults': jobs.store.harness_defaults(str(root)),
                'web_login_enabled': bool(expected_token),
                'presets': [dict(id=k, display_name=names[k], **v) for k, v in CUSTOM_API_PRESETS.items()]}

    @app.post('/api/harnesses/{backend}/check')
    def check(backend: Literal['codex', 'antigravity'], model: str | None = None):
        return check_engine(backend, model, PolicyEngine())

    @app.get('/api/harnesses/{backend}/models')
    def models(backend: m.HarnessBackend, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        config = resolve_custom_api(active.root) if backend == m.HarnessBackend.CUSTOM_API else None
        try:
            if backend == m.HarnessBackend.CODEX:
                catalog = sub2api_catalog.refresh()
                if catalog is not None:
                    return catalog
            return {'models': list_harness_models(backend, config)}
        except Exception as exc:
            # Provider errors and CLI stderr may include private connection details.
            raise HTTPException(502, '模型列表暂不可用') from exc

    @app.post('/api/harnesses/defaults')
    def save_defaults(body: HarnessDefaults):
        root, _, jobs = active
        if body.workspace != str(root):
            raise HTTPException(409, '工作区已切换，请刷新后重试')
        jobs.store.save_harness_defaults(body.workspace, body.config)
        return {'defaults': body.config}

    @app.post('/api/harnesses/{backend}/login')
    async def harness_login(backend: Literal['codex', 'antigravity'], body: LoginRequest, request: Request):
        if not expected_token:
            raise HTTPException(403, '请先启用工作台访问令牌')
        if (request.headers.get('sec-fetch-site', 'same-origin') not in ('same-origin', 'none')
                or request.headers.get('content-type', '').split(';')[0] != 'application/json'):
            raise HTTPException(403, '仅允许工作台发起登录')
        result = await logins.handle(backend, body)
        return JSONResponse(result, headers={'Cache-Control': 'no-store'})

    @app.post('/api/harnesses/custom-api')
    def update_custom_api(body: UpdateCustomAPI):
        try:
            with guard:
                custom_api_store.update(**body.model_dump())
        except (OrchestratorError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from exc
        return harnesses()

    def demo_path(root, pid):
        try:
            if normalize_relative(pid) != pid or '/' in pid or pid in {'.git', '.pm-agent'}:
                raise ValueError
            path = root / '.pm-agent' / 'demos' / pid
            if path.resolve() != path:
                raise ValueError
        except (OrchestratorError, ValueError, OSError) as exc:
            raise HTTPException(400, '项目编号必须是安全的单个目录名') from exc
        return path

    def project_path(root, pid, meta, *, allow_missing=False):
        value = meta.get('workspace_path')
        if meta['mode'] == 'demo':
            if value:
                owner = Path(value).parent.parent.parent
                root = resolve_workspace(str(owner), root, allow_missing=allow_missing)
                if demo_path(root, pid) != Path(value):
                    raise HTTPException(400, '演示工作区路径无效')
            return demo_path(root, pid)
        return resolve_workspace(value or str(root), root, allow_missing=allow_missing)

    def project_action(store, target, mode, scenario, harness_cfg, action):
        config = None
        if mode == 'live':
            required = {harness_cfg.resolve('pm').backend}
            if m.HarnessBackend.CUSTOM_API in required:
                config = resolve_custom_api(target)
            for backend, probe in ((m.HarnessBackend.CODEX, probe_codex), (m.HarnessBackend.ANTIGRAVITY, probe_antigravity)):
                if backend in required:
                    status = probe()
                    if not status.available or not status.authenticated:
                        raise HTTPException(400, f'{status.display_name} 不可用：{status.detail}')
        role_root = target if mode == 'live' else target.parents[2]
        registry = RoleRegistry.load_default([role_root / '.pm-agent' / 'roles'])

        def run():
            policy = PolicyEngine()
            with ExitStack() as resources:
                workspace = WorkspaceManager(target)
                if mode == 'demo':
                    runner = DemoRunner(scenario, workspace, policy)
                else:
                    client = OpenAICompatibleClient(config) if config else None
                    if client:
                        resources.callback(client.client.close)
                    runner = RoutingAgentRunner(policy, workspace, harness_cfg, llm=client, config_root=initial_root,
                        settings_file=env_file or target / '.env', pm_role=registry.get('pm'), event_sink=store.append_event)
                    resources.callback(runner.close)
                    runner.sessions = sessions
                with workspace.lock:
                    checkpoint()
                    return action(PMOrchestrator(registry, store, policy, workspace, runner))

        return run

    @app.get('/api/health')
    def health(request: Request):
        if not authenticated(request):
            return {'status': 'ok', 'version': __version__}
        return {'status': 'ok', 'workspace': str(active.root), 'version': __version__}

    @app.get('/api/config')
    def config():
        with guard:
            root, history = active.root, recent.copy()
        return public_config(root, history)

    def public_config(root, history):
        llm = {'configured': False, 'provider_mode': 'unconfigured', 'base_url': None, 'model': 'gpt-4.1-mini'}
        view = custom_view(root)
        if view.configured:
            official = not view.base_url or urlsplit(view.base_url).hostname == 'api.openai.com'
            llm = {'configured': True, 'provider_mode': 'openai_official' if official else 'openai_compatible',
                   'base_url': view.base_url, 'model': view.model}
        # The legacy environment-backed config endpoint exposes no key metadata.
        public_view = view if custom_api_store.path.exists() else view.model_dump(exclude={'masked_api_key'})
        return {'workspace': str(root), 'default_workspace': str(initial_root), 'custom_api': public_view,
                'recent_workspaces': history, 'llm': llm, 'demo_scenarios': [
            {'id': key, 'title': title, 'request': DEMO_REQUESTS[key], 'description': text, 'supports_interactive': key == 'full_team'}
            for key, (title, text) in SCENARIOS.items()]}

    @app.get('/api/workspaces/browse')
    def browse(path: str | None = None):
        root = active.root
        target = resolve_workspace(str(root) if path is None else path, root)

        def flags(folder):
            return {'is_git_repo': (folder / '.git').exists(),
                    'has_pm_state': (folder / '.pm-agent' / 'state.db').is_file()}

        entries = []
        try:
            for child in sorted(target.iterdir(), key=lambda p: p.name.casefold()):
                if child.name.startswith('.') or child.name in {'node_modules', '__pycache__'} or not child.is_dir():
                    continue
                try:
                    folder = resolve_workspace(str(child), root)
                except HTTPException:
                    continue
                entries.append({'name': child.name, 'path': str(folder), **flags(folder)})
                if len(entries) == 200:
                    break
        except OSError as exc:
            raise HTTPException(400, '无法读取目录') from exc
        return {'current_path': str(target), 'parent_path': str(target.parent) if target.parent != target else None,
                'recent_workspaces': recent.copy(), 'entries': entries, **flags(target)}

    @app.post('/api/workspace')
    def switch(body: SwitchWorkspace):
        target = resolve_workspace(body.workspace, active.root, body.create_if_missing)
        history = activate(target)
        return public_config(target, history)

    @app.get('/api/roles')
    def roles():
        return {'roles': active.registry.list_roles()}

    @app.get('/api/projects')
    def projects(include_inactive: bool = False):
        return {'projects': active.jobs.store.list_projects(include_inactive=include_inactive)}

    @app.post('/api/projects/{project_id}/harness')
    def update_session_harness(project_id: str, body: SessionHarness):
        root, _, jobs = active
        if body.workspace != str(root):
            raise HTTPException(409, '工作区已切换，请刷新后重试')
        with jobs.guard:
            if project_id in jobs.running_projects:
                raise HTTPException(409, '任务执行中，暂时无法切换模型')
            try:
                meta = jobs.store.get_project_meta(project_id)
            except ProjectNotFoundError as exc:
                raise HTTPException(404, '会话不存在') from exc
            if meta['created_at'] != body.created_at or meta['session_state'] != 'active' or meta['mode'] != 'live':
                raise HTTPException(409, '当前会话无法切换模型')
            jobs.store.set_project_meta(project_id, harness_config=body.config)
        sessions.close(project_id)
        return {'harness_config': body.config}

    @app.post('/api/projects/{project_id}/session', status_code=204)
    def change_session(project_id: str, body: SessionChange):
        # Never fall back to a different workspace with the same project ID.
        root, _, jobs = active
        if str(root) != body.workspace:
            raise HTTPException(409, '工作区已切换，请刷新后重试')
        with jobs.guard:
            if project_id in jobs.running_projects:
                raise HTTPException(409, '会话正在运行，请在任务结束后操作')
            try:
                jobs.store.change_session(project_id, body.action, created_at=body.created_at, title=body.title)
            except ProjectNotFoundError as exc:
                raise HTTPException(404, '会话不存在') from exc
            except OrchestratorError as exc:
                raise HTTPException(409, str(exc)) from exc
        if body.action != 'rename':
            sessions.close(project_id)
        broker.notify(project_id)
        return Response(status_code=204)

    @app.post('/api/projects', status_code=201, responses={202: {'model': m.ProjectDetailResponse}})
    def create(body: CreateProject, response: Response) -> m.ProjectDetailResponse:
        root, _, jobs = active
        store = jobs.store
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
                target = demo_path(root, pid)
                try:
                    target.mkdir(parents=True, exist_ok=False)
                except FileExistsError as exc:
                    raise HTTPException(409, '演示目录已存在') from exc
            else:
                target = resolve_workspace(body.workspace_path if body.workspace_path is not None else str(root),
                                           root, body.create_workspace_if_missing)
            harness_cfg = body.harness_config or (store.harness_defaults(str(root)) if body.mode == 'live' else None) or m.ProjectHarnessConfig()
            def start(pm):
                if body.mode == 'live':
                    return conversation.discuss(pm, pid, conversation.Turn(text=request, mode=body.workflow,
                                                attachments=body.attachments), body.change_intent)
                return pm.start_project(request, project_id=pid, interactive=body.interactive,
                                        resume_created=True, change_intent=body.change_intent)

            action = project_action(store, target, body.mode, scenario, harness_cfg, start)
            store.create_project(pid, request, '', mode=body.mode, demo_scenario=scenario, workspace_path=str(target),
                                 harness_config=harness_cfg)
            with guard:
                remember(root if body.mode == 'demo' else target)
            return action

        response.status_code = 201 if body.sync else 202
        detail = jobs.run(pid, body.sync, prepare)
        return enrich(detail, root) if body.sync else detail

    @app.get('/api/projects/{project_id}')
    def project(project_id: str) -> m.ProjectDetailResponse:
        root, jobs, _ = lookup(project_id)
        detail = jobs.store.get_project_detail(project_id, running=jobs.running(project_id))
        return enrich(detail, root)

    def enrich(detail, root):
        meta = {'workspace_path': detail.workspace_path, 'mode': detail.mode}
        target = project_path(root, detail.view.project_id, meta, allow_missing=True)
        detail.workspace_path = str(target)
        batch = next((e.payload for e in reversed(detail.events) if e.event_type == 'batch.started'), {})
        if 'batch_base_files' in batch and target.is_dir():
            detail.latest_changeset = WorkspaceManager(target).build_changeset(
                batch['batch_base_files'], max_patch_chars=8000, max_total_chars=32000)
        return detail

    def mutate(pid, sync, response, validate, action):
        root, jobs, meta = lookup(pid)
        store = jobs.store

        def prepare():
            try:
                current = store.get_project_meta(pid)
            except ProjectNotFoundError as exc:
                raise HTTPException(404, '会话不存在') from exc
            if current['session_state'] != 'active' or current['created_at'] != meta['created_at']:
                raise HTTPException(409, '会话已关闭，请先恢复会话')
            validate(store.get_project_view(pid), store)
            return project_action(store, project_path(root, pid, meta), meta['mode'], meta['demo_scenario'],
                                  current['harness_config'], action)

        response.status_code = 200 if sync else 202
        detail = jobs.run(pid, sync, prepare)
        return enrich(detail, root) if sync else detail

    @app.post('/api/projects/{project_id}/stop')
    def stop(project_id: str):
        _, jobs, _ = lookup(project_id)
        with jobs.guard:
            if signal := jobs.running_projects.get(project_id):
                signal.set()
        return {'stopping': bool(signal)}

    def validate_conversation(view, store):
        if store.get_project_meta(view.project_id)['mode'] != 'live':
            raise HTTPException(409, '演示项目不支持真实对话')
        if view.status in {'waiting_approval', 'reconciling_operation'} or view.pending_approvals:
            raise HTTPException(409, '请先处理待审批或待核对的操作')

    @app.post('/api/projects/{project_id}/turn')
    def turn(project_id: str, body: conversation.Turn, response: Response) -> m.ProjectDetailResponse:
        if not body.text.strip():
            raise HTTPException(400, '消息不能为空')
        return mutate(project_id, body.sync, response, validate_conversation,
                      lambda pm: conversation.discuss(pm, project_id, body))

    @app.post('/api/projects/{project_id}/execute')
    def confirm(project_id: str, body: conversation.Confirmation, response: Response) -> m.ProjectDetailResponse:
        def validate(view, store):
            validate_conversation(view, store)
            flow = store.workflow(project_id)
            if (view.status != 'plan' or flow.mode != 'plan' or flow.plan != body.plan
                    or WorkspaceManager(store.get_project_meta(project_id)['workspace_path']).compute_snapshot()
                    != body.plan.snapshot):
                raise HTTPException(409, '计划已失效或工作区已变更，请重新规划并确认')
            cfg = store.get_project_meta(project_id)['harness_config']
            if cfg.resolve('pm').backend == m.HarnessBackend.CODEX and codex_sandbox() is False:
                raise HTTPException(409, 'Codex 沙箱实测未通过，仅支持对话和规划。请先修复隔离环境或更换执行引擎。')

        return mutate(project_id, body.sync, response, validate,
                      lambda pm: conversation.execute(pm, project_id, body.plan))

    @app.post('/api/projects/{project_id}/answer', responses={202: {'model': m.ProjectDetailResponse}})
    def answer(project_id: str, body: Answer, response: Response) -> m.ProjectDetailResponse:
        if lookup(project_id)[2]['mode'] == 'live':
            if not body.answer.strip() or len(body.answer) > 32000:
                raise HTTPException(400, '回答长度无效')
            return turn(project_id, conversation.Turn(text=body.answer, sync=body.sync), response)

        def validate(view, store):
            if not body.answer.strip() or not body.responder.strip():
                raise HTTPException(400, '回答及回答人不能为空')
            if view.status not in {'clarifying', 'waiting_user'}:
                raise HTTPException(400, '当前项目不在等待用户澄清或方案拍板状态')

        return mutate(project_id, body.sync, response, validate,
                      lambda pm: pm.answer_and_resume(project_id, body.answer, responder=body.responder))

    @app.post('/api/projects/{project_id}/approvals/{approval_id}', responses={202: {'model': m.ProjectDetailResponse}})
    def approve(project_id: str, approval_id: str, body: Approval, response: Response) -> m.ProjectDetailResponse:
        def validate(view, store):
            if not body.approver.strip():
                raise HTTPException(400, '审批人不能为空')
            if not any(r.approval_id == approval_id for r in store.list_approval_requests(project_id)):
                raise HTTPException(400, '项目中没有该审批申请')

        def resume(pm):
            flow = pm.store.workflow(project_id)
            if flow.mode == 'execute' and flow.plan:
                pm.workspace.authorized_scope = flow.plan.write_scope
            return pm.approve_and_resume(project_id, approval_id, approved=body.approved,
                                         approver=body.approver, reason=body.reason)
        return mutate(project_id, body.sync, response, validate, resume)

    @app.post('/api/projects/{project_id}/iterate', responses={202: {'model': m.ProjectDetailResponse}})
    def iterate(project_id: str, body: Iteration, response: Response) -> m.ProjectDetailResponse:
        if lookup(project_id)[2]['mode'] == 'live':
            if not body.feedback.strip() or len(body.feedback) > 32000:
                raise HTTPException(400, '反馈长度无效')
            return turn(project_id, conversation.Turn(text=body.feedback, sync=body.sync), response)

        def validate(view, store):
            if view.status != 'completed' or not body.feedback.strip():
                raise HTTPException(400, '增量迭代需要已交付项目和非空反馈')

        return mutate(project_id, body.sync, response, validate, lambda pm: pm.iterate(project_id, body.feedback))

    def stream_batch(jobs, pid, cursor):
        running = jobs.running(pid)
        try:
            meta = jobs.store.get_project_meta(pid)
            if meta['session_state'] != 'active':
                return [], None
            events, status, step = jobs.store.read_event_batch(pid, cursor)
        except ProjectNotFoundError:
            return [], None
        return events, {'project_id': pid, 'status': status, 'running': running, 'current_step': step}

    @app.get('/api/projects/{project_id}/events/stream', response_class=StreamingResponse)
    async def events(project_id: str, request: Request, after_seq: int = 0, once: bool = False):
        _, jobs, _ = await run_in_threadpool(lookup, project_id)
        last_id = request.headers.get('Last-Event-ID', '')
        cursor = max(after_seq, int(last_id) if last_id.isdecimal() else 0)

        async def stream():
            nonlocal cursor
            previous = None
            with broker.subscribe(project_id) as signal:
                while True:
                    signal.clear()
                    batch, state = await run_in_threadpool(stream_batch, jobs, project_id, cursor)
                    if state is None:
                        yield 'event: session_closed\ndata: {}\n\n'
                        return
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
