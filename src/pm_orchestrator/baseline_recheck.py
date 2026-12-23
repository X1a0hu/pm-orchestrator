"""Compare a confirmed candidate with its pre-edit tests after the old MIME sandbox failure."""

from __future__ import annotations

import ast
import hashlib
import os
import re
import shutil
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile, gettempdir
from uuid import uuid4

from pm_orchestrator import models as m
from pm_orchestrator.cancellation import checkpoint
from pm_orchestrator.cross_review import spec_digest, verified_audit
from pm_orchestrator.harnesses import StagingWorkspace
from pm_orchestrator.interfaces import OrchestratorError, WorkspaceChangedError
from pm_orchestrator.rework import can_reverify, matches_closed_grant
from pm_orchestrator.spec_review import ReviewRound
from pm_orchestrator.workspace import WorkspaceManager

_PYTEST = re.compile(r'python -m pytest -q (tests/(?:[\w-]+/)*test_[\w-]+\.py)', re.ASCII)
_MIME = "PermissionError: [Errno 13] Permission denied: '/etc/mime.types'"
_UNAVAILABLE = '原始基线受旧沙盒环境影响，无法比较。请单独核验当前候选，不能据此判断回归或通过。'


@dataclass(frozen=True)
class BaselineCopy:
    source: WorkspaceManager
    visible_files: dict[str, str]
    snapshot: str  # Full pre-edit manifest, including excluded entries.
    candidate: str  # The live workspace must stay on this different snapshot.


def baseline_order(run: m.BaselineRun, commands: list[str]) -> m.WorkOrder:
    return m.WorkOrder(order_id=run.run_id, project_id=run.project_id, role_id='qa', instance_id='qa@baseline',
        phase=m.Phase.VERIFICATION, title='Baseline', goal='Pre-edit regression checks',
        base_snapshot=run.snapshot_hash, spec_version=run.spec_version, allowed_tools=['run_command'],
        allowed_commands=commands, allowed_environments=['isolated'], status=m.WorkOrderStatus.IN_PROGRESS)


def _legacy_timeout(issue: str, index: int, command: str, root: str) -> bool:
    # The old host persisted TimeoutExpired's repr instead of an exit receipt.
    # Recognize the exact missing pytest file. Never execute text from this log.
    prefix = f"基线检查 #{index}：OrchestratorError: Command execution failed: Command '"
    suffix = "' timed out after 30 seconds"
    if not issue.startswith(prefix) or not issue.endswith(suffix) or len(issue) > 16384:
        return False
    try:
        argv = ast.literal_eval(issue[len(prefix):-len(suffix)])
    except (ValueError, SyntaxError, RecursionError):
        return False
    return (isinstance(argv, list) and len(argv) >= 6 and all(isinstance(a, str) for a in argv)
            and Path(argv[0]).is_absolute() and argv[1:3] == ['-I', '-S']
            and argv[3].endswith('/pm_orchestrator/_command_sandbox.py')
            and argv[5:] == [str(Path(root) / '.venv/bin/python'), *command.split()[1:]])


def _mime_failure(receipt):
    return receipt.exit_code and any(_MIME in output for output in (receipt.stdout_excerpt, receipt.stderr_excerpt))


def _old_failure(run, order, root):
    issues = iter(run.summary.split('; '))
    records = iter(run.commands)
    receipt = next(records, None)
    for index, command in enumerate(order.allowed_commands, 1):
        if not receipt or receipt.command != command:
            if not _legacy_timeout(next(issues, ''), index, command, root):
                return False
            continue
        if (receipt.attempt_id != order.attempt_id or receipt.snapshot_hash != run.snapshot_hash
                or not receipt.sandboxed or not receipt.verification_eligible or receipt.environment != 'isolated'
                or receipt.criteria_ids):
            return False
        if receipt.exit_code and (receipt.exit_code != 1 or next(issues, '') != f'{command}: exit 1'
                                  or not _mime_failure(receipt)):
            return False
        receipt = next(records, None)
    return receipt is None and next(issues, None) is None


