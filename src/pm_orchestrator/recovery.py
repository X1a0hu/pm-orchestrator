"""Resume a confirmed batch only at a known, locally committed checkpoint."""

import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import Field

from pm_orchestrator import models as m
from pm_orchestrator.cancellation import checkpoint
from pm_orchestrator.cross_review import (
    ReviewBlocked, authors_for, blocked_reviewers, reviewer_session, spec_digest, verified_audit, written_reviewers,
)
from pm_orchestrator.features import FeatureSettings
from pm_orchestrator.handoff import resumable_request
from pm_orchestrator.harness_rpc import HarnessTimeout
from pm_orchestrator.harnesses import check_review_backends, preset_effort, selected_backend
from pm_orchestrator.interfaces import OrchestratorError, WorkspaceChangedError
from pm_orchestrator.spec_review import review_targets, saved_disputes
from pm_orchestrator.qa_recheck import QARecheck, ValidatedRecheck, _ReviewIdentity as _ReviewIdentity, validate_recheck
from pm_orchestrator.rework import (
    READ_ONLY_TOOLS, ReworkPlan, can_reverify, matches_closed_grant, plan_rework, qa_rework, repair_progress,
    rework_limit_reason,
)
from pm_orchestrator.workspace import WorkspaceManager


class ExtraRework(m.StrictModel):
    """Explicit, bounded extension on named orders in one saved review."""
    review_id: str
    snapshot_hash: str
    order_ids: list[str]
    attempts: int = Field(default=1, ge=1, le=5, strict=True)
    note: str = Field(default="", max_length=1200)


class VerificationChanged(WorkspaceChangedError):
    """The confirmation expired before the original QA order was touched."""


_HOST_ROOT = Path(__file__).resolve().parents[2]


def _resumable_spec(detail: m.ProjectDetailResponse, snapshot: str, status: m.SpecStatus, *,
                    allow_stopped: bool = False) -> m.UnifiedSpec | None:
    """All checkpoints require an idle authorized session and a matching specification."""
    view, flow, brief = detail.view, detail.workflow, detail.brief
    plan = flow.plan
    if (detail.mode != "live" or detail.session_state != "active" or detail.running
            or detail.discussing or detail.executing or detail.awaiting_input or view.pending_approvals
            or not (view.status == "blocked" or allow_stopped and view.status == "stopped")
            or flow.mode != "execute" or not plan or not plan.write_scope or plan.revision != flow.revision
            or not snapshot or snapshot != view.current_snapshot
            or not brief or brief.project_id != view.project_id or not detail.specs):
        return None
    spec = detail.specs[-1]
    if (spec.status != status or spec.project_id != view.project_id or spec.version != view.current_spec_version
            or spec.user_decisions_needed or (status != m.SpecStatus.LOCKED and snapshot != plan.snapshot)
            or any(op.status in {m.ExternalOpStatus.PENDING_DISPATCH, m.ExternalOpStatus.DISPATCHED_UNKNOWN}
                   for op in detail.external_operations)):
        return None
    return spec


def _matches_plan(event: m.ProjectEvent, plan: m.DraftPlan) -> bool:
    return (event.payload.get("revision") == plan.revision and event.payload.get("scope") == plan.write_scope
            and event.payload.get("snapshot") == plan.snapshot)


def _can_resume_dispatch(detail: m.ProjectDetailResponse, snapshot: str, flags: FeatureSettings) -> bool:
    """Only retry the interrupted, read-only selection of a team for this confirmation."""
    view, flow = detail.view, detail.workflow
    plan = flow.plan
    if (detail.mode != "live" or detail.session_state != "active" or detail.running or detail.executing
            or detail.discussing or detail.awaiting_input or view.pending_approvals
            or view.status not in {"stopped", "blocked"} or flow.mode != "execute" or not plan
            or not plan.write_scope or plan.revision != flow.revision
            or not snapshot or snapshot != view.current_snapshot or snapshot != plan.snapshot
            or any(op.status in {m.ExternalOpStatus.PENDING_DISPATCH, m.ExternalOpStatus.DISPATCHED_UNKNOWN}
                   for op in detail.external_operations)):
        return False
    auth = view.batch_boundary(detail.events)
    if (not auth or auth.event_type != "plan.confirmed" or not _matches_plan(auth, plan)
            or auth.payload.get("rework_limit") != (0 if flags.lightweight_execution else flow.rework_limit)):
        return False
    last = next((e for e in reversed(detail.events) if e.seq > auth.seq
                 and e.event_type not in {"project.error", "project.stopped", "harness.activity", "queue.changed"}
                 and not e.event_type.startswith(("conversation.", "consult."))), None)
    return bool(last and last.actor == "pm" and last.event_type == "plan.dispatch_interrupted"
                and last.payload.get("features") == flags.model_dump() and last.payload.get("token") == plan.token)


def can_resume_review(detail: m.ProjectDetailResponse, snapshot: str) -> bool:
    """Match a signed, blocked review to the exact draft the user confirmed."""
    spec = _resumable_spec(detail, snapshot, m.SpecStatus.BLOCKED)
    if not spec or any(o.spec_version == spec.version for o in detail.view.work_orders):
        return False
    confirmed = next((e for e in reversed(detail.events) if e.event_type == "plan.confirmed"), None)
    if not confirmed or not _matches_plan(confirmed, detail.workflow.plan):
        return False
    events = [e for e in detail.events if e.seq > confirmed.seq]
    if any(e.event_type in {"batch.started", "spec.locked", "approval.requested", "project.stopped"} for e in events):
        return False
    blocked = next((e for e in reversed(events) if e.event_type == "spec.blocked"), None)
    return bool(blocked and saved_disputes(detail, blocked))


