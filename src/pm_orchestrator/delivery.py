"""Host-owned delivery for an authenticated, explicitly provisioned Trip workspace."""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from pm_orchestrator import models as m
from pm_orchestrator.cancellation import Stopped, checkpoint
from pm_orchestrator.delivery_git import DeliveryError, Repository, UncertainPush, allowed as allowed, require
from pm_orchestrator.delivery_runtime import Runtime
from pm_orchestrator.workspace import WorkspaceManager
from pm_orchestrator.delivery_tests import run_tests

logger = logging.getLogger(__name__)


class Bootstrap(m.StrictModel):
    project_id: str
    snapshot: str
    parent: str
    scope: list[str]


class Config(m.StrictModel):
    workspace: Path
    releases: Path
    remote: str
    bootstrap: Bootstrap | None = None


def configure(authenticated: bool) -> Config | None:
    name = os.getenv('PM_DELIVERY_CONFIG')
    if not name or not authenticated:
        return None
    try:
        path = Path(name)
        stat = path.stat()
        require(path.resolve() == path and stat.st_uid == os.getuid() and not stat.st_mode & 0o077,
                '交付配置权限不正确')
        cfg = Config.model_validate_json(path.read_bytes())
        require(all(p.is_dir() and p.resolve() == p for p in (cfg.workspace, cfg.releases))
                and not cfg.releases.is_relative_to(cfg.workspace) and not path.is_relative_to(cfg.workspace)
                and not cfg.workspace.is_relative_to(cfg.releases)
                and cfg.remote and not cfg.remote.startswith('-'), '交付配置路径无效')
        return cfg
    except (DeliveryError, OSError, ValueError, RuntimeError):
        logger.error('无法安全加载 PM_DELIVERY_CONFIG，已禁用自动交付')
        return None


def enabled(config, target, mode='live'):
    return bool(config and mode == 'live' and config.workspace == Path(target))


def present(detail, config):
    detail.auto_delivery_enabled = enabled(config, detail.workspace_path, detail.mode)
    detail.delivery_ready = False
    if detail.auto_delivery_enabled and detail.view.code_accepted and not detail.candidate_changed:
        try:
            _accepted_batch(detail)
        except DeliveryError:
            pass
        else:
            detail.delivery_ready = True
    for event in reversed(detail.events):
        if event.event_type in {'plan.confirmed', 'batch.started', 'iteration.planned'}:
            break
        if event.event_type in {'delivery.progress', 'delivery.completed', 'delivery.failed'}:
            result = m.Delivery.model_validate(event.payload)
            if result.status == 'running' and not detail.executing:
                result.status, result.retryable = 'failed', True
                result.summary = '交付中断，重试时将先核对当前版本和远端状态'
            detail.delivery = result
            break
    return detail


def automatic_completion(events: list[m.ProjectEvent], after_seq: int) -> bool:
    """A restricted continuation cannot publish, even after a later interruption."""
    completed = False
    for event in reversed(events):
        if event.event_type in {'batch.started', 'plan.confirmed', 'iteration.planned'}:
            return completed
        if event.event_type == 'project.resumed' and (
                event.payload.get('phase') in {'cross_review', 'qa_recheck'} or event.payload.get('extra_rework_ids')):
            return False
        if event.event_type == 'project.completed' and event.seq > after_seq:
            if event.actor != 'pm' or event.payload.get('review_only'):
                return False
            completed = True
    return False