def _signed(detail, spec, qa, confirmed, locked):
    reviews = detail.spec_reviews.get(str(spec.version), [])
    roles = {a.instance_id: a.role_id for a in detail.brief.selected_members}
    events = [e for e in detail.events if confirmed.seq < e.seq < locked.seq and e.payload.get('version') == spec.version
              and (e.event_type == 'spec.reviewing' or e.actor == qa.instance_id and e.event_type in {
                  'spec.review_started', 'spec.feedback', 'spec.review_failed'})]
    if ([e.event_type for e in events] != ['spec.reviewing', 'spec.review_started', 'spec.feedback']
            or any(e.project_id != spec.project_id for e in events) or events[0].actor != 'pm'
            or events[2].payload.get('objections') != []):
        return False
    turn = events[0].payload.get('round')
    check = ReviewRound.prepare(detail.brief, spec, turn)
    required = {name for name, ids in check.targets.items() if ids}
    if (check.issues or qa.instance_id not in required or len(reviews) != len(required)
            or roles.get(qa.instance_id) != 'qa' or {r.reviewer_instance_id for r in reviews} != required
            or events[1].payload.get('round') != turn):
        return False
    for review in reviews:
        actor = review.reviewer_instance_id
        clauses = {f.clause_id for f in review.clause_feedbacks}
        if (review.spec_version != spec.version or review.role_id != roles[actor] or review.round_number != turn
                or len(clauses) != len(review.clause_feedbacks) or check.record(review, check.targets[actor])):
            return False
        if actor == qa.instance_id:
            requested = events[1].payload.get('clauses')
            if (not isinstance(requested, list) or not requested
                    or any(not isinstance(c, str) or c not in clauses for c in requested)):
                return False
    return True


def _authorized(pm, detail, qa, run):
    # The caller has just admitted the precise verifier failure under lock. Re-use
    # the same confirmation guards and additionally bind the original baseline.
    from pm_orchestrator.recovery import _confirmed_batch, _resumable_spec

    view, plan = detail.view, detail.workflow.plan
    spec = _resumable_spec(detail, view.current_snapshot, m.SpecStatus.LOCKED)
    if (not spec or not pm.features.qa_enabled or not pm.features.work_orders_enabled
            or pm.workspace.authorized_scope != [] or detail.workspace_path != pm.workspace.root_path
            or not spec.preservation_contract or view.code_accepted or view.deployed_to_production
            or not pm.registry.has('qa') or Path(gettempdir()).resolve().is_relative_to(pm.workspace.root_path)):
        return None
    batch, orders = _confirmed_batch(detail, plan)
    if (not batch or len(orders) != 2 or orders[1] != qa or qa.status != m.WorkOrderStatus.BLOCKED
            or qa.role_id != 'qa' or qa.phase != m.Phase.VERIFICATION or not can_reverify(qa)
            or qa.read_scope is not None or not {'read_file', 'run_command'} <= set(qa.allowed_tools)
            or qa.base_snapshot != view.current_snapshot or qa.dependencies != [orders[0].order_id]
            or any(o.spec_version != spec.version or o.project_id != view.project_id or o.rework_count for o in orders)):
        return None
    writer = orders[0]
    qa_grants = [g for g in detail.grants if g.attempt_id == qa.attempt_id]
    writer_grants = [g for g in detail.grants if g.order_id == writer.order_id]
    if (len(qa_grants) != 1 or not matches_closed_grant(qa, qa_grants[0], 'blocked')
            or qa_grants[0].issued_snapshot != view.current_snapshot
            or len(writer_grants) != 1 or writer_grants[0].issued_snapshot != plan.snapshot
            or len({writer.order_id, qa.order_id, run.run_id}) != 3):
        return None
    base = batch.payload.get('batch_base_files')
    commands = spec.preservation_contract.baseline_checks
    if (not isinstance(base, dict) or not all(isinstance(k, str) and isinstance(v, str) and v.isascii()
                                              for k, v in base.items())
            or WorkspaceManager.snapshot_for(base) != plan.snapshot or plan.snapshot != run.snapshot_hash
            or run.project_id != spec.project_id or run.spec_version != spec.version
            or not 1 <= len(commands) <= 8 or len(set(commands)) != len(commands)
            or commands != spec.preservation_contract.regression_checks
            or any(not (match := _PYTEST.fullmatch(c)) or match[1] not in base or pm.policy.is_sensitive_command(c)
                   or qa.allowed_commands is not None and c not in qa.allowed_commands for c in commands)):
        return None
    confirmed = next(e for e in reversed(detail.events) if e.event_type == 'plan.confirmed')
    milestones = [e for e in detail.events if e.seq > confirmed.seq and e.event_type in
                  {'spec.locked', 'baseline.completed', 'batch.started', 'iteration.planned'}]
    if ([e.event_type for e in milestones] != ['spec.locked', 'baseline.completed', 'batch.started']
            or any(e.actor != 'pm' or e.project_id != view.project_id for e in [confirmed, *milestones])
            or confirmed.payload.get('lightweight') is not False
            or confirmed.payload.get('rework_limit') != detail.workflow.rework_limit
            or milestones[0].payload.get('version') != spec.version or milestones[0].payload.get('direct') is not False
            or not _signed(detail, spec, qa, confirmed, milestones[0])):
        return None
    completed = milestones[1].payload
    original = baseline_order(run, commands)
    original.attempt_id = completed.get('attempt_id', '')
    grants = [g for g in detail.grants if g.order_id == run.run_id or g.attempt_id == original.attempt_id]
    if (completed.get('run_id') != run.run_id or completed.get('passed') is not False
            or completed.get('snapshot_hash') != plan.snapshot or completed.get('spec_version') != spec.version
            or completed.get('summary') != run.summary
            or 'spec_digest' in completed and completed['spec_digest'] != spec_digest(spec)
            or len(grants) != 1 or not matches_closed_grant(original, grants[0], 'blocked')
            or grants[0].issued_snapshot != plan.snapshot or not _old_failure(run, original, detail.workspace_path)):
        return None
    submitted = [d for d in detail.deliverables if d.order_id in {writer.order_id, qa.order_id}]
    if (len(submitted) != 1 or writer.phase != m.Phase.EXECUTION or writer.answer_for or not writer.write_scope
            or writer.base_snapshot != plan.snapshot or len({original.attempt_id, writer.attempt_id, qa.attempt_id}) != 3
            or any(a.work_order_id == run.run_id for a in [*detail.approval_requests, *detail.external_operations])):
        return None
    result = submitted[0]
    audit = verified_audit(detail, batch, writer, result)
    if (not audit or not result.changed_files or result.unresolved_issues or result.help_requests
            or (result.order_id, result.attempt_id, result.instance_id, result.role_id, result.spec_version) !=
               (writer.order_id, writer.attempt_id, writer.instance_id, writer.role_id, spec.version)
            or result.base_snapshot != plan.snapshot or result.result_snapshot != view.current_snapshot
            or audit.payload['attempt_files'] != result.changed_files
            or [e for e in detail.events if e.seq > batch.seq and e.event_type == 'diff.audited'] != [audit]):
        return None
    return batch, result, original.attempt_id