def can_resume_planning(detail: m.ProjectDetailResponse, snapshot: str) -> bool:
    """Only reopen the interrupted PM synthesis after a fully recorded first review."""
    spec = _resumable_spec(detail, snapshot, m.SpecStatus.REVIEWING)
    view, brief = detail.view, detail.brief
    if (not spec or spec.version != 1 or len(detail.specs) != 1 or brief.open_questions
            or view.work_orders or detail.baseline_runs or detail.deliverables or detail.evidence
            or detail.approval_requests or detail.approval_decisions or detail.external_operations
            or view.code_accepted or view.deployed_to_production):
        return False

    backend = detail.harness_config.resolve("pm").backend
    if backend not in {m.HarnessBackend.CODEX, m.HarnessBackend.ANTIGRAVITY}:
        return False
    failure = next((e for e in reversed(detail.events) if e.event_type == "project.error"), None)
    if not failure or failure.actor != "system":
        return False
    if "interruption" in failure.payload:
        if (failure.payload.get("backend") != backend or failure.payload.get("submitted") is not True
                or failure.payload["interruption"] not in ("channel_closed", "idle", "total")):
            return False
    # Existing sessions only persisted human-readable transport errors.
    elif failure.payload.get("error") not in {
        f"{backend} 主通道中断或超时，任务已发送，未自动重试",
        f"{backend} 主通道中断，任务已发送，未自动重试",
        str(HarnessTimeout(backend, "idle", True)), str(HarnessTimeout(backend, "total", True)),
    }:
        return False

    confirmed = [e for e in detail.events if e.event_type == "plan.confirmed"]
    reviewing = [e for e in detail.events if e.event_type == "spec.reviewing"]
    if len(confirmed) != 1 or len(reviewing) != 1:
        return False
    auth, review = confirmed[0], reviewing[0]
    if (not _matches_plan(auth, detail.workflow.plan) or review.payload.get("round") != 1
            or review.payload.get("version") != 1 or not auth.seq < review.seq < failure.seq):
        return False
    if any(e.event_type in {"batch.started", "spec.locked", "spec.blocked", "project.stopped", "iteration.planned"}
           or e.seq > failure.seq and e.event_type in {"project.resumed", "project.planning", "spec.synthesizing"}
           for e in detail.events):
        return False

    # Legacy sessions have no spec.synthesizing marker. Require evidence that
    # *PM*, not a member reviewer, started a turn after every saved signature.
    started = next((e for e in reversed(detail.events) if e.event_type == "harness.activity"
                    and e.payload.get("lane") != "discussion" and e.payload.get("summary") == "turn.started"
                    and e.seq < failure.seq), None)
    if not started or started.actor != "pm" or started.payload.get("backend") != backend:
        return False
    try:
        targets = review_targets(spec, brief.selected_members)
    except OrchestratorError:
        return False
    expected = {name for name, clauses in targets.items() if clauses}
    roles = {member.instance_id: member.role_id for member in brief.selected_members}
    reviews = detail.spec_reviews.get("1", [])
    signed = [e.actor for e in detail.events if e.event_type == "spec.feedback"
              and e.payload.get("version") == 1 and review.seq < e.seq < started.seq]
    return (bool(expected) and len(reviews) == len(signed) == len(expected)
            and {r.reviewer_instance_id for r in reviews} == set(signed) == expected
            and all(r.spec_version == 1 and r.round_number == 1 and r.role_id == roles[r.reviewer_instance_id]
                    for r in reviews)
            and any(f.decision == m.ReviewDecision.OBJECT for r in reviews for f in r.clause_feedbacks))


def _confirmed_batch(detail: m.ProjectDetailResponse, plan: m.DraftPlan):
    """Recheck persisted authorization and batch boundaries before any retry."""
    batch, orders = detail.view.current_batch(detail.events)
    auth = next((e for e in reversed(detail.events) if e.event_type == "plan.confirmed"), None)
    if (not batch or not auth or auth.seq >= batch.seq or not _matches_plan(auth, plan)
            or batch.payload.get("batch_base_snapshot") != plan.snapshot):
        return None, []
    ids = {order.order_id for order in orders}
    if (any(a.work_order_id in ids for a in detail.approval_requests)
            or any(op.work_order_id in ids for op in detail.external_operations)):
        return None, []
    return batch, orders


def _before_limit_block(order, events, batch, review, report):
    """Recognize a successful submission paused by PM only after the review exhausted its budget."""
    if (order.status != m.WorkOrderStatus.BLOCKED or order.phase != m.Phase.EXECUTION
            or not order.max_reworks or order.rework_count > order.max_reworks):
        return order
    stalled = order.rework_count < order.max_reworks
    if stalled and repair_progress(order, report, events)["streak"] < 2:
        return order
    changes = [text for item in report.rework_instructions if item.order_id == order.order_id
               for text in (item.reason, *item.required_changes)]
    if not changes or order.blocked_reason != rework_limit_reason(changes, stalled=stalled):
        return order
    history = [e for e in events if e.seq > batch.seq and e.payload.get("order_id") == order.order_id
               and e.event_type.startswith("work.") and e.event_type != "work.rework_limit"]
    if len(history) < 2:
        return order
    finished, block = history[-2:]
    if (not finished.seq < review.seq < block.seq
            or any(e.project_id != order.project_id or e.actor != order.instance_id for e in (finished, block))
            or finished.event_type != "work.finished"
            or finished.payload.get("status") != m.WorkOrderStatus.AWAITING_REVIEW
            or finished.payload.get("attempt_id", "") != order.attempt_id
            or block.event_type != "work.blocked" or block.payload.get("transient") is not False
            or block.payload.get("reason") != order.blocked_reason):
        return order
    return order.model_copy(update={"status": m.WorkOrderStatus.AWAITING_REVIEW, "blocked_reason": ""})


