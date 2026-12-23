"""Local HTTP API for the project coordinator and its persistent event stream."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import secrets
import sqlite3
import time
from collections import deque
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, asynccontextmanager, contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Event, Lock
from typing import Annotated, Literal, NamedTuple
from urllib.parse import urlsplit
from uuid import uuid4

import yaml
from pydantic import Field
from fastapi import FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.gzip import GZipMiddleware
from starlette.staticfiles import StaticFiles

from pm_orchestrator import __version__, models as m
from pm_orchestrator import approvals, conversation, delivery, dispatch, memory, recovery, redispatch, usage
from pm_orchestrator.cancellation import Stopped, checkpoint, stop_signal
from pm_orchestrator.concurrency import ConcurrencyController, ConcurrencySettings
from pm_orchestrator.cross_review import ReviewBlocked
from pm_orchestrator.features import FeatureController, FeatureSettings
from pm_orchestrator.harness_login import HarnessLogins, LoginRequest
from pm_orchestrator.harness_rpc import DiscussionSessions, HarnessInterrupted, HarnessTimeout
from pm_orchestrator.harnesses import (
    CODEX_EFFORT_CAPS, CUSTOM_API_PRESETS, CustomAPIConfigStore, RoutingAgentRunner, gemini_catalog, list_harness_models,
    Sub2APICatalog, check_engine, check_review_sandbox, codex_catalog, codex_sandbox, preset_effort, probe_antigravity,
    probe_codex,
)
from pm_orchestrator.cli import DEMO_REQUESTS, DemoRunner
from pm_orchestrator.interfaces import OrchestratorError, PolicyViolationError, ProjectNotFoundError, WorkspaceChangedError
from pm_orchestrator.llm import OpenAICompatibleClient
from pm_orchestrator.orchestrator import PMOrchestrator
from pm_orchestrator.policy import PolicyEngine
from pm_orchestrator.project_session import WorkspacePathError, WorkspacePaths, approval_scope
from pm_orchestrator.registry import RoleRegistry
from pm_orchestrator.state import QueueChangedError, StateStore
from pm_orchestrator.verification import plan_warnings
from pm_orchestrator.verification_resume import verification_cursor
from pm_orchestrator.workspace import WorkspaceManager, _opaque_path
from pm_orchestrator.workspace_catalog import has_database, list_workspaces
from pm_orchestrator.workspace_history import load_selection, recent_with, resolve_saved, save_selection, valid_paths


logger = logging.getLogger(__name__)


class TokenLogin(m.StrictModel):
    token: str


class SwitchWorkspace(m.StrictModel):
    workspace: str
    create_if_missing: bool = False
    existing_only: bool = False


class MessageSearch(m.StrictModel):
    workspace: str = Field(min_length=1)
    query: str = Field(min_length=1, max_length=128)
    before: int | None = Field(default=None, ge=1, lt=2**53, strict=True)
    limit: int = Field(default=12, ge=1, le=20, strict=True)


class PrimarySession(m.StrictModel):
    workspace: str
    project_id: str = Field(min_length=1)
    created_at: str = Field(min_length=1)
    primary: bool = Field(strict=True)


class UpdateCustomAPI(m.StrictModel):
    preset: str | None = None
    base_url: str | None = None
    model: str | None = None
    api_key: str | None = Field(default=None, repr=False)
    timeout_seconds: float | None = None


class Deliver(m.StrictModel):
    sync: bool = False


class CreateProject(m.StrictModel):
    primary_workspace: str | None = None
    consultants: m.Consultants | None = None
    auto_execute: bool = Field(default=False, strict=True)
    workflow: Literal['chat', 'plan', 'assistant'] = 'plan'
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


HistoryLimit = Annotated[int | None, Header(alias='X-PM-History-Limit', ge=1, le=200)]
SessionCreatedAt = Annotated[str | None, Header(alias='X-PM-Session-Created-At', min_length=1, max_length=80)]


class HistoryRequest(m.StrictModel):
    workspace: str
    created_at: str
    kind: Literal['messages', 'events']
    before_seq: int = Field(ge=1, lt=2**63, strict=True)
    limit: int = Field(default=80, ge=1, le=200, strict=True)


class MemorySession(m.StrictModel):
    workspace: str
    created_at: str


class UsageSearch(MemorySession):
    group_by: usage.GroupBy = 'actor'
    offset: int = Field(default=0, ge=0, le=1_000_000)
    limit: int = Field(default=10, ge=1, le=50)


class MemorySearch(MemorySession):
    view: Literal['todo', 'decision', 'history', 'sources', 'members']
    query: str = Field(default='', max_length=128)
    source_id: str = Field(default='', max_length=128)
    offset: int = Field(default=0, ge=0, le=1_000_000)
    limit: int = Field(default=10, ge=1, le=50)


class MemoryUpdate(MemorySession):
    edit: memory.MemoryEdit


class ForgetMemory(MemorySession):
    actor: str = Field(min_length=1)
    updated_at: str | None


class Answer(m.StrictModel):
    answer: str
    responder: str = 'user'
    sync: bool = False


class Approval(m.StrictModel):
    approved: bool
    approver: str = ''  # Legacy clients. Only the authenticated principal identifies a decision maker.
    reason: str = ''
    sync: bool = False


class QueueAction(m.StrictModel):
    queue_action: Literal['add', 'cancel', 'pause', 'send']
    consultants: m.Consultants | None = None
    workspace: str
    created_at: str
    queued_id: str = Field(pattern=r'^[A-Za-z0-9_-]{16,96}$')
    mode: Literal['chat', 'plan', 'assistant'] = 'chat'
    text: str = Field(default='', max_length=32000)
    automatic: bool = Field(default=False, strict=True)
    sync: bool = False


class Iteration(m.StrictModel):
    feedback: str
    sync: bool = False


class Resume(m.StrictModel):
    sync: bool = False
    extra_rework: recovery.ExtraRework | None = None
    qa_recheck: recovery.QARecheck | None = None
    verification_key: str | None = Field(default=None, pattern=r'^[0-9a-f]{64}$')


SCENARIOS = {
    'button': ('按钮文案', '单成员交付与自测'), 'contract': ('前后端契约', '协商正常和异常返回样例'),
    'devops': ('受控发布', '人工审批后模拟发布候选版本'), 'full_team': ('全角色协作', '澄清权限需求，协商、实现并独立复核'),
}
HEARTBEAT_SECONDS = 15


def _public_event(event: m.ProjectEvent) -> m.ProjectEvent:
    # The file inventory belongs to the server's diff/recovery checkpoint.
    # Sending it with every detail and SSE replay exposes sensitive filenames
    # and adds one hash per repository file per batch to the client's history.
    if not {'batch_base_files', 'base_files'}.intersection(event.payload):
        return event
    payload = {key: value for key, value in event.payload.items() if key not in {'batch_base_files', 'base_files'}}
    return event.model_copy(update={'payload': payload})


def _public_detail(detail: m.ProjectDetailResponse) -> m.ProjectDetailResponse:
    if approvals.configured():
        for pending in detail.view.pending_approvals:
            pending.requires_principal = True
    if (window := detail.history) and len(detail.events) > window.limit:
        # The board still needs historical handoffs, decisions and checkpoints.
        # Omit older high-volume activity only. The audit view pages the contiguous
        # suffix; event_offset is the last missing sequence, not the number omitted.
        keep_from = detail.events[-window.limit].seq
        # A 202 response can precede the new start event. Never carry over a
        # completed job's activity (or every discussion since) in that gap.
        if detail.discussing:
            marker = next((e for e in reversed(detail.events) if e.event_type in {
                'conversation.started', 'conversation.completed', 'conversation.error', 'conversation.stopped'}), None)
            if marker and marker.event_type == 'conversation.started':
                keep_from = min(keep_from, marker.seq)
        if detail.executing:
            starts = {'plan.confirmed', 'project.started', 'iteration.planned', 'project.resumed'}
            boundaries = starts | {'project.completed', 'project.error', 'project.stopped'}
            marker = next((e for e in reversed(detail.events) if e.event_type in boundaries or
                           (e.event_type == 'conversation.started' and not e.payload.get('follow_up'))), None)
            if marker and marker.event_type in starts:
                keep_from = min(keep_from, marker.seq)
        visible = []
        for event in detail.events:
            # Keep the link from a user message to its public consultation excerpts.
            routine = event.event_type.startswith('conversation.') and event.event_type != 'conversation.consulting'
            if event.seq < keep_from and (routine or event.event_type in {'harness.activity', 'queue.changed'}):
                window.event_offset = event.seq
            else:
                visible.append(event)
        detail.events = visible
    detail.events = [_public_event(event) for event in detail.events]
    return detail


@contextmanager
def _check_workspace(path: str):
    """Don't consume a confirmation or stall an HTTP request behind another build."""
    workspace = WorkspaceManager(path)
    if not workspace.lock.acquire(blocking=False):
        raise HTTPException(409, '同一工作区有任务正在运行，请在结束后重试。原计划和断点已保留。')
    try:
        yield workspace
    finally:
        workspace.lock.release()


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
        self.running_projects: dict[str, dict[str, Event]] = {}
        self._preparing: dict[str, m.VerificationPreparation] = {}

    @staticmethod
    def _flags(tasks):
        return {'running': bool(tasks), 'executing': 'execution' in tasks, 'discussing': 'discussion' in tasks}

    def activity(self, pid):
        with self.guard:
            return self._flags(self.running_projects.get(pid, {}))

    def summaries(self, root, include_inactive):
        # Read the database outside the jobs lock. The sidebar needs only the
        # two live indicators, never a new event stream for each background job.
        summaries = self.store.list_projects(include_inactive=include_inactive, workspace=str(root))
        with self.guard:
            active = {pid: self._flags(tasks) for pid, tasks in self.running_projects.items()}
        return [p.model_copy(update=active[p.project_id]) if p.project_id in active else p for p in summaries]

    def detail(self, pid, history_limit=None):
        flags = self.activity(pid)
        detail = self.store.get_project_detail(pid, running=flags['running'], history_limit=history_limit).model_copy(update=flags)
        if detail.executing and detail.view.status == 'blocked':
            with self.guard:
                marker = self._preparing.get(pid)
            if marker and verification_cursor(detail.events) == marker.after_seq:
                detail.verification_preparation = marker
        return detail

    def run(self, pid, sync, prepare, *, lane='execution', follow_up=False, approval=False, history_limit=None,
            verification=False):
        # Only a read-only follow-up may overlap an execution or its approval.
        with self.guard:
            tasks = self.running_projects.setdefault(pid, {})
            if lane in tasks or (tasks and not (follow_up or approval)):
                raise HTTPException(409, '该项目正在运行')
            cancel = tasks[lane] = Event()

        def release():
            with self.guard:
                tasks.pop(lane)
                if lane == 'execution':
                    self._preparing.pop(pid, None)
                if not tasks:
                    del self.running_projects[pid]
            self.broker.notify(pid)

        def execute():
            token = stop_signal.set(cancel)
            try:
                action()
            except recovery.VerificationChanged as exc:
                # No new work started. Keep the old launch receipts intact for a fresh confirmation.
                if sync:
                    raise HTTPException(409, str(exc)) from exc
                self.store.save_message(m.ConversationMessage(message_id=f'msg-{uuid4().hex}', project_id=pid,
                    role='system', actor='system', kind='status', content=str(exc)))
            except QueueChangedError as exc:
                # Another tab changed the queue before the user message was committed.
                # No discussion started and the project status must remain unchanged.
                if sync:
                    raise HTTPException(409, str(exc)) from exc
            except Stopped:
                status = self.store.get_project_view(pid).status
                if not follow_up and status not in {'waiting_approval', 'reconciling_operation', 'completed'}:
                    self.store.update_project_status(pid, status='stopped')
                notice = '已停止本轮讨论。' if follow_up else '已停止。已写入的改动保留，可继续讨论或重新规划。'
                self.store.save_message(m.ConversationMessage(message_id=f'msg-{uuid4().hex}', project_id=pid,
                    role='system', actor='system', kind='status', content=notice))
                self.store.append_event(m.ProjectEvent(project_id=pid, actor='system',
                    event_type='conversation.stopped' if follow_up else 'project.stopped'))
            except Exception as exc:
                status = self.store.get_project_view(pid).status
                if not follow_up and status in {'created', 'planning', 'execution'}:
                    self.store.update_project_status(pid, status='blocked', code_accepted=False)
                # SDK errors can include credential-bearing URLs or raw request bodies.
                detail = f'{"本轮讨论" if follow_up else "项目执行"}失败（{type(exc).__name__}）'
                if isinstance(exc, OrchestratorError):
                    detail = str(exc) or detail
                self.store.save_message(m.ConversationMessage(message_id=f'msg-{uuid4().hex}', project_id=pid,
                    role='system', actor='system', kind='error', content=detail))
                payload = {'error': detail}
                if isinstance(exc, (HarnessInterrupted, HarnessTimeout)):
                    payload.update(backend=exc.backend, interruption=exc.kind, submitted=exc.submitted)
                self.store.append_event(m.ProjectEvent(project_id=pid, actor='system',
                                                       event_type='conversation.error' if follow_up else 'project.error',
                                                       payload=payload))
                if sync:
                    raise HTTPException(409 if isinstance(exc, (WorkspaceChangedError, PolicyViolationError)) else 500, detail) from exc
            finally:
                stop_signal.reset(token)
                release()
            if sync:
                return self.detail(pid, history_limit)

        try:
            action = prepare()
            placeholder = None if sync else self.detail(pid, history_limit)
            # The 202 can precede the worker's first event. Acknowledge only
            # a validated resume and leave its checkpoint and grants intact.
            if verification and lane == 'execution' and placeholder and placeholder.events:
                qa = next((o for o in placeholder.view.work_orders if o.order_id in placeholder.current_order_ids
                           and o.role_id == 'qa' and o.status == 'blocked' and o.attempt_id), None)
                cursor = verification_cursor(placeholder.events)
                if qa and cursor is not None:
                    marker = m.VerificationPreparation(
                        order_id=qa.order_id, attempt_id=qa.attempt_id, spec_version=qa.spec_version,
                        snapshot=qa.base_snapshot, after_seq=cursor)
                    with self.guard:
                        self._preparing[pid] = marker
                    placeholder.verification_preparation = marker
            self.broker.notify(pid)
            if placeholder is not None:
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
        prefix = Path(path).parts[:1]
        if prefix == ('api',):
            raise HTTPException(404)
        try:
            response = await super().get_response(path, scope)
        except StarletteHTTPException as exc:
            if exc.status_code != 404 or prefix == ('assets',):
                raise
            response = await super().get_response('index.html', scope)
        if response.headers.get('content-type', '').startswith('text/html'):
            response.headers['Cache-Control'] = 'no-cache'
        return response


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
               auto_token: bool = False, features: FeatureSettings | None = None) -> FastAPI:
    initial_root = Path(workspace_dir).resolve()
    concurrency = ConcurrencyController(initial_root)
    feature_controller = FeatureController(initial_root, initial=features)
    custom_api_store = CustomAPIConfigStore(initial_root, env_file)
    sub2api_catalog = Sub2APICatalog()
    expected_token = _resolve_token(initial_root, auth_token, auth_token_file, auto_token)
    delivery_config = delivery.configure(bool(expected_token))
    paths = WorkspacePaths(allowed_workspace_roots)
    broker = EventBroker()
    guard = Lock()
    stores: dict[Path, tuple[Path, ProjectJobs]] = {}
    recent = [str(initial_root)]
    known = [str(initial_root)]
    restore_failed = False
    active: WorkspaceContext

    def workspace_roles(root, *, include_disabled: bool = False):
        directory = root / '.pm-agent' / 'roles'
        try:
            if paths.allowed:
                for path in (directory, *directory.glob('*.yaml')):
                    resolved = path.resolve()
                    if not any(resolved.is_relative_to(allowed) for allowed in paths.allowed):
                        raise HTTPException(403, '角色配置超出允许的工作区范围')
            disabled = () if include_disabled else feature_controller.settings.disabled_roles
            return RoleRegistry.load_default([directory], disabled_roles=disabled)
        except (OrchestratorError, OSError, RuntimeError, ValueError, yaml.YAMLError) as exc:
            raise HTTPException(400, '工作区角色配置无法读取，请检查角色定义') from exc

    def activate(root: Path, *, persist: bool = False):
        nonlocal active, restore_failed
        registry = workspace_roles(root)
        path = Path(db_path) if db_path is not None else root / '.pm-agent' / 'state.db'
        with guard, ExitStack() as cleanup:
            if path in stores:
                jobs = stores[path][1]
            else:
                store = StateStore(path, on_message=broker.notify)
                cleanup.callback(store.close)
                store.add_event_listener(broker.on_event)
                jobs = ProjectJobs(store, broker)
                cleanup.callback(jobs.pool.shutdown)
            if persist:
                # Publish the new context only after the selection is durable.
                updated = recent_with(root, recent)
                opened = list(dict.fromkeys([str(root), *known]))
                try:
                    save_selection(initial_root, root, updated, opened)
                except (OSError, ValueError) as exc:
                    raise HTTPException(500, '无法保存工作区选择，仍在原工作区。请检查启动目录的写入权限。') from exc
                recent[:] = updated
                known[:] = opened
                restore_failed = False
            stores.setdefault(path, (root, jobs))
            cleanup.pop_all()
            active = WorkspaceContext(root, registry, jobs)
            return active, recent.copy()

    activate(initial_root)
    try:
        saved = load_selection(initial_root)
        history = valid_paths(saved.recent_workspaces, paths)
        # Older preference files only contained the last ten picker paths.
        # A task-only directory must not acquire an empty history on upgrade.
        opened = saved.workspaces or [str(p) for p in history if has_database(p)]
        known[:] = list(dict.fromkeys([saved.workspace, *opened, str(initial_root)]))
        selected = resolve_saved(saved.workspace, paths)
        if selected != initial_root:
            # A missing volume or a replaced folder must not create a blank database.
            if db_path is None and not has_database(selected):
                raise WorkspacePathError('原工作区数据库不可用')
            activate(selected)
        recent[:] = [str(p) for p in history] or [str(selected)]
    except (OSError, ValueError, sqlite3.Error, OrchestratorError, HTTPException):
        restore_failed = True
        logger.warning('无法恢复上次的工作区，已打开启动工作区。')
    logins = HarnessLogins()
    sessions = DiscussionSessions()

    def lookup(pid, created_at=None):
        with guard:
            candidates = sorted(stores.values(), key=lambda pair: pair[1] is not active.jobs)
        for root, jobs in candidates:
            try:
                meta = jobs.store.get_project_meta(pid)
            except ProjectNotFoundError:
                continue
            # The active workspace can change between two requests from the same
            # tab. Project IDs alone do not identify a session across databases.
            if created_at is not None and meta['created_at'] != created_at:
                raise HTTPException(409, '会话已变更，请刷新后重试')
            return root, jobs, meta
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
    # Historical sessions can be several MB. Starlette leaves event streams
    # uncompressed so the proxy can forward each update immediately.
    app.add_middleware(GZipMiddleware, minimum_size=2048, compresslevel=4)
    session = (hmac.new(expected_token.encode(), b'pm-orchestrator-web-session-v1', hashlib.sha256).hexdigest()
               if expected_token else None)
    failures: deque[tuple[float, str]] = deque()

    @app.exception_handler(WorkspacePathError)
    async def workspace_error(request: Request, exc: WorkspacePathError):
        return JSONResponse({'detail': str(exc)}, status_code=403 if exc.forbidden else 400)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError):
        # FastAPI includes rejected input in 422 responses by default. These
        # two forms can contain an entire key or a private search phrase.
        hint = {'/api/harnesses/custom-api': '请核对接口地址、模型与密钥的格式',
                '/api/workspace/messages/search': '请核对搜索关键词、工作区和分页参数'}.get(request.url.path)
        if hint:
            return JSONResponse({'detail': hint}, status_code=422, headers={'Cache-Control': 'no-store'})
        return await request_validation_exception_handler(request, exc)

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
    app.add_middleware(CORSMiddleware, allow_origins=origins, allow_methods=['GET', 'POST', 'PUT'], allow_headers=['*'])

    def resolve_custom_api(root):
        try:
            return custom_api_store.resolve(root)
        except OrchestratorError as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.get('/api/harnesses')
    def harnesses():
        root, _, jobs = active
        view = custom_api_store.view(root)
        names = {'deepseek': 'DeepSeek', 'openrouter': 'OpenRouter', 'siliconflow': '硅基流动 SiliconFlow',
                 'gemini': 'Gemini', 'openai': 'OpenAI 官方', 'custom': '自定义兼容网关'}
        label = 'Gemini · 兼容接口' if view.preset == 'gemini' else '自定义兼容接口'
        api = m.HarnessStatus(backend='custom_api', display_name=label, available=True,
            authenticated=view.configured, default_model=view.model,
            detail='已配置（未联网验证）' if view.configured else '请配置 API Key')
        return {'harnesses': [probe_codex(), probe_antigravity(), api], 'custom_api': view,
                'codex_effort_caps': CODEX_EFFORT_CAPS,
                'defaults': jobs.store.harness_defaults(str(root)),
                'web_login_enabled': bool(expected_token),
                'presets': [dict(id=k, display_name=names[k], **v) for k, v in CUSTOM_API_PRESETS.items()]}

    @app.post('/api/harnesses/{backend}/check')
    def check(backend: Literal['codex', 'antigravity'], model: str | None = None):
        return check_engine(backend, model, PolicyEngine())

    @app.get('/api/concurrency')
    def concurrency_limits():
        status = concurrency.status()
        return {'settings': status.pop('settings'), 'status': status}

    @app.put('/api/concurrency')
    def update_concurrency(settings: ConcurrencySettings):
        try:
            concurrency.update(settings)
        except OSError as exc:
            raise HTTPException(500, '并发设置写入失败') from exc
        return concurrency_limits()

    @app.get('/api/features')
    def get_features():
        return {'settings': feature_controller.settings}

    @app.put('/api/features')
    def update_features(settings: FeatureSettings):
        nonlocal active
        try:
            updated = feature_controller.update(settings)
        except (OSError, OrchestratorError) as exc:
            raise HTTPException(500, '模块开关写入失败') from exc
        with guard:
            current = active
        refreshed = workspace_roles(current.root)
        with guard:
            if active.root == current.root:
                active = WorkspaceContext(active.root, refreshed, active.jobs)
        return {'settings': updated}

    @app.get('/api/harnesses/{backend}/models')
    def models(backend: m.HarnessBackend, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        config = resolve_custom_api(active.root) if backend == m.HarnessBackend.CUSTOM_API else None
        try:
            if backend == m.HarnessBackend.CODEX:
                return codex_catalog(sub2api_catalog.refresh())
            names = list_harness_models(backend, config)
            if backend == m.HarnessBackend.ANTIGRAVITY:
                options = {name: {'efforts': [level], 'fast': False} for name in names
                           if (level := preset_effort(backend, name))}
                return {'models': names, 'options': options}
            if config and (catalog := gemini_catalog(config, names)):
                return catalog
            return {'models': names}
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
                custom_api_store.update(**body.model_dump(exclude_unset=True))
        except (OrchestratorError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from exc
        return harnesses()

    def check_consultants(registry, config, consultants):
        if issue := conversation.consultation_issue(registry, config, consultants):
            raise HTTPException(409, issue)

    def project_action(store, target, mode, scenario, harness_cfg, action, *, pid, auto_execute=False, lane='execution', follow_up=False,
                       authorized_scope=None, review_backends=None, consultants=None):
        if consultants is not None and (mode != 'live' or auto_execute):
            raise HTTPException(400, '点名咨询只用于真实对话或规划，不能自动开工')
        can_deliver = delivery.enabled(delivery_config, target, mode)
        if auto_execute and not can_deliver:
            raise HTTPException(403, '该工作区未授权自动交付')
        config = None
        if mode == 'live':
            required = review_backends if review_backends is not None else {harness_cfg.resolve('pm').backend}
            if m.HarnessBackend.CUSTOM_API in required:
                config = resolve_custom_api(target)
            for backend, probe in ((m.HarnessBackend.CODEX, probe_codex), (m.HarnessBackend.ANTIGRAVITY, probe_antigravity)):
                if backend in required:
                    status = probe()
                    if not status.available or not status.authenticated:
                        raise HTTPException(400, f'{status.display_name} 不可用：{status.detail}')
        role_root = target if mode == 'live' else target.parents[2]
        active_features = feature_controller.settings if mode == 'live' else FeatureSettings.full()
        registry = workspace_roles(role_root, include_disabled=mode == 'demo')
        check_consultants(registry, harness_cfg, consultants)

        def emit(event):
            if event.event_type == 'harness.activity':
                event.payload['lane'] = lane
            store.append_event(event)

        def run():
            policy = PolicyEngine()
            with ExitStack() as resources:
                workspace = WorkspaceManager(target)
                workspace.authorized_scope = authorized_scope
                if mode == 'demo':
                    runner = DemoRunner(scenario, workspace, policy)
                else:
                    client = OpenAICompatibleClient(config) if config else None
                    if client:
                        resources.callback(client.client.close)
                    runner = RoutingAgentRunner(policy, workspace, harness_cfg, llm=client, config_root=initial_root,
                        settings_file=env_file, pm_role=registry.get('pm'), event_sink=emit,
                        concurrency=concurrency, usage_sink=store.save_usage)
                    resources.callback(runner.close)
                    runner.sessions = sessions
                if not follow_up:
                    # A different project can own this directory for an entire
                    # build. Keep a queued user's Stop effective during the wait.
                    while not workspace.lock.acquire(timeout=0.2):
                        checkpoint()
                    resources.callback(workspace.lock.release)
                checkpoint()
                pm = PMOrchestrator(registry, store, policy, workspace, runner, features=active_features)
                pm.auto_delivery_enabled, pm.auto_execute = can_deliver, auto_execute
                if not can_deliver or lane != 'execution':
                    return action(pm)
                events = store.list_events(pid)
                cursor = events[-1].seq if events else 0
                revision = store.workflow(pid).revision
                action(pm)
                if auto_execute:
                    checkpoint()
                    flow = store.workflow(pid)
                    plan = flow.plan
                    if not plan or plan.revision <= revision or flow.mode != 'plan':
                        return  # A clarification consumes this one-turn authorization.
                    if not plan.write_scope or not all(delivery.allowed(path) for path in plan.write_scope):
                        raise PolicyViolationError('自动执行范围限于 src/travel_agent、tests 和 README.md，请调整计划')
                    if workspace.compute_snapshot() != plan.snapshot:
                        raise WorkspaceChangedError('规划期间工作区已变化，请重新规划')
                    if harness_cfg.resolve('pm').backend == m.HarnessBackend.CODEX and codex_sandbox() is False:
                        raise PolicyViolationError('Codex 沙箱实测未通过，已保留计划')
                    conversation.confirm_plan(store, pid, plan)
                    conversation.execute(pm, pid, plan)
                if delivery.automatic_completion(store.list_events(pid), cursor):
                    view = store.get_project_view(pid)
                    if view.code_accepted and not view.deployed_to_production:
                        store.pause_queue(pid)
                        delivery.deliver(store, pid, workspace, delivery_config)

        return run

    @app.get('/api/health')
    def health(request: Request):
        if not authenticated(request):
            return {'status': 'ok', 'version': __version__}
        return {'status': 'ok', 'workspace': str(active.root), 'version': __version__}

    @app.get('/api/config')
    def config():
        with guard:
            context, history, fallback = active, recent.copy(), restore_failed
        return public_config(context, history, fallback)

    def public_config(context, history, fallback=False):
        root = context.root
        primary = context.jobs.store.primary_session(str(root))
        llm = {'configured': False, 'provider_mode': 'unconfigured', 'base_url': None, 'model': 'gpt-4.1-mini'}
        view = custom_api_store.view(root)
        if view.configured:
            official = not view.base_url or urlsplit(view.base_url).hostname == 'api.openai.com'
            llm = {'configured': True, 'provider_mode': 'openai_official' if official else 'openai_compatible',
                   'base_url': view.base_url, 'model': view.model}
        # The legacy environment-backed config endpoint exposes no key metadata.
        public_view = view if custom_api_store.path.exists() else view.model_dump(exclude={'masked_api_key'})
        return {'workspace': str(root), 'default_workspace': str(initial_root), 'custom_api': public_view,
                'workspace_restore_failed': fallback,
                'primary_project_id': primary[0] if primary else None,
                'primary_created_at': primary[1] if primary else None,
                'auto_delivery_enabled': delivery.enabled(delivery_config, root),
                'recent_workspaces': history, 'llm': llm, 'features': feature_controller.settings, 'demo_scenarios': [
            {'id': key, 'title': title, 'request': DEMO_REQUESTS[key], 'description': text, 'supports_interactive': key == 'full_team'}
            for key, (title, text) in SCENARIOS.items()]}

    @app.get('/api/workspaces')
    def workspaces(response: Response, include_sessions: bool = False, workspace: str | None = None):
        with guard:
            root, opened = active.root, known.copy()
        response.headers['Cache-Control'] = 'no-store'
        entries = list_workspaces(root, opened, paths, fixed_db=Path(db_path) if db_path is not None else None,
                                  include_sessions=include_sessions, workspace=workspace)
        return {'workspace': str(root), 'workspaces': entries}

    @app.get('/api/workspaces/browse')
    def browse(path: str | None = None):
        with guard:
            root, history = active.root, recent.copy()
        target = paths.resolve(str(root) if path is None else path, root)

        def flags(folder):
            return {'is_git_repo': (folder / '.git').exists(),
                    'has_pm_state': (folder / '.pm-agent' / 'state.db').is_file()}

        entries = []
        try:
            for child in sorted(target.iterdir(), key=lambda p: p.name.casefold()):
                if (child.name.startswith('.') or child.name in {'node_modules', '__pycache__'}
                        or _opaque_path(child.name) or not child.is_dir()):
                    continue
                try:
                    folder = paths.resolve(str(child), root)
                except WorkspacePathError:
                    continue
                entries.append({'name': child.name, 'path': str(folder), **flags(folder)})
                if len(entries) == 200:
                    break
        except OSError as exc:
            raise HTTPException(400, '无法读取目录') from exc
        return {'current_path': str(target), 'parent_path': str(target.parent) if target.parent != target else None,
                'recent_workspaces': history, 'entries': entries, **flags(target)}

    @app.post('/api/workspace')
    def switch(body: SwitchWorkspace):
        if body.existing_only:
            # A stale sidebar entry must neither follow a new link nor create a database.
            target = resolve_saved(body.workspace, paths)
            if db_path is None and not has_database(target):
                raise HTTPException(409, '工作区已不可用，请刷新工作区列表。')
        else:
            target = paths.resolve(body.workspace, active.root, body.create_if_missing)
        try:
            context, history = activate(target, persist=True)
        except (OSError, sqlite3.Error) as exc:
            raise HTTPException(400, '无法打开工作区数据库，仍在原工作区。') from exc
        return public_config(context, history)

    @app.post('/api/workspace/messages/search')
    def search_messages(body: MessageSearch, response: Response):
        context = active
        if body.workspace != str(context.root):
            raise HTTPException(409, '工作区已切换，请刷新后重试')
        if not (query := body.query.strip()):
            raise HTTPException(422, '请输入要查找的消息内容')
        # A fixed database can be shared across workspaces. In that case,
        # only include sessions explicitly bound to this directory.
        page = context.jobs.store.search_messages(query, before=body.before, limit=body.limit,
            target=body.workspace if db_path is not None else None)
        if active is not context:
            raise HTTPException(409, '工作区已切换，请刷新后重试')
        response.headers['Cache-Control'] = 'no-store'
        return {'workspace': body.workspace, **page}

    @app.put('/api/workspace/primary-session')
    def primary_session(body: PrimarySession):
        root, _, jobs = active
        if body.workspace != str(root):
            raise HTTPException(409, '工作区已切换，请刷新后重试')
        # This is a navigation preference only. Do not start a job or consult another workspace's store.
        try:
            meta = jobs.store.get_project_meta(body.project_id)
            if meta['mode'] != 'live' or not meta.get('workspace_path'):
                raise HTTPException(409, '仅真实工作台会话可设为主会话')
            target = str(paths.project(root, body.project_id, meta)) if body.primary else meta['workspace_path']
            jobs.store.set_primary_session(body.workspace, body.project_id, created_at=body.created_at,
                                           target=target, primary=body.primary)
        except ProjectNotFoundError as exc:
            raise HTTPException(404, '会话不存在') from exc
        except WorkspacePathError:
            raise
        except OrchestratorError as exc:
            raise HTTPException(409, str(exc)) from exc
        return {'primary_project_id': jobs.store.primary_project_id(body.workspace)}

    @app.get('/api/roles')
    def roles(workspace: str | None = None):
        context = active
        registry = context.registry if workspace is None else workspace_roles(
            paths.resolve(workspace, context.root, allow_missing=True))
        return {'roles': registry.list_roles()}

    @app.get('/api/projects')
    def projects(include_inactive: bool = False, workspace: str | None = None):
        root, _, jobs = active
        if workspace is not None and workspace != str(root):
            raise HTTPException(409, '工作区已切换，请刷新后重试')
        return {'projects': jobs.summaries(root, include_inactive)}

    @contextmanager
    def live_session(pid: str, body: MemorySession):
        root, _, jobs = active
        if body.workspace != str(root):
            raise HTTPException(409, '工作区已切换，请刷新后重试')
        with jobs.guard:
            try:
                meta = jobs.store.get_project_meta(pid)
                if meta['created_at'] != body.created_at or meta['session_state'] != 'active' or meta['mode'] != 'live':
                    raise HTTPException(409, '此会话已变更或不支持此操作')
                lanes = jobs.running_projects.get(pid, {})
                if isinstance(body, ForgetMemory) and lanes:
                    raise HTTPException(409, '请等任务结束后再清除成员记忆')
                if isinstance(body, MemoryUpdate) and lanes and (
                        'discussion' in lanes or jobs.store.workflow(pid).mode != 'execute'):
                    raise HTTPException(409, 'PM 正在更新记忆，请稍后重试')
                yield jobs.store
            except ProjectNotFoundError as exc:
                raise HTTPException(404, '会话不存在') from exc
            except OrchestratorError as exc:
                raise HTTPException(409, str(exc)) from exc

    @app.post('/api/projects/{project_id}/usage')
    def project_usage(project_id: str, body: UsageSearch):
        with live_session(project_id, body) as store:
            return store.usage_summary(project_id, group_by=body.group_by, offset=body.offset, limit=body.limit)

    @app.post('/api/projects/{project_id}/memory/search')
    def search_memory(project_id: str, body: MemorySearch):
        with live_session(project_id, body) as store:
            if body.view == 'members':
                rows = store.memory_headers(project_id)[body.offset:body.offset + body.limit + 1]
            elif body.view == 'sources':
                rows = store.memory_sources(project_id, query=body.query, source_id=body.source_id,
                                            offset=body.offset, limit=body.limit + 1)
            else:
                history = body.view == 'history'
                rows = store.memory_entries(project_id, history=history, kind='' if history else body.view,
                                            query=body.query, offset=body.offset, limit=body.limit + 1)
            return {'rows': rows[:body.limit], 'has_more': len(rows) > body.limit}

    @app.post('/api/projects/{project_id}/memory')
    def update_memory(project_id: str, body: MemoryUpdate) -> m.MemoryEntry:
        with live_session(project_id, body) as store:
            return memory.edit_memory(store, project_id, body.edit)

    @app.post('/api/projects/{project_id}/memory/forget', status_code=204)
    def forget_memory(project_id: str, body: ForgetMemory):
        with live_session(project_id, body) as store:
            store.forget_memory(project_id, body.actor, body.updated_at)
        sessions.close(project_id)
        return Response(status_code=204)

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
    def create(body: CreateProject, response: Response, history_limit: HistoryLimit = None) -> m.ProjectDetailResponse:
        root, _, jobs = active
        store = jobs.store
        if body.consultants is not None and (body.mode != 'live' or body.auto_execute):
            raise HTTPException(400, '点名咨询只用于真实对话或规划，不能自动开工')
        if body.primary_workspace is not None:
            if (body.primary_workspace != str(root) or body.mode != 'live' or body.auto_execute
                    or body.workspace_path not in (None, str(root)) or body.create_workspace_if_missing):
                raise HTTPException(409, '请从当前工作区发起主会话，首条消息只支持对话或规划')
            if store.primary_project_id(str(root)):
                raise HTTPException(409, '已有主会话，请刷新后继续对话。本条消息尚未发送。')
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

        if body.auto_execute and (body.mode != 'live' or body.workflow != 'plan'):
            raise HTTPException(400, '只有真实规划可以自动执行')
        lane = 'discussion' if body.mode == 'live' and not body.auto_execute else 'execution'

        def prepare():
            try:
                store.get_project_meta(pid)
            except ProjectNotFoundError:
                pass
            else:
                raise HTTPException(409, '项目编号已存在')
            if body.mode == 'demo':
                target = paths.demo(root, pid)
                try:
                    target.mkdir(parents=True, exist_ok=False)
                except FileExistsError as exc:
                    raise HTTPException(409, '演示目录已存在') from exc
            else:
                target = paths.resolve(body.workspace_path if body.workspace_path is not None else str(root),
                                           root, body.create_workspace_if_missing and not body.auto_execute)
            harness_cfg = body.harness_config or (store.harness_defaults(str(root)) if body.mode == 'live' else None) or m.ProjectHarnessConfig()
            def start(pm):
                if body.mode == 'live':
                    return conversation.discuss(pm, pid, conversation.Turn(text=request, mode=body.workflow, consultants=body.consultants,
                                                attachments=body.attachments, auto_execute=body.auto_execute), body.change_intent)
                return pm.start_project(request, project_id=pid, interactive=body.interactive,
                                        resume_created=True, change_intent=body.change_intent)

            action = project_action(store, target, body.mode, scenario, harness_cfg, start, pid=pid,
                                    lane=lane, auto_execute=body.auto_execute, consultants=body.consultants)
            try:
                store.create_project(pid, request, '', mode=body.mode, demo_scenario=scenario, workspace_path=str(target),
                                     harness_config=harness_cfg, primary_workspace=body.primary_workspace)
            except OrchestratorError as exc:
                raise HTTPException(409, str(exc)) from exc
            with guard:
                # A project's target can differ from the workspace holding its history.
                updated = recent_with(root if body.mode == 'demo' else target, recent)
                if not restore_failed and updated != recent:
                    try:
                        save_selection(initial_root, active.root, updated, known)
                    except (OSError, ValueError):
                        # The project is already committed and must not be retried.
                        logger.warning('最近工作区列表未保存，已创建的会话不受影响。')
                recent[:] = updated
            return action

        response.status_code = 201 if body.sync else 202
        detail = jobs.run(pid, body.sync, prepare, lane=lane, history_limit=history_limit)
        return enrich(detail, root, store) if body.sync else _public_detail(delivery.present(detail, delivery_config))

    @app.get('/api/projects/{project_id}')
    def project(project_id: str, response: Response, history_limit: HistoryLimit = None,
                created_at: SessionCreatedAt = None) -> m.ProjectDetailResponse:
        root, jobs, _ = lookup(project_id, created_at)
        response.headers['Vary'] = 'X-PM-History-Limit, X-PM-Session-Created-At'
        response.headers['Cache-Control'] = 'no-store'
        detail = jobs.detail(project_id, history_limit)
        if created_at is not None and detail.created_at != created_at:
            raise HTTPException(409, '会话已变更，请刷新后重试')
        return enrich(detail, root, jobs.store)

    @app.post('/api/projects/{project_id}/history')
    def history(project_id: str, body: HistoryRequest):
        root, jobs, meta = lookup(project_id)
        target = paths.project(root, project_id, meta, allow_missing=True)
        if str(target) != body.workspace:
            raise HTTPException(409, '历史记录所属目录已变化，请刷新')
        try:
            offset, rows = jobs.store.read_history(project_id, body.created_at, body.kind, body.before_seq, body.limit,
                                                   mode=meta['mode'], workspace_path=meta['workspace_path'])
        except ProjectNotFoundError as exc:
            raise HTTPException(404, '会话不存在') from exc
        except OrchestratorError as exc:
            raise HTTPException(409, str(exc)) from exc
        if body.kind == 'events':
            rows = [_public_event(event) for event in rows]
        return dict(project_id=project_id, workspace=str(target), created_at=body.created_at,
                    kind=body.kind, before_seq=body.before_seq, offset=offset, rows=rows)

    def dispatch_issue(store, pid, target, config, flow):
        if flow.mode != 'plan' or not flow.plan or not flow.plan.dispatch_preview:
            return ''
        preview = flow.plan.dispatch_preview
        try:
            registry = workspace_roles(target)
        except HTTPException:
            return '当前角色配置不可用，请检查配置后更新计划'
        if preview.context_key != dispatch.context_key(config, feature_controller.settings, registry):
            return '模型、角色或模块配置已变化，请更新计划后核对派工预览'
        if preview.decision_refs != {i.item_id: i.version for i in memory.confirmed_decisions(store, pid, flow)}:
            return '适用的团队决策已变化，请更新计划后核对派工预览'
        return ''

    def retry_proposal(detail, workspace, snapshot, store):
        flags = feature_controller.settings
        if not flags.work_orders_enabled or not flags.qa_enabled:
            return None
        try:
            registry = workspace_roles(Path(workspace.root_path))
            return redispatch.prepare(detail, workspace, snapshot, flags, registry, store, config_store=custom_api_store)
        except ReviewBlocked as exc:
            detail.plan_warnings = [str(exc)]
            return None
        except (HTTPException, OSError, OrchestratorError):
            # A preview must never make the original history unreadable.
            return None

    def enrich(detail, root, store):
        meta = {'workspace_path': detail.workspace_path, 'mode': detail.mode}
        target = paths.project(root, detail.view.project_id, meta, allow_missing=True)
        detail.workspace_path = str(target)
        detail.dispatch_issue = dispatch_issue(store, detail.view.project_id, target, detail.harness_config, detail.workflow)
        detail.plan_warnings = plan_warnings(detail, feature_controller.settings)
        delivery.present(detail, delivery_config)
        marker = detail.view.batch_boundary(detail.events)
        batch = marker.payload if marker and marker.event_type == 'batch.started' else {}
        if (('batch_base_files' in batch or detail.view.status in {'blocked', 'stopped', 'plan'})
                and target.is_dir() and not detail.executing):
            workspace = WorkspaceManager(target)
            if workspace.lock.acquire(blocking=False):
                try:
                    if detail.view.status == 'plan' and 'batch_base_files' not in batch:
                        return _public_detail(detail)
                    if 'batch_base_files' in batch:
                        detail.latest_changeset = workspace.build_changeset(
                            batch['batch_base_files'], max_patch_chars=8000, max_total_chars=32000, preview_files=100)
                        snapshot = detail.latest_changeset.result_snapshot
                    else:
                        snapshot = workspace.compute_snapshot()
                    if snapshot != detail.view.current_snapshot:
                        # Keep the immutable report for history. Only this response reflects local drift.
                        detail.candidate_changed = True
                        detail.view.code_accepted = False
                        detail.delivery_ready = False
                    current_features = feature_controller.settings if detail.mode == 'live' else FeatureSettings.full()
                    continuation = recovery.resolve_resume(detail, workspace, snapshot=snapshot, features=current_features)
                    detail.resume_available = continuation is not None
                    if continuation:
                        detail.verification_resume = continuation.verification
                    if not detail.resume_available and (issue := dispatch.blocked_assignment(detail)):
                        detail.dispatch_issue = issue
                        detail.plan_warnings = plan_warnings(detail, current_features)
                        if proposal := retry_proposal(detail, workspace, snapshot, store):
                            detail.redispatch = proposal.offer
                            detail.plan_warnings = plan_warnings(detail.model_copy(update={
                                'harness_config': proposal.config}), current_features)
                    detail.extra_rework_order_ids = recovery.available_rework(
                        detail, snapshot, features=current_features)
                finally:
                    workspace.lock.release()
            else:
                detail.workspace_busy = True
        return _public_detail(detail)

    def mutate(pid, sync, response, validate, action, *, history_limit, lane='execution', follow_up=False, approval=False,
               on_admit=None, auto_execute=False, created_at=None, consultants=None, discussion=None, queue=None,
               verification=False):
        root, jobs, meta = lookup(pid, created_at)
        store = jobs.store

        def prepare():
            try:
                current = store.get_project_meta(pid)
            except ProjectNotFoundError as exc:
                raise HTTPException(404, '会话不存在') from exc
            if current['session_state'] != 'active' or current['created_at'] != meta['created_at']:
                raise HTTPException(409, '会话已关闭，请先恢复会话')
            target = paths.project(root, pid, current)
            view = store.get_project_view(pid)
            review_backends = validate(view, store)
            if (follow_up and lane == 'discussion' and discussion and conversation.is_continue_request(discussion)
                    and view.status in {'blocked', 'stopped'} and not jobs.activity(pid)['executing']):
                # A status lookup needs no engine, and can never enter the execution/delivery lane.
                return lambda: conversation.explain_continuation(
                    store, pid, discussion, lambda: enrich(store.get_project_detail(pid, history_limit=1), root, store),
                    queued_id=queue.queued_id if queue else '', queue_automatic=bool(queue and queue.automatic))
            try:
                scope = approval_scope(current, store.workflow(pid)) if approval else None
            except OrchestratorError as exc:
                raise HTTPException(409, str(exc)) from exc
            job = project_action(store, target, current['mode'], current['demo_scenario'],
                                 current['harness_config'], action, lane=lane, follow_up=follow_up,
                                 authorized_scope=scope, pid=pid, auto_execute=auto_execute, review_backends=review_backends,
                                 consultants=consultants)
            if on_admit:
                on_admit(store)
            return job

        response.status_code = 200 if sync else 202
        detail = jobs.run(pid, sync, prepare, lane=lane, follow_up=follow_up, approval=approval, history_limit=history_limit,
                          verification=verification)
        return enrich(detail, root, store) if sync else _public_detail(delivery.present(detail, delivery_config))

    @app.post('/api/projects/{project_id}/stop')
    def stop(project_id: str, lane: Literal['discussion', 'execution'] | None = None,
             created_at: SessionCreatedAt = None):
        _, jobs, _ = lookup(project_id, created_at)
        with jobs.guard:
            if created_at is not None and jobs.store.get_project_meta(project_id)['created_at'] != created_at:
                raise HTTPException(409, '会话已变更，请刷新后重试')
            signals = [event for key, event in jobs.running_projects.get(project_id, {}).items()
                       if lane is None or key == lane]
            for signal in signals:
                signal.set()
            if lane in (None, 'discussion'):
                jobs.store.pause_queue(project_id)
        return {'stopping': bool(signals)}

    def validate_conversation(view, store, *, follow_up=False):
        if store.get_project_meta(view.project_id)['mode'] != 'live':
            raise HTTPException(409, '演示项目不支持真实对话')
        if not follow_up and (view.status in {'waiting_approval', 'reconciling_operation'} or view.pending_approvals):
            raise HTTPException(409, '请先处理待审批或待核对的操作')

    def turn_is_follow_up(store, pid, mode, view=None):
        if mode == 'plan' or store.workflow(pid).mode != 'execute':
            return False
        # The assistant may propose a new revision only after execution has finished.
        return mode == 'chat' or (view or store.get_project_view(pid)).status != 'completed'

    @app.post('/api/projects/{project_id}/queue')
    def queued_turn(project_id: str, body: QueueAction, response: Response,
                    history_limit: HistoryLimit = None) -> m.ProjectDetailResponse:
        root, jobs, meta = lookup(project_id)
        target = paths.project(root, project_id, meta)
        if (body.created_at != meta['created_at'] or body.workspace != str(target)
                or meta['session_state'] != 'active' or meta['mode'] != 'live'):
            raise HTTPException(409, '排队消息所属会话已变化，请刷新')
        if body.queue_action != 'send':
            if body.automatic:
                raise HTTPException(422, '只有自动发送可指定 automatic')
            item = None
            if body.queue_action == 'add':
                if not body.text.strip() or conversation.is_review_resume(conversation.Turn(text=body.text)):
                    raise HTTPException(400, '只可排队普通文字消息，恢复或授权请单独操作')
                if body.consultants:
                    check_consultants(workspace_roles(target), meta['harness_config'], body.consultants)
                item = m.QueuedTurn(queued_id=body.queued_id, mode=body.mode, text=body.text, consultants=body.consultants)
            try:
                if body.queue_action == 'pause':
                    jobs.store.pause_queue(project_id, created_at=body.created_at, queued_id=body.queued_id)
                else:
                    jobs.store.queue_turn(project_id, body.created_at, body.queued_id, item)
            except OrchestratorError as exc:
                raise HTTPException(409, str(exc)) from exc
            return enrich(jobs.detail(project_id, history_limit), root, jobs.store)

        queue = jobs.store.pending_turns(project_id)
        if not any(q.queued_id == body.queued_id for q in queue):
            return enrich(jobs.detail(project_id, history_limit), root, jobs.store)  # Already delivered or cancelled.
        if queue[0].queued_id != body.queued_id:
            raise HTTPException(409, '请按排队顺序发送')
        # Reconstruct from server data only. A queued message never enters a command or approval route.
        item = queue[0]
        if item.paused and body.automatic:
            raise HTTPException(409, '排队消息已暂停，请手动继续')
        turn = conversation.Turn(text=item.text, mode=item.mode, consultants=item.consultants)
        follow_up = turn_is_follow_up(jobs.store, project_id, item.mode)

        def validate(view, store):
            validate_conversation(view, store, follow_up=follow_up)
            if (store is not jobs.store or store.get_project_meta(project_id)['created_at'] != body.created_at
                    or store.pending_turns(project_id)[:1] != [item]
                    or follow_up != turn_is_follow_up(store, project_id, item.mode, view)):
                raise HTTPException(409, '会话或消息队列已变化，请刷新')

        return mutate(project_id, body.sync, response, validate,
                      lambda pm: conversation.discuss(pm, project_id, turn, follow_up=follow_up,
                                                      queued_id=item.queued_id, queue_automatic=body.automatic),
                      history_limit=history_limit, follow_up=follow_up, lane='discussion', consultants=item.consultants,
                      created_at=body.created_at, discussion=turn, queue=body)

    @app.post('/api/projects/{project_id}/turn')
    def turn(project_id: str, body: conversation.Turn, response: Response,
             history_limit: HistoryLimit = None, created_at: SessionCreatedAt = None) -> m.ProjectDetailResponse:
        if body.auto_execute and body.mode != 'plan':
            raise HTTPException(400, '只有真实规划可以自动执行')
        if not body.text.strip():
            raise HTTPException(400, '消息不能为空')
        _, jobs, meta = lookup(project_id, created_at)
        created_at = meta['created_at']

        follow_up = turn_is_follow_up(jobs.store, project_id, body.mode)
        if follow_up and conversation.is_review_resume(body):
            return resume_project(project_id, body.sync, response, history_limit, created_at, review_command=body.text.strip())

        def validate(view, store):
            validate_conversation(view, store, follow_up=follow_up)
            if follow_up != turn_is_follow_up(store, project_id, body.mode, view):
                raise HTTPException(409, '计划状态已变化，请刷新后重试')

        def respond(pm):
            if follow_up:
                return conversation.discuss(pm, project_id, body, follow_up=True)
            return conversation.discuss(pm, project_id, body)
        return mutate(project_id, body.sync, response, validate, respond, history_limit=history_limit, follow_up=follow_up,
                      lane='execution' if body.auto_execute else 'discussion', auto_execute=body.auto_execute, created_at=created_at,
                      consultants=body.consultants, discussion=body)

    @app.post('/api/projects/{project_id}/deliver', responses={202: {'model': m.ProjectDetailResponse}})
    def deliver_project(project_id: str, body: Deliver, response: Response,
                        history_limit: HistoryLimit = None, created_at: SessionCreatedAt = None) -> m.ProjectDetailResponse:
        root, jobs, meta = lookup(project_id, created_at)
        target = paths.project(root, project_id, meta)
        if not delivery.enabled(delivery_config, target, meta['mode']):
            raise HTTPException(403, '该工作区未授权交付')

        def prepare():
            detail = jobs.store.get_project_detail(project_id)
            if detail.created_at != meta['created_at']:
                raise HTTPException(409, '会话已变更，请刷新后重试')
            with _check_workspace(str(target)) as workspace:
                try:
                    delivery.accepted(detail, workspace, delivery_config)
                    jobs.store.pause_queue(project_id, created_at=meta['created_at'])
                except (delivery.DeliveryError, OrchestratorError) as exc:
                    raise HTTPException(409, str(exc)) from exc

            def run():
                with workspace.lock:
                    delivery.deliver(jobs.store, project_id, workspace, delivery_config)
            return run

        response.status_code = 200 if body.sync else 202
        return enrich(jobs.run(project_id, body.sync, prepare, history_limit=history_limit), root, jobs.store)

    @app.post('/api/projects/{project_id}/execute')
    def confirm(project_id: str, body: conversation.Confirmation, response: Response,
                history_limit: HistoryLimit = None, created_at: SessionCreatedAt = None) -> m.ProjectDetailResponse:
        plan = body.plan
        proposal = None

        def checked_retry(store, workspace):
            detail = delivery.present(store.get_project_detail(project_id), delivery_config)
            if detail.workflow.plan != body.plan or detail.created_at != created_at:
                raise HTTPException(409, '原计划或会话已变化，请刷新后重试')
            snapshot = workspace.compute_snapshot()
            current = retry_proposal(detail, workspace, snapshot, store)
            if not current or current.offer.key != body.redispatch_key:
                raise HTTPException(409, '工作区、验收配置或原工单已变化，请刷新后核对重新派工条件')
            return current

        def validate(view, store):
            nonlocal proposal
            validate_conversation(view, store)
            flow = store.workflow(project_id)
            meta = store.get_project_meta(project_id)
            with _check_workspace(meta['workspace_path']) as workspace:
                if body.redispatch_key:
                    proposal = checked_retry(store, workspace)
                elif (view.status != 'plan' or flow.mode != 'plan' or flow.plan != body.plan
                        or workspace.compute_snapshot() != body.plan.snapshot):
                    raise HTTPException(409, '计划已失效或工作区已变更，请重新规划并确认')
            cfg = meta['harness_config']
            if issue := dispatch_issue(store, project_id, Path(meta['workspace_path']), cfg, flow):
                raise HTTPException(409, issue)
            required = proposal.backends if proposal else {cfg.resolve('pm').backend}
            if m.HarnessBackend.CODEX in required and codex_sandbox() is False:
                raise HTTPException(409, 'Codex 沙箱实测未通过，仅支持对话和规划。请先修复隔离环境或更换执行引擎。')
            return required

        def admit(store):
            nonlocal plan
            try:
                if proposal:
                    # Recheck after engine probes. A failed probe leaves the old batch untouched.
                    with _check_workspace(store.get_project_meta(project_id)['workspace_path']) as workspace:
                        checked_retry(store, workspace)
                        plan = body.plan.model_copy(update={'revision': body.plan.revision + 1, 'token': uuid4().hex})
                        conversation.confirm_plan(store, project_id, plan, body.rework_limit, replacing=body.plan)
                else:
                    conversation.confirm_plan(store, project_id, plan, body.rework_limit)
            except OrchestratorError as exc:
                raise HTTPException(409, str(exc)) from exc

        def run(pm):
            if proposal:
                # The action owns this runner. Do not persist resolved engine defaults to the session.
                pm.runner.harness_config = proposal.config
                return conversation.execute(pm, project_id, plan, redispatched=proposal.brief)
            return conversation.execute(pm, project_id, plan)

        return mutate(project_id, body.sync, response, validate,
                      run, history_limit=history_limit, on_admit=admit, created_at=created_at)

    @app.post('/api/projects/{project_id}/resume', responses={202: {'model': m.ProjectDetailResponse}})
    def resume_batch(project_id: str, body: Resume, response: Response,
                     history_limit: HistoryLimit = None, created_at: SessionCreatedAt = None) -> m.ProjectDetailResponse:
        return resume_project(project_id, body.sync, response, history_limit, created_at,
                              extra=body.extra_rework, qa_recheck=body.qa_recheck, verification_key=body.verification_key)

    def resume_project(project_id, sync, response, history_limit, created_at, *, review_command="", extra=None,
                       qa_recheck=None, verification_key=None):
        def validate(view, store):
            validate_conversation(view, store)
            detail = delivery.present(store.get_project_detail(project_id), delivery_config)
            if not detail.workspace_path or not Path(detail.workspace_path).is_dir():
                raise HTTPException(409, '工作区不存在，无法安全续跑')
            flags = feature_controller.settings
            if not flags.matches_execution_mode(detail.events):
                raise HTTPException(409, '工单系统开关已变化，请恢复原设置后继续，或重新规划')
            try:
                with _check_workspace(detail.workspace_path) as workspace:
                    plan = recovery.resolve_resume(detail, workspace, review_command=review_command, extra=extra,
                                                   qa_recheck=qa_recheck, features=flags)
                    verification = plan.verification if plan else None
                    if (verification_key != (verification.key if verification else None)
                            or verification and created_at != detail.created_at):
                        raise HTTPException(409, '验收断点、工作区或模型设置已变化，请刷新后重新核对')
                    if (plan and plan.phase in {'cross_review', 'qa_recheck', 'orders', 'rework'}
                            and hasattr(RoutingAgentRunner, 'model_bindings')):
                        # PM discussion and code review can use different engines.
                        # Resolve the exact QA/PM routes without sending any prompts.
                        routes = RoutingAgentRunner(PolicyEngine(), workspace, detail.harness_config,
                                                    config_root=initial_root, settings_file=env_file)
                        try:
                            selected = recovery.resume_backends(store, routes, detail, plan)
                            if selected is not None:
                                check_review_sandbox(selected, sandbox=codex_sandbox)
                                return selected
                        finally:
                            routes.close()
            except OrchestratorError as exc:
                raise HTTPException(409, str(exc)) from exc
            if not plan:
                raise HTTPException(409, '没有可安全恢复的断点，或工作区已变更')
            cfg = detail.harness_config
            required = {cfg.resolve(o.role_id, o.instance_id, o.routing_tier).backend for o in plan.members}
            required.add(cfg.resolve('pm').backend)
            if m.HarnessBackend.CODEX in required and codex_sandbox() is False:
                raise HTTPException(409, 'Codex 沙箱实测未通过，无法续跑')
        return mutate(project_id, sync, response, validate,
                      lambda pm: recovery.resume(pm, project_id, review_command=review_command, extra=extra,
                                                 qa_recheck=qa_recheck, verification_key=verification_key,
                                                 current_features=lambda: feature_controller.settings),
                      history_limit=history_limit, created_at=created_at, on_admit=lambda store: store.pause_queue(project_id),
                      verification=verification_key is not None)

    @app.post('/api/projects/{project_id}/answer', responses={202: {'model': m.ProjectDetailResponse}})
    def answer(project_id: str, body: Answer, response: Response, history_limit: HistoryLimit = None,
               created_at: SessionCreatedAt = None) -> m.ProjectDetailResponse:
        meta = lookup(project_id, created_at)[2]
        if meta['mode'] == 'live':
            if not body.answer.strip() or len(body.answer) > 32000:
                raise HTTPException(400, '回答长度无效')
            return turn(project_id, conversation.Turn(text=body.answer, sync=body.sync), response, history_limit, meta['created_at'])

        def validate(view, store):
            if not body.answer.strip() or not body.responder.strip():
                raise HTTPException(400, '回答及回答人不能为空')
            if view.status not in {'clarifying', 'waiting_user'}:
                raise HTTPException(400, '当前项目不在等待用户澄清或方案拍板状态')

        return mutate(project_id, body.sync, response, validate,
                      lambda pm: pm.answer_and_resume(project_id, body.answer, responder=body.responder),
                      history_limit=history_limit, created_at=meta['created_at'])

    @app.post('/api/projects/{project_id}/approvals/{approval_id}', responses={202: {'model': m.ProjectDetailResponse}})
    def approve(project_id: str, approval_id: str, body: Approval, response: Response, request: Request,
                history_limit: HistoryLimit = None, created_at: SessionCreatedAt = None) -> m.ProjectDetailResponse:
        proof = request.headers.get('x-pm-approval-token', '')
        actor = 'workspace-owner' if expected_token else 'local-owner'

        def validate(view, store):
            pending = next((r for r in store.list_approval_requests(project_id) if r.approval_id == approval_id), None)
            if not pending:
                raise HTTPException(400, '项目中没有该审批申请')
            try:
                target = paths.project(lookup(project_id, created_at)[0], project_id, store.get_project_meta(project_id))
                approvals.authorize(pending, str(target), token=proof, local_actor=actor)
            except PolicyViolationError as exc:
                raise HTTPException(403, str(exc)) from exc
            if body.approved and not feature_controller.settings.matches_execution_mode(store.list_events(project_id)):
                raise HTTPException(409, '工单系统开关已变化，请恢复原设置后审批，或拒绝操作并重新规划')

        def resume(pm):
            return pm.approve_and_resume(project_id, approval_id, approved=body.approved,
                                         approver=actor, approval_token=proof, reason=body.reason)
        return mutate(project_id, body.sync, response, validate, resume, history_limit=history_limit,
                      created_at=created_at, approval=True)

    @app.post('/api/projects/{project_id}/iterate', responses={202: {'model': m.ProjectDetailResponse}})
    def iterate(project_id: str, body: Iteration, response: Response, history_limit: HistoryLimit = None,
                created_at: SessionCreatedAt = None) -> m.ProjectDetailResponse:
        meta = lookup(project_id, created_at)[2]
        if meta['mode'] == 'live':
            if not body.feedback.strip() or len(body.feedback) > 32000:
                raise HTTPException(400, '反馈长度无效')
            return turn(project_id, conversation.Turn(text=body.feedback, sync=body.sync), response, history_limit, meta['created_at'])

        def validate(view, store):
            if view.status != 'completed' or not body.feedback.strip():
                raise HTTPException(400, '增量迭代需要已交付项目和非空反馈')

        return mutate(project_id, body.sync, response, validate,
                      lambda pm: pm.iterate(project_id, body.feedback), history_limit=history_limit, created_at=meta['created_at'])

    def stream_batch(jobs, pid, cursor, message_cursor, created_at):
        activity = jobs.activity(pid)
        try:
            events, messages, status, step = jobs.store.read_stream_batch(pid, cursor, message_cursor, created_at=created_at)
        except ProjectNotFoundError:
            return [], [], None
        return events, messages, {'project_id': pid, 'status': status, **activity, 'current_step': step}

    @app.get('/api/projects/{project_id}/events/stream', response_class=StreamingResponse)
    async def events(project_id: str, request: Request, after_seq: int = Query(0, ge=0, lt=2**63),
                     after_message_seq: int | None = Query(None, ge=0, lt=2**63), once: bool = False,
                     created_at: str | None = None):
        _, jobs, meta = await run_in_threadpool(lookup, project_id)
        # Bind even a legacy stream to the selected session for its whole lifetime.
        session_created = created_at if created_at is not None else meta['created_at']
        # EventSource resumes the two append-only sequences independently. Keep
        # numeric IDs for clients that subscribed only to the original event feed.
        def resume(value, last):
            return max(value, int(last)) if last.isdecimal() and len(last) <= 18 else value

        last_event, _, last_message = request.headers.get('Last-Event-ID', '').partition('.')
        cursor = resume(after_seq, last_event)
        message_cursor = None if after_message_seq is None else resume(after_message_seq, last_message)

        def frame_id():
            return str(cursor) if message_cursor is None else f'{cursor}.{message_cursor}'

        async def stream():
            nonlocal cursor, message_cursor
            previous = None
            with broker.subscribe(project_id) as signal:
                while True:
                    signal.clear()
                    batch, messages, state = await run_in_threadpool(
                        stream_batch, jobs, project_id, cursor, message_cursor, session_created)
                    if state is None:
                        yield 'event: session_closed\ndata: {}\n\n'
                        return
                    if message_cursor is not None:
                        for message in messages:
                            message_cursor += 1
                            data = json.dumps(dict(seq=message_cursor, message=message.model_dump(mode='json')),
                                              ensure_ascii=False)
                            yield f'event: project_message\nid: {frame_id()}\ndata: {data}\n\n'
                    for event in batch:
                        cursor = event.seq
                        yield f'event: project_event\nid: {frame_id()}\ndata: {_public_event(event).model_dump_json()}\n\n'
                    if state != previous:
                        previous = state
                        yield f'event: project_state\ndata: {json.dumps(state)}\n\n'
                    if once:
                        return
                    try:
                        interval = min(5, HEARTBEAT_SECONDS) if message_cursor is not None and state['running'] else HEARTBEAT_SECONDS
                        await asyncio.wait_for(signal.wait(), timeout=interval)
                    except TimeoutError:
                        if message_cursor is None:
                            yield ': heartbeat\n\n'
                        else:
                            yield 'event: project_heartbeat\ndata: {}\n\n'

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