def _restore(workspace, stage, base, result, commands):
    current = workspace._hashes()  # Never populate or repair the live blob store on a read-only resume.
    if workspace.snapshot_for(current) != result.result_snapshot:
        raise WorkspaceChangedError('复测前候选版本已变化，已停止验收')
    visible = stage.staging_before
    if (current.keys() != base.keys() or sorted(k for k in base if base[k] != current[k]) != result.changed_files
            or any(current.get(k) != v for k, v in visible.items()) or not set(result.changed_files) <= visible.keys()
            or any(_PYTEST.fullmatch(c)[1] not in visible for c in commands)):
        return None
    source = WorkspaceManager(stage.root)
    if Path(source.root_path).is_relative_to(workspace.root_path):
        return None
    for path in result.changed_files:
        checkpoint()
        digest = base[path]
        target = source._path(path)
        info = target.stat()
        if info.st_nlink != 1:
            return None
        # A replacement cannot write through a destination alias or a read-only source file.
        with NamedTemporaryFile(dir=target.parent, delete_on_close=False) as temp:
            with workspace._blob(digest).open('rb') as blob:
                shutil.copyfileobj(blob, temp)
            temp.seek(0)
            if hashlib.file_digest(temp, 'sha256').hexdigest() != digest:
                return None
            temp.close()
            os.chmod(temp.name, info.st_mode & 0o777)
            os.replace(temp.name, target)
        current[path] = digest
    expected = {name: base[name] for name in visible}
    if source._hashes() != expected or current != base:
        return None
    return BaselineCopy(source, expected, workspace.snapshot_for(current), result.result_snapshot)