def _reviewed_batch(detail: m.ProjectDetailResponse, snapshot: str):
    spec = _resumable_spec(detail, snapshot, m.SpecStatus.LOCKED)
    report = detail.view.latest_review
    if (not spec or detail.view.code_accepted or not report or snapshot != report.snapshot_hash
            or report.project_id != detail.view.project_id or spec.version != report.spec_version):
        return None
    batch, active = _confirmed_batch(detail, detail.workflow.plan)
    review = next((e for e in reversed(detail.events) if e.event_type == "project.reviewed"), None)
    if (not batch or not review or batch.seq >= review.seq
            or review.payload.get("snapshot") != snapshot or review.payload.get("verdict") != report.verdict
            or any(e.seq > review.seq and e.event_type in {"project.resumed", "work.started", "work.rework",
                   "project.stopped", "project.error", "approval.requested"} for e in detail.events)):
        return None
    if any(o.spec_version != spec.version or o.phase == m.Phase.RELEASE or
           o.status == m.WorkOrderStatus.IN_PROGRESS for o in active):
        return None
    return batch, active, review


def _validate_qa_recheck(detail: m.ProjectDetailResponse, workspace: WorkspaceManager, grant: QARecheck):
    report = detail.view.latest_review
    same = grant.evidence_approval and report and report.verdict == m.AuditVerdict.BLOCKED
    saved = _reviewed_batch(detail, grant.snapshot_hash if same else grant.previous_snapshot)
    return validate_recheck(detail, workspace, grant, saved, _HOST_ROOT)


def pending_qa_recheck(detail: m.ProjectDetailResponse, workspace: WorkspaceManager,
                       grant: QARecheck) -> m.WorkOrder | None:
    validated = _validate_qa_recheck(detail, workspace, grant)
    return validated.order if validated else None


def pending_rework(detail: m.ProjectDetailResponse, snapshot: str,
                   extra: ExtraRework | None = None) -> ReworkPlan | None:
    saved = _reviewed_batch(detail, snapshot)
    if not saved:
        return None
    batch, active, review = saved
    report = detail.view.latest_review
    selected = set(extra.order_ids) if extra else set()
    if not extra and any(e.seq > batch.seq and e.event_type == "project.resumed"
                         and e.payload.get("phase") == "qa_recheck" for e in detail.events):
        # A negative recheck is a decision point, not an ordinary repair checkpoint.
        return None
    if extra and report.verdict == m.AuditVerdict.BLOCKED:
        result = qa_rework(active, report, detail.events, detail.deliverables, detail.evidence, selected)
        if not result:
            return None
    else:
        if extra and report.verdict == m.AuditVerdict.CHANGES_REQUESTED:
            active = [_before_limit_block(o, detail.events, batch, review, report) for o in active]
        result = plan_rework(active, report, detail.events, detail.deliverables, detail.evidence, extra_ids=selected)
    if extra is not None:
        if (extra.review_id != report.review_id or extra.snapshot_hash != snapshot
                or not selected or len(selected) != len(extra.order_ids) or not selected <= result.exhausted.keys()
                or any(selected.intersection(e.payload.get("extra_rework_ids", []))
                       and (e.payload.get("review_id") == report.review_id or e.payload.get("snapshot") == snapshot)
                       for e in detail.events if e.event_type == "project.resumed")):
            return None
        members = {a.instance_id: a for a in detail.brief.selected_members}
        for order in active:
            if order.order_id not in selected and order.order_id not in result.held_docs:
                continue
            member = members.get(order.instance_id)
            if (not member or member.role_id != order.role_id or member.read_only or not order.write_scope
                    or not set(order.write_scope) <= set(member.write_scope)
                    or order.phase != m.Phase.EXECUTION):
                return None
            if order.order_id in result.held_docs:
                continue
            if (order.status != m.WorkOrderStatus.AWAITING_REVIEW
                    or (order.rework_count != order.max_reworks and order.order_id not in result.stalled)
                    or not order.max_reworks):
                return None
            result.repairs[order.order_id] = result.exhausted.pop(order.order_id)
            result.progress[order.order_id] = repair_progress(order, report, [])
    if not result.repairs:
        return None
    grants = {g.attempt_id: g for g in detail.grants}
    for order in active:
        # File-only repairs must stay bound to the submitted grant too. An
        # extension only changes the attempt budget, never the tool or path caps.
        if order.order_id in selected and (
                report.reviewed_attempts.get(order.order_id) != order.attempt_id
                or not matches_closed_grant(order, grants.get(order.attempt_id), "awaiting_review")):
            return None
        rechecking = (order.order_id in result.reverify or order.order_id in result.repairs
                      or order.status == m.WorkOrderStatus.AWAITING_REVIEW
                      and not result.repairs.keys().isdisjoint(order.dependencies))
        if (rechecking and order.role_id == "qa" and not order.write_scope and "run_command" in order.allowed_tools
                and not matches_closed_grant(order, grants.get(order.attempt_id), order.status)):
            return None
    return result


def available_rework(detail: m.ProjectDetailResponse, snapshot: str, *,
                     features: FeatureSettings | None = None) -> list[str]:
    """Advertise only grants that the resume endpoint would admit right now."""
    if features is not None and (not features.work_orders_enabled or not features.matches_execution_mode(detail.events)):
        return []
    saved = _reviewed_batch(detail, snapshot)
    if not saved:
        return []
    _, orders, _ = saved
    report = detail.view.latest_review
    targets = {r.order_id for r in report.rework_instructions}
    ids = [o.order_id for o in orders if o.order_id in targets and o.phase == m.Phase.EXECUTION
           and o.write_scope and (o.rework_count == o.max_reworks or
                                  repair_progress(o, report, detail.events)["streak"] >= 2)]
    def valid(selected):
        grant = ExtraRework(review_id=report.review_id, snapshot_hash=snapshot, order_ids=selected)
        return pending_rework(detail, snapshot, grant) is not None
    if not ids or valid(ids):
        return ids
    if report.verdict == m.AuditVerdict.BLOCKED:
        return []
    return [oid for oid in ids if valid([oid])]