def _accepted_batch(detail):
    """Use the durable admission rules for both the workbench action and the delivery handler."""
    view, flow = detail.view, detail.workflow
    review = view.latest_review
    require(detail.session_state == 'active' and view.status == 'completed' and view.code_accepted
            and not view.pending_approvals and review and review.code_accepted
            and review.spec_version == view.current_spec_version and flow.mode == 'execute' and flow.plan
            and review.snapshot_hash == view.current_snapshot, '仅允许交付已通过本轮验收的版本')
    require(not view.deployed_to_production, '本轮已经发布')
    marker, orders = view.current_batch(detail.events)
    require(review.execution_complete and review.verdict == m.AuditVerdict.ACCEPTED
            and not review.blocking_reasons and not review.rework_instructions
            and orders and all(o.attempt_id and o.status == m.WorkOrderStatus.ACCEPTED for o in orders)
            and review.reviewed_attempts == {o.order_id: o.attempt_id for o in orders},
            '验收报告缺少本轮交付依据，请重新验收')
    spec = detail.specs[-1] if detail.specs else None
    required = {c.id for c in spec.acceptance_criteria if c.mandatory} if spec else set()
    passed = {s.criterion_id for s in review.criteria_statuses if s.status == 'verified'
              and s.assurance in {'self_check', 'independent', 'manual'}}
    require(required and required <= passed, '必验项缺少有效验收依据，请重新验收')
    require(marker and marker.event_type == 'batch.started' and 'batch_base_files' in marker.payload
            and any(e.event_type == 'project.completed' and e.seq > marker.seq for e in detail.events),
            '缺少已完成的执行批次')
    return marker


def accepted(detail, workspace, config):
    require(enabled(config, workspace.root_path, detail.mode) and detail.workspace_path == workspace.root_path,
            '该工作区未授权交付')
    marker = _accepted_batch(detail)
    base = marker.payload['batch_base_files']
    require(workspace.snapshot_for(base) == marker.payload.get('batch_base_snapshot'), '批次基线校验未通过')
    require(workspace.compute_snapshot() == detail.view.current_snapshot, '工作区已变化，请重新验收')
    return base


