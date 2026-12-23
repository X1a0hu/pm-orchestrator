"""Reconcile read-only QA interruptions with closed grants and the original candidate."""

from typing import Literal

from pm_orchestrator import models as m
from pm_orchestrator.cross_review import Authors
from pm_orchestrator.harnesses import preset_effort
from pm_orchestrator.interfaces import InvalidQAReport, QAReportOperationDenied
from pm_orchestrator.rework import matches_closed_grant


def _rejected_qa_launch(trail: list[m.ProjectEvent], qa: m.WorkOrder, snapshot: str) -> bool:
    """Old agy rejected both selectors before the first prompt. Require the host's exact receipts."""
    if [e.event_type for e in trail] != ['work.started', 'model.bound', 'work.routed', 'harness.activity',
                                         'work.blocked', 'harness.activity', 'project.error']:
        return False
    start, bound, routed, fallback, failure, final, error = trail
    if (any(e.project_id != qa.project_id for e in trail)
            or any(e.actor != qa.instance_id for e in trail[:5]) or final.actor != 'pm' or error.actor != 'system'
            or any(e.payload.get('order_id') != qa.order_id for e in (start, bound, routed, failure))
            or any(e.payload.get('attempt_id') != qa.attempt_id for e in (start, bound, routed))
            or start.payload.get('snapshot') != snapshot or start.payload.get('version') != qa.spec_version
            or failure.payload.get('transient') is not False or failure.payload.get('criteria_ids') != qa.criteria_ids):
        return False
    route = routed.payload
    model, effort = route.get('model'), route.get('effort')
    preset = preset_effort(route.get('backend'), model)
    if (route.get('source') != 'independent' or not preset or effort == preset
            or effort not in ('none', 'low', 'medium', 'high', 'xhigh', 'max')
            or bound.payload.get('model_identity') != {
                'backend': 'antigravity', 'model': model, 'requested_model': model,
                'observed_models': [], 'source': 'binding'}):
        return False
    for event in (fallback, final):
        p = event.payload
        if (p.get('backend') != 'antigravity' or p.get('transport') != 'headless' or p.get('lane') != 'execution'
                or p.get('summary') != 'transport.fallback' or p.get('step') != 1 or p.get('tool_name')
                or p.get('effort') != effort):
            return False
    reason = f'invalid model selection (--model "{model}" --effort "{effort}"): --model {model} conflicts with --effort={effort}'
    return qa.blocked_reason == failure.payload.get('reason') == error.payload.get('error') == reason


def _acp_turn(events, actor, effort):
    """Legacy ACP emitted only activity metadata, never the raw report."""
    if (len(events) < 2 or events[0].payload.get('summary') != 'turn.started'
            or events[-1].payload.get('summary') != 'turn.completed'):
        return False
    for step, event in enumerate(events, 1):
        p = event.payload
        if (event.event_type != 'harness.activity' or event.actor != actor or p.get('step') != step
                or p.get('backend') != 'antigravity' or p.get('transport') != 'acp' or p.get('lane') != 'execution'
                or p.get('effort') != effort or p.get('tool_name') not in ('', 'read_file', 'run_command')
                or 1 < step < len(events) and p.get('summary') not in ('turn.progress', 'item.started', 'item.completed')):
            return False
    return True


def _legacy_review(spec, report, event, writer, qa, identity, authors):
    """An all-unverified PM decision is never interchangeable with a failed test."""
    attempts = {writer.order_id: writer.attempt_id, qa.order_id: qa.attempt_id}
    if (not report or event.event_type != 'project.reviewed' or event.actor != 'pm' or not report.review_id
            or report.project_id != qa.project_id or report.spec_version != qa.spec_version
            or report.snapshot_hash != qa.base_snapshot
            or report.execution_complete or report.code_accepted or report.deployed_to_production
            or report.reviewed_attempts != attempts or report.model_identity != identity
            or report.author_models != authors.names or not authors.independent(identity)
            or [s.criterion_id for s in report.criteria_statuses] != [c.id for c in spec.acceptance_criteria]
            or any(s.status != 'unverified' or s.evidence_ids or s.assurance != 'none' for s in report.criteria_statuses)):
        return False
    if qa.blocked_reason == QAReportOperationDenied.reason:
        # The PM must have asked only this verifier to resubmit. Never consume an
        # implementation repair or a failed criterion as a report interruption.
        if (report.verdict != m.AuditVerdict.CHANGES_REQUESTED or len(report.rework_instructions) != 1
                or report.rework_instructions[0].order_id != qa.order_id
                or report.rework_instructions[0].instance_id != qa.instance_id
                or not report.rework_instructions[0].required_changes):
            return False
    elif report.verdict != m.AuditVerdict.BLOCKED or report.rework_instructions:
        return False
    return event.payload == {'snapshot': qa.base_snapshot, 'verdict': report.verdict.value, 'review_id': report.review_id,
        'reviewed_attempts': attempts, 'model_identity': identity.model_dump(mode='json'), 'author_models': authors.names,
        'code_accepted': False, 'deployed_to_production': False, 'failed': [],
        'unverified': [c.id for c in spec.acceptance_criteria if c.mandatory]}