def _unstarted_repairs(detail, snapshot, active, batch):
    """Resume a failed capability negotiation before any tool or file operation ran."""
    marker = next((e for e in reversed(detail.events) if e.event_type == "project.resumed"), None)
    if (not marker or marker.seq < batch.seq or marker.payload.get("phase") != "rework"
            or marker.payload.get("snapshot") != snapshot or detail.view.status != "blocked"):
        return []
    events = [e for e in detail.events if e.seq > marker.seq]
    repairs = {e.payload["order_id"] for e in events if e.event_type == "work.rework"}
    if (not repairs or repairs != set(marker.payload.get("order_ids", [])) or not repairs <= active.keys()
            or not any(e.event_type == "project.reviewed" and e.payload.get("snapshot") == snapshot for e in events)):
        return []
    retry = []
    for oid, order in active.items():
        if (order.project_id != detail.view.project_id or order.spec_version != detail.view.current_spec_version
                or order.phase not in {m.Phase.EXECUTION, m.Phase.VERIFICATION}):
            return []
        if order.status == m.WorkOrderStatus.PENDING or (
                order.status == m.WorkOrderStatus.REWORK and oid in repairs):
            continue
        if order.status != m.WorkOrderStatus.BLOCKED or oid not in repairs:
            return []
        if detail.harness_config.resolve(order.role_id, order.instance_id, order.routing_tier).backend not in {
                m.HarnessBackend.CODEX, m.HarnessBackend.ANTIGRAVITY}:
            return []
        attempt = [e for e in events if e.actor == order.instance_id]
        starts = [e for e in attempt if e.event_type == "work.started"]
        failures = [e for e in attempt if e.event_type == "work.blocked"]
        if (len(starts) != 1 or starts[0].payload.get("order_id") != oid
                or starts[0].payload.get("snapshot") != snapshot or len(failures) != 1
                or failures[0].payload.get("reason") != order.blocked_reason
                or not any(e.event_type == "help.unresolved" and e.payload.get("blocking") for e in attempt)
                or any(e.payload.get("tool_name") for e in attempt if e.event_type == "harness.activity")):
            return []
        last = next((d for d in reversed(detail.deliverables) if d.order_id == oid), None)
        if (not last or last.result_snapshot != snapshot or last.self_check_commands
                or not any(h.blocks_current_order and any(key in h.needed_capability + h.discovered_dependency
                           for key in ("文件工具", "文件读取", "文件访问", "read_file", "effective_tools",
                                       "workspace_file_access")) for h in last.help_requests)):
            return []
        retry.append(order)
    return retry


def resume_orders(detail: m.ProjectDetailResponse, snapshot: str) -> list[m.WorkOrder]:
    spec = _resumable_spec(detail, snapshot, m.SpecStatus.LOCKED, allow_stopped=True)
    if not spec:
        return []
    view, plan = detail.view, detail.workflow.plan
    batch, orders = _confirmed_batch(detail, plan)
    if not batch:
        return []
    active = {o.order_id: o for o in orders}
    retry = _unstarted_repairs(detail, snapshot, active, batch)
    if retry:
        return retry
    # An interrupted worker may have touched files before returning a delivery.
    # Never treat a new snapshot recorded by an exception handler as a checkpoint.
    deliveries = {d.order_id for d in detail.deliverables if d.order_id in active}
    last = next((d for d in reversed(detail.deliverables) if d.order_id in active), None)
    if snapshot != (last.result_snapshot if last else plan.snapshot):
        return []
    started, blocked, deferred = {}, {}, {}
    stopped = None
    for event in detail.events:
        if event.seq <= batch.seq:
            continue
        if event.event_type == "work.started":
            started[event.payload.get("order_id")] = event
        elif event.event_type == "work.blocked":
            blocked[event.payload.get("order_id")] = event
        elif event.event_type == "work.deferred":
            deferred[event.payload.get("order_id")] = event
        elif event.event_type == "project.stopped":
            stopped = event
        elif event.event_type == "review.invalidated":
            return []
    if view.status == "stopped" and not stopped:
        return []
    pending = []
    for oid, order in active.items():
        if (order.project_id != view.project_id or order.spec_version != spec.version
                or order.phase not in {m.Phase.EXECUTION, m.Phase.VERIFICATION}):
            return []
        if order.status in {m.WorkOrderStatus.ACCEPTED, m.WorkOrderStatus.AWAITING_REVIEW}:
            if oid not in deliveries:
                return []
            continue
        if oid in deliveries:
            if resumable_request(detail, order, active, started.get(oid)):
                pending.append(order)
                continue
            return []
        if order.status == m.WorkOrderStatus.PENDING and oid not in started:
            pending.append(order)
            continue
        start, failure = started.get(oid), blocked.get(oid)
        if (not start or start.project_id != view.project_id or start.actor != order.instance_id
                or start.payload.get("version") != spec.version):
            return []
        backend = detail.harness_config.resolve(order.role_id, order.instance_id, order.routing_tier).backend
        if backend not in {m.HarnessBackend.CODEX, m.HarnessBackend.ANTIGRAVITY}:
            return []
        if order.status == m.WorkOrderStatus.PENDING:
            # Only a discarded isolated copy can return to pending after it started.
            # A generic stop (including one during a host command) is insufficient.
            discard = deferred.get(oid)
            if (view.status != "stopped" or not stopped or not discard or stopped.actor != "system"
                    or stopped.project_id != view.project_id or discard.project_id != view.project_id
                    or not start.seq < discard.seq < stopped.seq or discard.actor != order.instance_id
                    or discard.payload.get("version") != spec.version or discard.payload.get("discarded") is not True
                    or (failure and failure.seq > start.seq)):
                return []
            pending.append(order)
            continue
        if (order.status != m.WorkOrderStatus.BLOCKED or not failure or failure.seq <= start.seq
                or failure.actor != order.instance_id or failure.payload.get("reason") != order.blocked_reason):
            return []
        # Earlier releases did not record a typed timeout. Only accept the exact
        # staging-runner interruption, never a partial match on user or tool text.
        if failure.payload.get("transient") is not True and order.blocked_reason not in {
            f"{backend} 主通道中断或超时，任务已发送，未自动重试",
            f"{backend} 主通道中断，任务已发送，未自动重试",
        }:
            return []
        pending.append(order)
    if view.status == "blocked" and not any(o.status == m.WorkOrderStatus.BLOCKED for o in pending):
        return []
    return pending