def deliver(store, pid: str, workspace: WorkspaceManager, config: Config):
    """Called with the execution lane and the workspace lock held throughout."""
    stage, commit, tests = 'prepare', None, ''
    repo, runtime = Repository(config), Runtime(config)
    pending = config.releases / 'pending.json'
    previous = None
    switched = pushed = False

    def report(step, summary, *, status='running', retryable=False):
        nonlocal stage
        stage = step
        payload = m.Delivery(status=status, stage=step, summary=summary, commit=commit, retryable=retryable)
        event = 'progress' if status == 'running' else status
        store.append_event(m.ProjectEvent(project_id=pid, actor='system', event_type='delivery.' + event,
                                          payload=payload.model_dump()), mark_deployed=status == 'completed')
        if status != 'running':
            store.save_message(m.ConversationMessage(message_id='msg-' + uuid4().hex, project_id=pid,
                actor='system', role='system', kind='status' if status == 'completed' else 'error', content=summary))

    try:
        detail = store.get_project_detail(pid)
        base = accepted(detail, workspace, config)
        view = detail.view
        snapshot = view.current_snapshot
        report('prepare', '核对验收快照、提交范围和远端分支')
        checkpoint()
        if pending.exists():
            interrupted = json.loads(pending.read_text())
            if (interrupted['pid'], interrupted['snapshot']) != (pid, snapshot):
                # A crash after the final DB transaction may have left only cleanup unfinished.
                prior = store.list_events(interrupted['pid'])
                if any(e.event_type == 'delivery.completed' and e.payload.get('commit') == interrupted['commit']
                       for e in prior):
                    pending.unlink()
        if pending.exists():
            # The durable record is created only after all tests passed, before the first service change.
            record = json.loads(pending.read_text())
            require(record['pid'] == pid and record['snapshot'] == snapshot,
                    '上次交付尚未核对，请先恢复对应会话的交付')
            commit, parent, previous = record['commit'], record['parent'], record['previous']
            paths, tests = record['paths'], record['tests']
            require(repo.head() in {parent, commit} and runtime.current() in {previous, commit},
                    '交付中断后主分支或服务版本已变化，请先核对')
            remote = repo.upstream()
            pushed = remote == commit
            require(pushed or remote == parent, '交付中断后远端已变化，请先核对')
        else:
            parent = repo.head()
            require(repo.upstream() == parent, '本地主分支与远端不一致，已保留改动')
            previous = runtime.current()
            require(previous == parent, '运行版本与主分支不一致，请先核对')
            seed = config.bootstrap
            bootstrap = bool(seed and seed.project_id == pid and seed.snapshot == snapshot and seed.parent == parent)
            scope = seed.scope if bootstrap else detail.workflow.plan.write_scope
            files = workspace.capture_file_hashes()
            require(workspace.snapshot_for(files) == snapshot, '准备候选版本时工作区已变化')
            tree, paths = repo.build(parent, base, files, scope, bootstrap=bootstrap)
            checkpoint()
            report('tests', '在隔离环境运行完整测试和 Chromium 浏览器回归')
            with TemporaryDirectory() as directory:
                repo.export(tree, Path(directory))
                result = run_tests(Path(directory), python=config.workspace / '.venv/bin/python',
                                   browsers=Path.home() / '.cache/ms-playwright',
                                   on_progress=lambda message: report('tests', message))
                tests = result['summary']
            checkpoint()
            report('commit', tests)
            commit = repo.commit(tree, parent, view.current_spec_version)
            runtime.prepare(repo, commit)
            record = dict(pid=pid, snapshot=snapshot, commit=commit, parent=parent,
                          previous=previous, paths=paths, tests=tests)
            temp = pending.with_suffix('.new')
            temp.write_text(json.dumps(record))
            os.replace(temp, pending)

        if not pushed:
            checkpoint()
            if runtime.current() != commit:
                report('deploy', '等待 Trip 空闲，准备切换生产版本')
                runtime.wait_idle()
                checkpoint()
                require(repo.head() == parent and repo.upstream() == parent and runtime.current() == previous
                        and workspace.compute_snapshot() == snapshot, '测试后代码或运行版本已变化')
                repo.check_index(paths, parent)
                switched = True
                runtime.activate(commit)
            else:
                switched = True
            report('verify', '核验本机和公网的服务状态、版本与首页')
            runtime.verify(commit)
            checkpoint()
            require(repo.head() == parent and workspace.compute_snapshot() == snapshot, '推送前工作区已变化')
            repo.check_index(paths, parent)
            report('push', '推送并核对远端 main 分支')
            repo.push(commit, parent)
            pushed = True
        else:
            require(runtime.current() == commit, '远端已更新，需核对运行版本')
            runtime.verify(commit)
        repo.finish(commit, parent, paths)
        report('completed', f'{tests}。已上线并推送 main，提交 {commit[:12]}。', status='completed')
        try:
            pending.unlink()
        except OSError:
            logger.warning('交付成功，发布日志将在下一次交付时清理')
    except Exception as exc:
        failure_stage = stage
        if isinstance(exc, Stopped):
            message = '交付已停止'
        elif isinstance(exc, DeliveryError) or (stage == 'tests' and type(exc) is RuntimeError):
            message = str(exc)
        else:
            message = f'交付未完成（{type(exc).__name__}）'
            logger.error('Trip delivery failed at %s (%s)', stage, type(exc).__name__)
        if isinstance(exc, UncertainPush):
            pass  # Leave the journal and serving tree intact for reconciliation.
        elif pushed:
            message += '。远端已有此提交，重试只核对和同步状态'
        elif switched:
            report('rollback', '交付失败，正在恢复上一版本')
            try:
                runtime.activate(previous)
                runtime.verify(previous)
                pending.unlink()
                message += '。已回滚并验证上一版本'
            except Exception:
                failure_stage = 'rollback'
                message += '。尚未确认上一版本恢复，请检查服务状态'
        elif commit and previous and pending.exists() and stage == 'deploy':
            pending.unlink()
        report(failure_stage, message, status='failed', retryable=True)