def _report_interrupted(detail, trail, writer, qa, authors, *, review):
    if len(trail) < 5:
        return False
    start, bound, routed, *rest = trail
    if ([start.event_type, bound.event_type, routed.event_type] != ['work.started', 'model.bound', 'work.routed']
            or any(e.actor != qa.instance_id or e.payload.get('order_id') != qa.order_id
                   or e.payload.get('attempt_id') != qa.attempt_id for e in (start, bound, routed))
            or start.payload.get('snapshot') != qa.base_snapshot or start.payload.get('version') != qa.spec_version):
        return False
    route = routed.payload
    try:
        identity = m.ModelIdentity.model_validate(bound.payload.get('model_identity'))
    except ValueError:
        return False
    if (identity.source != 'binding' or identity.model != identity.requested_model or identity.observed_models
            or identity.model != route.get('model') or identity.backend != route.get('backend')
            or not authors.independent(identity)):
        return False
    failures = [e for e in rest if e.event_type == 'work.blocked']
    if len(failures) != 1:
        return False
    failure = failures[0]
    data = failure.payload
    if (failure.actor != qa.instance_id or data.get('order_id') != qa.order_id
            or data.get('criteria_ids') != qa.criteria_ids or data.get('reason') != qa.blocked_reason):
        return False
    if trail[-1].event_type == 'project.reviewed':
        effort = preset_effort(identity.backend, identity.model)
        index = rest.index(failure)
        if (identity.backend != 'antigravity' or route.get('source') != 'independent' or not effort
                or route.get('effort') != effort or data.get('transient') is not False
                or not _acp_turn(rest[index + 1:-1], 'pm', effort)
                or not _legacy_review(detail.specs[-1], review, rest[-1], writer, qa, identity, authors)):
            return False
        if qa.blocked_reason == 'antigravity: 无法读取有效的 _ExternalExecutionReport 输出':
            return _acp_turn(rest[:index], qa.instance_id, effort)
        # Older hosts rejected unsolicited operations before dispatch, then
        # performed an empty final review. Require both completed ACP turns,
        # the sealed host checks and no tool use at all on the correction.
        events = rest[:index]
        retry = next((i for i, e in enumerate(events) if e.event_type == 'qa.report_retry'), None)
        return (qa.blocked_reason == QAReportOperationDenied.reason
                and set(data) == {'order_id', 'reason', 'criteria_ids', 'transient'}
                and retry is not None and events[0].event_type == 'qa.regression'
                and _acp_turn(events[1:retry], qa.instance_id, effort)
                and _acp_turn(events[retry + 1:], qa.instance_id, effort)
                and all(not e.payload.get('tool_name') for e in events[retry + 1:])
                and _report_receipts(detail, events, qa, identity, authors))
    # Current records have a typed failure from the validator, emitted only
    # after a second failed response on an unchanged, read-only copy.
    denied = data.get('diagnostic') == 'operation_requested'
    if (failure != rest[-1] or data.get('failure_kind') != 'qa_report_invalid' or data.get('transient') is not True
            or qa.blocked_reason != (QAReportOperationDenied.reason if denied else InvalidQAReport.reason)
            or data.get('snapshot') != qa.base_snapshot or data.get('attempt_id') != qa.attempt_id):
        return False
    return _report_receipts(detail, rest[:-1], qa, identity, authors)