def pending_model_review(detail: m.ProjectDetailResponse, snapshot: str, *, native=False):
    """A blocked model selection is a checkpoint, never permission to retry a writer."""
    view, report = detail.view, detail.view.latest_review
    if (not report or view.status != "blocked" or report.verdict != m.AuditVerdict.BLOCKED
            or report.code_accepted or view.code_accepted or report.rework_instructions
            or report.snapshot_hash != snapshot or view.current_snapshot != snapshot
            or report.project_id != view.project_id or report.spec_version != view.current_spec_version):
        return None
    if native:
        # Native CLI projects have no Web confirmation. This entry point must
        # never be usable to resume a Web session under different permissions.
        if (detail.workspace_path or detail.workflow != m.Workflow() or detail.mode != "live"
                or detail.session_state != "active" or view.pending_approvals or not detail.specs
                or detail.specs[-1].status != m.SpecStatus.LOCKED):
            return None
        batch, orders = view.current_batch(detail.events)
        event = next((e for e in reversed(detail.events) if e.event_type == "project.reviewed"), None)
        if not batch or not event or event.seq <= batch.seq:
            return None
    else:
        saved = _reviewed_batch(detail, snapshot)
        if not saved:
            return None
        batch, orders, event = saved
    retry = blocked_reviewers(detail.events, orders)
    ids = {o.order_id for o in orders}
    if (not ids or event.actor != "pm" or event.payload.get("retry_review") is not True
            or event.project_id != view.project_id or event.payload.get("author_models") != report.author_models
            or event.payload.get("review_id") != report.review_id or event.payload.get("snapshot") != snapshot
            or report.reviewed_attempts != {o.order_id: o.attempt_id for o in orders if o.attempt_id}
            or event.payload.get("reviewed_attempts") != report.reviewed_attempts
            or event.payload.get("model_block") not in report.blocking_reasons
            or event.payload.get("blocked_reviewers") != [o.order_id for o in retry]
            or any(o.spec_version != report.spec_version or o.project_id != view.project_id or o.phase == m.Phase.RELEASE
                   or (o not in retry and o.status != m.WorkOrderStatus.AWAITING_REVIEW) for o in orders)
            or any(a.work_order_id in ids for a in detail.approval_requests)
            or any(op.work_order_id in ids for op in detail.external_operations)
            or any(e.seq > event.seq and e.event_type in {"project.resumed", "work.started", "work.blocked",
                   "project.stopped", "project.error", "approval.requested", "review.invalidated"} for e in detail.events)
            or any(e.seq > batch.seq and e.event_type == "project.resumed" and e.payload.get("phase") == "qa_recheck"
                   for e in detail.events)):
        return None
    if "written_reviewers" in event.payload:
        # No other finding may be addressed by this read-only, single-candidate path.
        written = written_reviewers(detail, snapshot)
        if (retry or not written or written != event.payload["written_reviewers"]
                or event.payload.get("spec_digest") != spec_digest(detail.specs[-1])
                or report.blocking_reasons != [event.payload["model_block"]] or not report.execution_complete
                or any(c.status != "unverified" or c.evidence_ids for c in report.criteria_statuses)
                or any(e.seq > event.seq and e.event_type in {"diff.audited", "work.finished", "model.observed",
                       "model.bound", "work.review_recheck", "work.reverify", "work.rework"} for e in detail.events)):
            return None
        return [o for o in orders if o.order_id in written]
    for o in retry:
        if o.base_snapshot != snapshot or not o.attempt_id or any(
                e.event_type == "diff.audited" and e.payload.get("order_id") == o.order_id
                and e.payload.get("changed_files") for e in detail.events):
            return None
    return retry


def prepare_model_review(store, runner, detail, orders):
    """Use the same restricted orders and author-aware routes at admission and under the lock."""
    _, active = detail.view.current_batch(detail.events)
    event = next(e for e in reversed(detail.events) if e.event_type == "project.reviewed")
    written = event.payload.get("written_reviewers", {})
    authors = authors_for(store, detail.view.project_id)
    if authors.names != detail.view.latest_review.author_models:
        raise WorkspaceChangedError("复核作者或终审记录已变化，无法恢复本次验证")
    prepared, backends = [], set()
    for original in orders:
        order = original.model_copy(deep=True)
        order.write_scope = []
        if order.order_id in written:
            order.allowed_tools = [t for t in order.allowed_tools if t in READ_ONLY_TOOLS]
            order.allowed_commands = []
            order.allowed_environments = []
            order.rework_feedback.append("只读复核当前候选和已有测试。请重新核对差异和验收项，禁止写入、运行命令及外部操作。")
        else:
            order.allowed_tools = [t for t in order.allowed_tools if t in READ_ONLY_TOOLS or t == "run_command"]
            order.allowed_environments = (["isolated"] if order.allowed_environments is None
                                          or "isolated" in order.allowed_environments else [])
        backends.add(selected_backend(reviewer_session(runner, authors, active, order).binding))
        prepared.append(order)
    backends.add(selected_backend(reviewer_session(runner, authors, active).binding))
    return prepared, written, backends