def _run(pm, spec, restored, metadata):
    run = m.BaselineRun(run_id='baseline-' + uuid4().hex, project_id=spec.project_id, spec_version=spec.version,
                        snapshot_hash=restored.snapshot, passed=False)
    order = baseline_order(run, spec.preservation_contract.baseline_checks)
    unavailable = ''
    try:
        pm._issue_grant(order)
        pm._event(spec.project_id, 'baseline.recheck_started', run_id=run.run_id, attempt_id=order.attempt_id, **metadata)
        for command in order.allowed_commands:
            checkpoint()
            receipt = pm.workspace._run_command(command, project_id=spec.project_id, work_order=order,
                role=pm.registry.get('qa'), policy=pm.policy, artifact_version=restored.snapshot, baseline=restored)
            if (receipt.attempt_id != order.attempt_id or not receipt.sandboxed or not receipt.verification_eligible
                    or receipt.environment != 'isolated' or receipt.snapshot_hash != restored.snapshot
                    or receipt.command != command):
                raise OrchestratorError('无效的基线复测回执')
            run.commands.append(receipt)
        pm.policy.check_grant(order)
        failures = [f'{c.command}: exit {c.exit_code}' for c in run.commands if c.exit_code]
        run.passed = not failures
        run.summary = '; '.join(failures) or '原始基线已在隔离副本中复测通过，仅供对比。'
        if any(_mime_failure(c) or c.exit_code not in (0, 1) for c in run.commands):
            unavailable = 'incomplete_pytest'
    except (OrchestratorError, OSError) as exc:
        if not order.attempt_id:
            pm._event(spec.project_id, 'baseline.recheck_skipped', reason=_UNAVAILABLE, **metadata)
            return
        unavailable = type(exc).__name__
    finally:
        if unavailable:
            run.summary = _UNAVAILABLE
        if run.summary:
            order.status = m.WorkOrderStatus.ACCEPTED if run.passed else m.WorkOrderStatus.BLOCKED
        pm._close_grant(order)
    if pm.workspace.compute_snapshot() != restored.candidate:
        raise WorkspaceChangedError('基线复测时工作区已变化，结果不可用于验收')
    pm.store.save_baseline_run(run)
    pm._event(spec.project_id, 'baseline.completed', run_id=run.run_id, attempt_id=order.attempt_id,
              passed=run.passed, summary=run.summary, comparison_available=not unavailable,
              unavailable_reason=unavailable, **metadata)


def recheck_baseline(pm, detail: m.ProjectDetailResponse, qa: m.WorkOrder) -> None:
    """Called only by the confirmed, locked QA resume, before resetting its failed order."""
    if not detail.baseline_runs or not detail.specs:
        return
    prior = detail.baseline_runs[-1]
    if (prior.passed or prior.spec_version != detail.view.current_spec_version
            or not any(_mime_failure(c) for c in prior.commands)):
        return
    pid = detail.view.project_id
    with pm.workspace.lock:
        checkpoint()
        if any(e.event_type in {'baseline.recheck_started', 'baseline.recheck_skipped', 'baseline.completed'}
               and (e.payload.get('source_run_id') == prior.run_id or e.payload.get('source_run_id')
                    and e.payload.get('run_id') == prior.run_id) for e in pm.store.list_events(pid)):
            return
        spec = detail.specs[-1]
        metadata = {'source_run_id': prior.run_id, 'snapshot_hash': prior.snapshot_hash, 'spec_version': prior.spec_version,
                        'candidate_snapshot': detail.view.current_snapshot, 'spec_digest': spec_digest(spec)}
        saved = _authorized(pm, detail, qa, prior)
        if saved:
            batch, result, source_attempt = saved
            metadata.update(batch_seq=batch.seq, writer_attempt_id=result.attempt_id, source_attempt_id=source_attempt)
            with ExitStack() as stack:
                try:
                    stage = stack.enter_context(StagingWorkspace(pm.workspace))
                    restored = _restore(pm.workspace, stage, batch.payload['batch_base_files'], result,
                                        spec.preservation_contract.baseline_checks)
                except WorkspaceChangedError:
                    raise
                except (OSError, OrchestratorError):
                    restored = None
                if restored:
                    _run(pm, spec, restored, metadata)
                    return
        if pm.workspace.compute_snapshot() != detail.view.current_snapshot:
            raise WorkspaceChangedError('复测前候选版本已变化，已停止验收')
        pm._event(pid, 'baseline.recheck_skipped', reason=_UNAVAILABLE, **metadata)


def comparison_context(baseline, events):
    """Expose only the comparison status when a safe replay was impossible or interrupted."""
    for event in events:
        if event.actor != 'pm' or event.project_id != baseline.project_id:
            continue
        data = event.payload
        if ((event.event_type in {'baseline.recheck_skipped', 'baseline.recheck_started'}
             and data.get('source_run_id') == baseline.run_id)
                or event.event_type == 'baseline.completed' and data.get('run_id') == baseline.run_id
                and data.get('comparison_available') is False):
            return baseline.model_copy(update={'commands': [], 'summary': _UNAVAILABLE})
    return baseline