def _report_receipts(detail, events, qa, identity, authors):
    receipts = []
    commands = []
    for event in events:
        p = event.payload
        if event.actor != qa.instance_id:
            return False
        if event.event_type == 'harness.activity':
            if (p.get('backend') != identity.backend or p.get('lane') != 'execution'
                    or p.get('summary') in ('turn.timeout', 'turn.rate_limited')
                    or p.get('tool_name') in ('edit_file', 'write_file', 'file_change', 'write_to_file', 'replace_file_content')):
                return False
            continue
        if p.get('order_id') != qa.order_id or p.get('attempt_id') != qa.attempt_id:
            return False
        if event.event_type == 'model.observed':
            try:
                actual = m.ModelIdentity.model_validate(p.get('model_identity'))
            except ValueError:
                return False
            if (actual.backend != identity.backend or actual.requested_model != identity.model
                    or actual.source != 'runtime' or not authors.independent(actual)):
                return False
        elif p.get('snapshot') != qa.base_snapshot:
            return False
        elif event.event_type == 'qa.regression':
            checks = p.get('checks')
            contract = detail.specs[-1].preservation_contract
            if (event is not events[0] or not isinstance(checks, list) or not checks or p.get('unavailable') != []
                    or not contract or 'run_command' not in qa.allowed_tools or qa.read_scope is not None
                    or any(not isinstance(c, dict) or not isinstance(c.get('command'), str)
                           or c['command'] not in contract.regression_checks
                           or (qa.allowed_commands is not None and c['command'] not in qa.allowed_commands)
                           or type(c.get('exit_code')) is not int or c['exit_code'] != 0 or c.get('sandboxed') is not True
                           or c.get('verification_eligible') is not True for c in checks)):
                return False
            commands = [c['command'] for c in checks]
        elif event.event_type == 'qa.report_retry' and (
                p.get('host_commands') != commands or p.get('checks_unavailable') is not False
                or len(commands) != len(set(commands))):
            return False
        receipts.append(event.event_type)
    if receipts and receipts[-1] == 'model.observed':
        receipts.pop()
    return receipts in (['qa.report_retry'], ['qa.regression', 'qa.report_retry'])


def _background(event: m.ProjectEvent) -> bool:
    kind = event.event_type
    return (kind.startswith(('conversation.', 'consult.')) or kind == 'queue.changed'
            or kind == 'harness.activity' and event.payload.get('lane') == 'discussion')


def verification_cursor(events: list[m.ProjectEvent]) -> int | None:
    """Follow the last execution event even while a read-only discussion is active."""
    return next((e.seq for e in reversed(events) if not _background(e)), None)


def verification_stop(detail, events, writer, result, qa, grants) -> Literal['launch', 'report'] | None:
    """Each additional attempt must follow a PM resume of just this same verifier."""
    attempts = {g.attempt_id for g in grants}
    if (not grants or len(grants) != len(attempts) or writer.attempt_id in attempts
            or qa.attempt_id != grants[-1].attempt_id
            or any(e.order_id == qa.order_id or e.attempt_id in attempts for e in detail.evidence)
            or any(d.attempt_id in attempts for d in detail.deliverables)):
        return None
    authors = Authors()
    authors.include(result.model_identity)
    prior_baselines = {b.run_id for b in detail.baseline_runs if b.spec_version == qa.spec_version}
    segments = [[]]
    for event in events:
        if _background(event):
            continue
        kind, p = event.event_type, event.payload
        if event.project_id != qa.project_id:
            return None
        if kind in ('baseline.recheck_started', 'baseline.completed', 'baseline.recheck_skipped'):
            if (event.actor != 'pm' or p.get('source_run_id') not in prior_baselines
                    or p.get('candidate_snapshot') != qa.base_snapshot or p.get('snapshot_hash') != writer.base_snapshot
                    or p.get('spec_version') != qa.spec_version):
                return None
            continue
        if kind == 'project.resumed':
            if event.actor != 'pm' or p != {'phase': 'verification', 'order_ids': [qa.order_id], 'snapshot': qa.base_snapshot}:
                return None
            segments.append([])
        else:
            segments[-1].append(event)
    if len(segments) != len(grants):
        return None
    reviewed = [i for i, segment in enumerate(segments) if segment and segment[-1].event_type == 'project.reviewed']
    if len(reviewed) > 2:
        return None
    reason = None
    for index, (trail, grant) in enumerate(zip(segments, grants, strict=True)):
        attempt = qa.model_copy(update={'attempt_id': grant.attempt_id})
        if (not matches_closed_grant(attempt, grant, 'blocked') or grant.issued_snapshot != qa.base_snapshot
                or grant.network_enabled or not trail):
            return None
        if index < len(grants) - 1:
            attempt.blocked_reason = next((e.payload.get('reason') for e in trail if e.event_type == 'work.blocked'), '')
        if not index and _rejected_qa_launch(trail, attempt, qa.base_snapshot):
            reason = 'launch'
            continue
        review = None
        if index in reviewed:
            if attempt.blocked_reason == QAReportOperationDenied.reason:
                if index != reviewed[-1]:
                    return None
            elif reason != 'launch':
                return None
            review = detail.view.latest_review if index == reviewed[-1] else detail._previous_verification_review
        if not _report_interrupted(detail, trail, writer, attempt, authors, review=review):
            return None
        reason = 'report'
    report = detail.view.latest_review
    if not reviewed and report and report.spec_version >= qa.spec_version:
        return None
    return reason