def retry_model_review(pm, detail, orders, *, save_config=False):
    """Re-run only the failed verifiers and final review on the locked candidate."""
    pid, expected = detail.view.project_id, detail.view.current_snapshot
    saved_id = detail.view.latest_review.review_id
    detail = pm.store.get_project_detail(pid)
    checked = pending_model_review(detail, expected, native=not detail.workspace_path and not detail.workflow.plan)
    _, active = detail.view.current_batch(detail.events)
    if (checked is None or checked != orders or detail.view.latest_review.review_id != saved_id
            or not pm.features.work_orders_enabled or any(o.role_id in pm.features.disabled_roles for o in active)
            or pm.workspace.compute_snapshot() != expected):
        raise WorkspaceChangedError("复核角色已停用或候选快照已变化，无法恢复本次验证")
    brief, spec = pm._context(pid)
    # A failed preflight must not consume the checkpoint, change the saved CLI
    # bindings or issue a single verifier lease, even for a PM-only retry.
    prepared, written, backends = prepare_model_review(pm.store, pm.runner, detail, checked)
    check_review_backends(backends, pm.runner)
    if save_config:
        pm.store.set_project_meta(pid, harness_config=pm.runner.harness_config)
    pm.workspace.authorized_scope = []
    pm._event(pid, "project.resumed", phase="cross_review", snapshot=expected, version=spec.version,
              order_ids=[o.order_id for o in orders], review_id=detail.view.latest_review.review_id)
    for original, order in zip(checked, prepared, strict=True):
        checkpoint()
        if order.order_id in written:
            pm._event(pid, "work.review_recheck", order.instance_id, order_id=order.order_id,
                      source_attempt_id=order.attempt_id, audit_seq=written[order.order_id],
                      version=spec.version, snapshot=expected)
        pm._execute(spec, order, recheck_only=True)
        if pm.workspace.compute_snapshot() != expected:
            raise WorkspaceChangedError("重新复核时工作区已变化，结果不可用于验收")
        if order.order_id in written and blocked_reviewers(pm.store.list_events(pid), [order]):
            # A provider fallback may have resolved to an author. The read-only
            # lease has closed with no submission. Keep the last audited delivery
            # as the candidate and the declined attempt in the audit trail.
            pm.store.save_work_order(original)
            pm._event(pid, "work.review_declined", order.instance_id, order_id=order.order_id,
                      source_attempt_id=original.attempt_id, attempt_id=order.attempt_id, reason=order.blocked_reason)
            pm._message(pid, "status", order.blocked_reason)
    pm._advance(brief, spec, review_only=True)


@dataclass(frozen=True)
class ResumePlan:
    phase: Literal["dispatch", "review", "planning", "rework", "orders", "qa_recheck", "cross_review"]
    members: list[m.RoleAssignment] | list[m.WorkOrder]
    repair: ReworkPlan | None = None
    recheck: ValidatedRecheck | None = None
    verification: m.VerificationResume | None = None


def _rejected_qa_launch(events: list[m.ProjectEvent], qa: m.WorkOrder, snapshot: str) -> bool:
    """Old agy rejected both selectors before the first prompt. Require the host's exact receipts."""
    trail = [e for e in events if not e.event_type.startswith(('conversation.', 'consult.'))
             and e.event_type != 'queue.changed'
             and not (e.event_type == 'harness.activity' and e.payload.get('lane') == 'discussion')]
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


def _pending_verification(detail: m.ProjectDetailResponse, snapshot: str, flags: FeatureSettings) -> ResumePlan | None:
    """Continue a confirmed batch at QA, preserving the writer and its closed lease."""
    view, flow = detail.view, detail.workflow
    if (not flags.qa_enabled or not flags.work_orders_enabled or view.status != 'blocked'
            or view.code_accepted or view.deployed_to_production or detail.candidate_changed or detail.workspace_busy
            or not detail.created_at or detail.pending_turns or detail.delivery or detail.help_exchanges
            or detail.answer_orders or not _resumable_spec(detail, snapshot, m.SpecStatus.LOCKED)):
        return None
    batch, orders = _confirmed_batch(detail, flow.plan)
    if not batch or len(orders) != 2:
        return None
    writer, qa = orders
    if (writer.phase != m.Phase.EXECUTION or writer.status != m.WorkOrderStatus.AWAITING_REVIEW
            or writer.answer_for or not writer.write_scope or writer.base_snapshot != flow.plan.snapshot
            or qa.phase != m.Phase.VERIFICATION or qa.role_id != 'qa' or qa.status != m.WorkOrderStatus.BLOCKED
            or not can_reverify(qa) or qa.base_snapshot != snapshot or qa.dependencies != [writer.order_id]
            or not qa.criteria_ids or not qa.attempt_id or qa.attempt_id == writer.attempt_id
            or any(o.project_id != view.project_id or o.spec_version != view.current_spec_version or o.rework_count
                   or o.role_id in flags.disabled_roles for o in orders)
            or view.latest_review and view.latest_review.spec_version >= view.current_spec_version):
        return None
    confirmed = next(e for e in reversed(detail.events) if e.event_type == 'plan.confirmed')
    base = batch.payload.get('batch_base_files')
    if (confirmed.actor != 'pm' or batch.actor != 'pm' or confirmed.payload.get('lightweight') is not False
            or confirmed.payload.get('rework_limit') != flow.rework_limit
            or not isinstance(base, dict) or not all(isinstance(k, str) and isinstance(v, str) and v.isascii()
                                                     for k, v in base.items())
            or WorkspaceManager.snapshot_for(base) != flow.plan.snapshot):
        return None
    grants = [g for g in detail.grants if g.order_id == qa.order_id]
    if (len(grants) != 1 or not matches_closed_grant(qa, grants[0], 'blocked') or grants[0].issued_snapshot != snapshot
            or any(e.order_id == qa.order_id or e.attempt_id == qa.attempt_id for e in detail.evidence)):
        return None
    submitted = [d for d in detail.deliverables if d.order_id in (writer.order_id, qa.order_id)]
    if len(submitted) != 1:
        return None
    result = submitted[0]
    if (result.order_id != writer.order_id or result.attempt_id != writer.attempt_id or not result.changed_files
            or result.unresolved_issues or result.help_requests
            or result.role_id != writer.role_id or result.instance_id != writer.instance_id
            or result.spec_version != writer.spec_version or result.base_snapshot != writer.base_snapshot
            or result.result_snapshot != snapshot or not verified_audit(detail, batch, writer, result)):
        return None
    events = [e for e in detail.events if e.seq > batch.seq]
    finishes = [e for e in events if e.event_type == 'work.finished']
    if (len(finishes) != 1 or any(e.event_type in {'project.resumed', 'project.reviewed', 'review.invalidated',
                                                   'work.rework', 'work.reverify', 'project.stopped'} for e in events)
            or not _rejected_qa_launch([e for e in events if e.seq > finishes[0].seq], qa, snapshot)):
        return None
    checks = sum(c.environment == 'isolated' and c.sandboxed and c.verification_eligible and c.exit_code == 0
                 and c.snapshot_hash == snapshot and c.attempt_id == writer.attempt_id for c in result.self_check_commands)
    context = [view.project_id, detail.created_at, detail.workspace_path, detail.auto_delivery_enabled,
               snapshot, flow.model_dump(), spec_digest(detail.specs[-1]), batch.seq, writer.model_dump(),
               qa.model_dump(), detail.harness_config.model_dump(), flags.model_dump()]
    key = hashlib.sha256(json.dumps(context, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    offer = m.VerificationResume(key=key, changed_files=len(result.changed_files), passed_checks=checks,
                                 criteria_count=len(qa.criteria_ids))
    return ResumePlan('orders', [qa], verification=offer)


def resume_backends(store, runner, detail, plan: ResumePlan) -> set[m.HarnessBackend] | None:
    """Find the engines this saved action can select before any new writes."""
    if plan.phase == "cross_review":
        return prepare_model_review(store, runner, detail, plan.members)[2]
    if plan.phase not in {"orders", "rework", "qa_recheck"} or not hasattr(runner, "model_bindings"):
        return None  # Planning and deterministic host integrations use their normal routes.
    attachment = bool(plan.recheck and plan.recheck.followup)
    if attachment and not hasattr(runner, "attach_review_evidence"):
        raise ReviewBlocked("当前执行器无法交付只读补验原件")
    scheduled = plan.members
    if repair := plan.repair:
        targets = repair.repairs.keys() | repair.rechecks | repair.reverify
        scheduled = [o for o in scheduled if o.order_id in targets]
    workers = [o for o in scheduled if o.phase != m.Phase.VERIFICATION or o.answer_for]
    backends = {selected_backend(detail.harness_config.resolve(o.role_id, o.instance_id, o.routing_tier)) for o in workers}
    if any(o.write_scope for o in workers):
        # A new delivery can change every eligible reviewer. The pinned route
        # is checked by the runner when the candidate actually exists.
        return backends
    confirmed = next((e for e in reversed(detail.events) if e.event_type == "plan.confirmed"), None)
    if not attachment and confirmed and confirmed.payload.get("lightweight"):
        return backends
    _, active = detail.view.current_batch(detail.events)
    authors = authors_for(store, detail.view.project_id)
    for order in scheduled:
        if order not in workers:
            session = reviewer_session(runner, authors, active, order, attachment=attachment)
            backends.add(selected_backend(session.binding))
    final = reviewer_session(runner, authors, active, attachment=attachment)
    backends.add(selected_backend(final.binding))
    return backends


def resolve_resume(detail: m.ProjectDetailResponse, workspace: WorkspaceManager, *, snapshot: str | None = None,
                   review_command: str = "", extra: ExtraRework | None = None,
                   qa_recheck: QARecheck | None = None,
                   features: FeatureSettings | None = None) -> ResumePlan | None:
    """Select the same checkpoint for display, request admission and execution under the lock."""
    flags = features or FeatureSettings.full()
    if not flags.matches_execution_mode(detail.events):
        return None
    if qa_recheck:
        if not flags.qa_enabled or not flags.work_orders_enabled:
            raise WorkspaceChangedError("测试（QA）或工单系统已停用，当前不支持 QA 补验")
        check = _validate_qa_recheck(detail, workspace, qa_recheck)
        if not check or extra or review_command:
            raise WorkspaceChangedError("只读补验必须匹配原 QA 工单、终审、授权清单及候选快照")
        return ResumePlan("qa_recheck", [check.order], recheck=check)
    if extra and not flags.work_orders_enabled:
        raise WorkspaceChangedError("工单系统与返工流程已停用，请先重新开启工单系统或重新规划")

    if snapshot is None:
        snapshot = workspace.compute_snapshot()
    disabled = flags.disabled_roles
    if not extra and can_resume_review(detail, snapshot):
        if any(a.role_id in disabled for a in detail.brief.selected_members):
            return None
        return ResumePlan("review", detail.brief.selected_members)
    if review_command:
        raise WorkspaceChangedError("当前没有可直接恢复的技术评审，请核对工作区与待决事项")
    if not extra and _can_resume_dispatch(detail, snapshot, flags):
        return ResumePlan("dispatch", [])
    if not extra and can_resume_planning(detail, snapshot):
        if any(a.role_id in disabled for a in detail.brief.selected_members):
            return None
        return ResumePlan("planning", detail.brief.selected_members)
    if flags.work_orders_enabled and not extra and (retry := pending_model_review(detail, snapshot)) is not None:
        _, active = detail.view.current_batch(detail.events)
        if any(o.role_id in disabled for o in active):
            return None
        return ResumePlan("cross_review", retry)
    if flags.work_orders_enabled and (repair := pending_rework(detail, snapshot, extra)):
        _, active = detail.view.current_batch(detail.events)
        if any(o.role_id in disabled for o in active if o.order_id in repair.repairs or o.order_id in repair.reverify):
            return None
        return ResumePlan("rework", active, repair=repair)
    if extra:
        raise WorkspaceChangedError("请核对当前终审、候选快照和已暂停的原工单。QA 要求同时修复的依赖需一起选择。")
    if verification := _pending_verification(detail, snapshot, flags):
        return verification
    orders = resume_orders(detail, snapshot)
    if any(o.role_id in disabled for o in orders):
        return None
    return ResumePlan("orders", orders) if orders else None


def resume(pm, pid: str, *, review_command: str = "", extra: ExtraRework | None = None,
           qa_recheck: QARecheck | None = None, verification_key: str | None = None,
           current_features: Callable[[], FeatureSettings] | None = None):
    def checked_plan():
        # Check under the workspace lock, and again after potentially slow engine probes.
        detail = pm.store.get_project_detail(pid)
        detail.auto_delivery_enabled = getattr(pm, 'auto_delivery_enabled', False)
        flags = getattr(pm, 'features', None)
        plan = resolve_resume(detail, pm.workspace, review_command=review_command, extra=extra,
                              qa_recheck=qa_recheck, features=flags)
        if verification_key is not None:
            if (not plan or not plan.verification or plan.verification.key != verification_key
                    or current_features and current_features() != flags):
                raise VerificationChanged('验收条件已变化，本次未启动 QA。请刷新后核对工作区和设置。')
        elif not plan or plan.verification:
            raise WorkspaceChangedError("没有可安全恢复的断点，或工作区已变更")
        return detail, plan

    detail, decision = checked_plan()
    if decision.phase in {"orders", "rework", "qa_recheck"}:
        try:
            check_review_backends(resume_backends(pm.store, pm.runner, detail, decision) or set(), pm.runner)
        except ReviewBlocked as exc:
            pm._message(pid, "status", str(exc))
            return
        if decision.verification:
            detail, decision = checked_plan()
    if decision.recheck:
        return decision.recheck.run(pm)
    checkpoint()
    snapshot = detail.view.current_snapshot
    plan = detail.workflow.plan
    if decision.phase == "cross_review":
        try:
            return retry_model_review(pm, detail, decision.members)
        except ReviewBlocked as exc:
            # A configuration conflict does not consume the candidate or turn
            # this routable checkpoint into an unrecoverable execution error.
            pm._message(pid, "status", str(exc))
            return
    pm.workspace.authorized_scope = plan.write_scope
    if decision.phase == "dispatch":
        from pm_orchestrator.conversation import execute
        return execute(pm, pid, plan, resume_dispatch=True)
    if decision.phase in {"review", "planning"}:
        if review_command:
            pm._message(pid, "answer", review_command, role="user", actor="user", mode="review")
        pm._event(pid, "project.resumed", phase=decision.phase,
                  snapshot=snapshot, version=detail.view.current_spec_version)
        brief = detail.brief.model_copy(update={"user_request": (
            f"仅执行以下已确认计划，不扩大范围：\n{plan.content}\n写入范围：{plan.write_scope}\n"
            "按当前签核意见修正规格，保留条款 ID，逐项处理异议。")})
        pm._plan_and_execute(brief, confirmed=True, resume_review=detail)
        return
    brief, spec = pm._context(pid)
    orders = decision.members
    if repair := decision.repair:
        pm._event(pid, "project.resumed", phase="rework", snapshot=snapshot, version=spec.version,
                  order_ids=list(repair.repairs), review_id=detail.view.latest_review.review_id,
                  extra_rework_ids=extra.order_ids if extra else [], attempts=extra.attempts if extra else 0)
        if extra:
            for order in orders:
                if order.order_id in extra.order_ids:
                    # pending_rework admitted only submitted orders, including those
                    # paused by _before_limit_block. A budget pause is not a tool denial.
                    order.status, order.blocked_reason = m.WorkOrderStatus.AWAITING_REVIEW, ""
                    order.max_reworks = order.rework_count + extra.attempts
                    order.rework_feedback.append(f"用户仅授权本次追加修复，最多 {extra.attempts} 次。按最新审查逐项修改和补测，"
                                                 "不扩大文件范围，不访问外部服务，不发布。")
                    if extra.note.strip():
                        order.rework_feedback.append("补充复现信息（仅限已确认范围）：" + extra.note.strip())
        if not pm._schedule_rework(pid, orders, repair):
            raise OrchestratorError("没有可安全派发的返工单")
        pm._advance(brief, spec)
        return
    for order in orders:
        if order.status == m.WorkOrderStatus.BLOCKED:
            order.status, order.blocked_reason = m.WorkOrderStatus.PENDING, ""
            pm.store.save_work_order(order)
    pm._event(pid, "project.resumed", order_ids=[o.order_id for o in orders], snapshot=detail.view.current_snapshot,
              **({'phase': 'verification'} if decision.verification else {}))
    if decision.verification:
        pm._message(pid, 'status', '开发改动已保留，已从独立 QA 继续验收。')
    pm._advance(brief, spec)
