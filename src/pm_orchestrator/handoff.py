"""Durable, attempt-bound handoffs between members in one dispatch batch."""

from __future__ import annotations

from pm_orchestrator import models as m
from pm_orchestrator.cross_review import authors_for, blocked_reviewers, review_evidence
from pm_orchestrator.interfaces import PolicyViolationError
from pm_orchestrator.memory import excerpt, redact, redacted_request
from pm_orchestrator.rework import (
    READ_ONLY_TOOLS, _qa_failures, _routed_wait, can_reverify, isolated_finding, matches_closed_grant,
)
from pm_orchestrator.verification import command_result, evidence_passed, verified_by, verifier_orders
from pm_orchestrator.workspace import normalize_relative


_DONE = {m.WorkOrderStatus.AWAITING_REVIEW, m.WorkOrderStatus.ACCEPTED}
_WAITING = {m.WorkOrderStatus.PENDING, m.WorkOrderStatus.REWORK}
_WAIT_FOR_PM = "等待 PM 确认依赖工单的返工安排"
_CHECK_SUBMITTED = "已提交所请求验收项的核验记录，请按证据编号核对各项结果。"
_REPAIR_SUBMITTED = "PM 指定的修复工单已提交，请在当前候选上独立复验。"


def _event(pm, item, action, *, actor=None, **payload):
    req = item.request
    pm._event(item.project_id, f"help.{action}", actor or item.target_instance_id,
              order_id=req.work_order_id, request_id=req.request_id, source_instance_id=req.from_instance_id,
              target_order_id=item.target_order_id, target_instance_id=item.target_instance_id,
              answer_order_id=item.answer_order_id, attempt_id=item.target_attempt_id, **payload)


def open_request(pm, source, request):
    """An idempotency key is local to the source order. Reuse cannot change its meaning."""
    req = redacted_request(request)
    previous = next((item for item in pm.store.list_help_exchanges(source.project_id)
                     if (item.request.work_order_id, item.request.request_id) ==
                     (source.order_id, req.request_id)), None)
    if previous is None:
        return m.HelpExchange(project_id=source.project_id, spec_version=source.spec_version, request=req,
                              criteria_ids=source.criteria_ids, source_attempt_id=source.attempt_id)
    if req != previous.request:
        pm._block(source, f"求助编号 {req.request_id} 已用于其他问题，请使用新的编号")
    elif (req.blocks_current_order and source.status in _DONE
          and (not source.attempt_id or previous.source_attempt_id != source.attempt_id)):
        # It is a new submission, but the member reports the same unresolved dependency.
        reason = f"支援完成后依赖仍未解决：{req.discovered_dependency}"
        reject(pm, previous, reason)
        pm._block(source, reason)
    return None


def reject(pm, item, reason, *, failure_stage=None):
    if item.status != "blocked":
        item.status, item.reason = "blocked", redact(reason)
        pm.store.save_help_exchange(item)
    _event(pm, item, "unresolved", actor=item.request.from_instance_id,
           reason=item.reason, blocking=item.request.blocks_current_order,
           **({"failure_stage": failure_stage} if failure_stage else {}))


def support_goal(item, phase):
    """The inbox is the only place where a member receives the question text."""
    goal = f"处理工单 {item.request.work_order_id} 的求助 {item.request.request_id}，见本轮求助记录。"
    return f"受控 release：{goal}" if phase == m.Phase.RELEASE else goal


def _question(item, *, include_text=True):
    req = item.request
    text = (excerpt(req.discovered_dependency, 2400) if include_text else
            "原问题可能含有当前授权外的信息。请在授权内核对上述验收项，无法确认时说明需要 PM 协助。")
    return (f"求助 {req.request_id} 来自 {req.from_instance_id}（{req.work_order_id}），"
            f"验收项 {', '.join(item.criteria_ids)}：{text}\n"
            "仅就问题回复，不扩大授权。不转发凭据、私有笔记或无关文件内容。"
            "按来源工单和请求编号填写 help_replies，说明结论、依据和未决事项。")


def _reply_note(item):
    return (f"求助 {item.request.request_id} 的答复，来自 {item.target_instance_id}"
            f"（{item.answer_order_id or item.target_order_id}，快照 {item.snapshot_hash}）："
            f"{excerpt(item.answer, 3000)}\n证据编号：{', '.join(item.evidence_ids) or '无'}。"
            "请核对当前候选，答复不能代替验收。")


def paused(pm, target):
    """Also retain requests that arrive after a recoverable pause began."""
    if target.answer_for or not target.attempt_id:
        return False
    if any(a.work_order_id == target.order_id and a.requested_by == target.instance_id
           for a in pm.get_status(target.project_id).pending_approvals):
        return True
    events = pm.store.list_events(target.project_id)
    last = next((e for e in reversed(events)
                 if e.payload.get("order_id") == target.order_id and e.event_type.startswith("work.")), None)
    if (not last or last.event_type != "work.blocked" or last.actor != target.instance_id
            or last.payload.get("reason") != target.blocked_reason):
        return False
    return last.payload.get("transient") is True or bool(blocked_reviewers(events, [target]))


def route(pm, item, source, target, *, verification, already_waited):
    """Persist the inbox and wait edge together, without mutating a live worker's input."""
    item.target_order_id, item.target_instance_id = target.order_id, target.instance_id
    item.verification = verification
    if (source.status == m.WorkOrderStatus.BLOCKED and item.request.blocks_current_order
            and target.order_id in source.dependencies and not verification):
        # A multi-owner failure reports every provider. No question may implicitly
        # reopen an upstream order before PM has authorized the repair.
        item.status, item.reason = "blocked", _WAIT_FOR_PM
    modified = []
    if verification and target.status == m.WorkOrderStatus.AWAITING_REVIEW and can_reverify(target):
        # A fresh verification needs the assigned verifier's own evidence. An
        # answer-only subtask has no authority to make such a claim.
        target.status = m.WorkOrderStatus.PENDING
    if target.status in _WAITING and item.status != "blocked" and not already_waited:
        note = _question(item, include_text=_can_share_question(source, target))
        if note not in target.rework_feedback:
            target.rework_feedback.append(note)
        if verification and source.order_id not in target.dependencies:
            target.dependencies.append(source.order_id)
        modified.append(target)
    if (item.request.blocks_current_order and not verification and not already_waited
            and source.status != m.WorkOrderStatus.BLOCKED):
        if target.order_id not in source.dependencies:
            source.dependencies.append(target.order_id)
        source.status = m.WorkOrderStatus.PENDING
        modified.append(source)
    pm.store.save_help_exchange(item, *modified)


def _qa_wait(item, source, target):
    """Distinguish a failed QA dependency from an ordinary rejection or failed answer."""
    req = item.request
    return (item.status == "blocked" and not item.verification and req.blocks_current_order
            and not (item.answer_order_id or item.target_attempt_id or item.answer) and bool(item.source_attempt_id)
            and item.reason in {_WAIT_FOR_PM, f"支援完成后依赖仍未解决：{req.discovered_dependency}"}
            and source.role_id == "qa" and source.phase == m.Phase.VERIFICATION
            and (source.project_id, source.order_id, source.instance_id, source.spec_version, source.attempt_id) ==
                (item.project_id, req.work_order_id, req.from_instance_id, item.spec_version, item.source_attempt_id)
            and item.criteria_ids == source.criteria_ids and target.order_id in source.dependencies
            and target.phase == m.Phase.EXECUTION
            and (target.order_id, target.project_id, target.instance_id, target.spec_version) ==
                (item.target_order_id, item.project_id, item.target_instance_id, item.spec_version))


def authorize_repairs(pm, orders, repairs, reverify):
    """Only PM's validated repair plan may return a failed QA check to its providers."""
    by_id = {order.order_id: order for order in orders}
    checking = set(repairs) | set(reverify)
    if not any(o.role_id == "qa" and o.order_id in checking for o in orders):
        return
    exchanges = pm.store.list_help_exchanges(orders[0].project_id)
    detail = None
    for item in exchanges:
        req = item.request
        source, target = by_id.get(req.work_order_id), by_id.get(item.target_order_id)
        if (not source or source.order_id not in checking or source.status not in _WAITING
                or not target or target.order_id not in repairs or target.status != m.WorkOrderStatus.REWORK
                or not _qa_wait(item, source, target)):
            continue
        # Reuse only a request in the QA submission that the PM actually returned.
        deliveries = pm.store.list_deliverables(item.project_id, source.order_id)
        if (not deliveries or deliveries[-1].attempt_id != item.source_attempt_id
                or not any(req == redacted_request(h) for h in deliveries[-1].help_requests)):
            continue
        _event(pm, item, "reopened", actor="pm", reason=item.reason, source_attempt_id=item.source_attempt_id,
               target_rework_count=target.rework_count)
        item.status, item.reason = "routed", ""
        pm.store.save_help_exchange(item)
        for verification in exchanges:
            if (not verification.verification or verification.status != "blocked"
                    or verification.target_order_id != source.order_id):
                continue
            detail = detail or pm.store.get_project_detail(item.project_id)
            _reopen_verification(pm, by_id, detail, deliveries[-1], item, verification)


def _unchanged_checks(qa, delivery, report, assigned, checks, failed):
    """A sibling's successful checks can be repeated, never credited to the revised snapshot."""
    if not assigned or "run_command" not in qa.allowed_tools:
        return []
    recorded = set()
    for cid, fingerprint in assigned.items():
        rows = [e for e in checks if cid in e.criteria_ids]
        # A negative batch can contain a successful, separate command for this
        # criterion. Only accept that case when PM cited this very batch.
        if (not rows or cid not in delivery.criteria_claimed
                or any(e.inconclusive or e.check_kind != "command_verification"
                       or not e.passed and e.evidence_id not in failed
                       or e.criterion_fingerprints.get(cid) != fingerprint
                       or not isolated_finding(qa, delivery, report, e)
                       or command_result(e.commands, report.snapshot_hash, cid) != "verified" for e in rows)):
            return []
        recorded.update(e.evidence_id for e in rows)
    return sorted(recorded)


def _reopen_verification(pm, by_id, detail, delivery, repair, item):
    """Bind a suspended check to the failed QA attempt, including unaffected owners of that batch."""
    qa, target = by_id[repair.request.work_order_id], by_id[repair.target_order_id]
    req = item.request
    owner = by_id.get(req.work_order_id)
    if (not owner or owner.phase != m.Phase.EXECUTION or owner.order_id not in qa.dependencies
            or owner.order_id != target.order_id and owner.status != m.WorkOrderStatus.AWAITING_REVIEW
            or not req.blocks_current_order or req.from_instance_id != owner.instance_id or not item.source_attempt_id
            or item.project_id != owner.project_id or item.spec_version != owner.spec_version
            or item.target_instance_id != qa.instance_id or item.target_attempt_id != qa.attempt_id
            or item.answer_order_id or item.answer or item.evidence_ids or item.consumed_by_attempt_id
            or item.criteria_ids != owner.criteria_ids or set(item.criteria_ids).isdisjoint(qa.criteria_ids)):
        return
    replies = [r for r in delivery.help_replies if (r.work_order_id, r.request_id) == (owner.order_id, req.request_id)]
    if delivery.help_replies and (len(replies) != 1 or not replies[0].resolved or not replies[0].answer.strip()):
        return
    report = detail.view.latest_review
    if not report or report.code_accepted or not detail.specs:
        return
    # No role, scope, or attempt may change between the audited failure and PM's decision.
    grants = {g.attempt_id: g for g in detail.grants}
    for order, status in ((owner, "awaiting_review"), (target, "awaiting_review"), (qa, "blocked")):
        if (not matches_closed_grant(order, grants.get(order.attempt_id), status)
                or report.reviewed_attempts.get(order.order_id) != order.attempt_id):
            return
    original = next((d for d in detail.deliverables if d.order_id == owner.order_id
                     and d.attempt_id == item.source_attempt_id), None)
    if (not original or original.instance_id != owner.instance_id or original.spec_version != owner.spec_version
            or not any(req == redacted_request(h) for h in original.help_requests)):
        return
    history = [e for e in detail.events if e.event_type.startswith("help.") and e.project_id == item.project_id
               and (e.payload.get("order_id"), e.payload.get("request_id")) == (owner.order_id, req.request_id)]
    if len(history) < 2:
        return
    received, failure = history[-2:]
    if ((received.event_type, received.actor, failure.event_type, failure.actor) !=
            ("help.received", qa.instance_id, "help.unresolved", owner.instance_id)
            or failure.payload.get("failure_stage") != "execution" or failure.payload.get("reason") != item.reason
            or any((e.payload.get("target_order_id"), e.payload.get("target_instance_id"), e.payload.get("attempt_id")) !=
                   (qa.order_id, qa.instance_id, qa.attempt_id) for e in (received, failure))):
        return
    if item.source_attempt_id != owner.attempt_id:
        # The scheduler has already incremented the current repair target's
        # count. Other owners keep their count and may themselves have been
        # repaired in a previous round of this shared QA review.
        prior = history[-3] if len(history) >= 3 else None
        previous_count = owner.rework_count - int(owner.order_id == target.order_id)
        if (not prior or prior.event_type != "help.reopened" or prior.actor != "pm"
                or prior.payload.get("source_attempt_id") != item.source_attempt_id
                or prior.payload.get("owner_rework_count") != previous_count):
            return
        if prior.payload.get("unchanged_evidence_ids"):
            if prior.payload.get("owner_attempt_id") != owner.attempt_id:
                return
        elif not any(prior.seq < e.seq < received.seq and e.event_type == "work.finished"
                     and e.actor == owner.instance_id and e.payload.get("order_id") == owner.order_id
                     and e.payload.get("attempt_id") == owner.attempt_id for e in detail.events):
            return
    cited = {eid for instruction in report.rework_instructions if instruction.order_id == target.order_id
             and instruction.instance_id == target.instance_id for eid in instruction.evidence_ids}
    checks = _answer_evidence(qa, delivery, repair, detail.evidence)
    failures = cited & _qa_failures(qa, delivery, report, checks)
    orders = list(by_id.values())
    assigned = {c.id: m.criterion_fingerprint(c) for c in detail.specs[-1].acceptance_criteria
                if c.id in qa.criteria_ids
                and any(o.order_id == qa.order_id for o in verifier_orders(c, orders, pm.registry))}
    failed = sorted(e.evidence_id for e in checks if e.evidence_id in failures
                    and any(cid in target.criteria_ids and cid in e.criteria_ids
                            and e.criterion_fingerprints.get(cid, fingerprint) == fingerprint
                            for cid, fingerprint in assigned.items()))
    if not failed:
        return
    unchanged = {}
    if owner.order_id != target.order_id:
        if any(r.order_id == owner.order_id for r in report.rework_instructions):
            return
        scope = {cid: fp for cid, fp in assigned.items() if cid in item.criteria_ids}
        receipts = _unchanged_checks(qa, delivery, report, scope, checks, failed)
        if not receipts:
            return
        unchanged = dict(unchanged_evidence_ids=receipts, repair_order_id=target.order_id,
                         owner_attempt_id=owner.attempt_id)
    _event(pm, item, "reopened", actor="pm", reason=item.reason, source_attempt_id=item.source_attempt_id,
           owner_rework_count=owner.rework_count, repair_request_id=repair.request.request_id,
           evidence_ids=failed, review_id=report.review_id, snapshot=report.snapshot_hash, **unchanged)
    item.status, item.reason, item.target_attempt_id = "routed", "", ""
    pm.store.save_help_exchange(item)


def recheck_refs(items):
    grouped = {}
    for item in items:
        grouped.setdefault(item.target_order_id, []).append(dict(request_id=item.request.request_id,
                                                                source_attempt_id=item.source_attempt_id))
    # Keep the original single-request event format readable after upgrades.
    return {oid: refs[0] if len(refs) == 1 else refs for oid, refs in grouped.items()}


def recheck_waits(detail, qa, orders, batch_seq, prior):
    """Pin the first grant's QA submission even when later approvals add evidence or amend files."""
    events = [e for e in detail.events if batch_seq < e.seq and (not prior or e.seq < prior[0].seq)]
    own = [e for e in events if e.project_id == qa.project_id and e.actor == qa.instance_id
           and e.payload.get("order_id") == qa.order_id]
    started = next((e for e in reversed(own) if e.event_type == "work.started"), None)
    finished = next((e for e in reversed(own) if e.event_type == "work.finished"), None)
    block = next((e for e in reversed(own) if e.event_type == "work.blocked"), None)
    if (not started or not block or not finished or not started.seq < block.seq < finished.seq
            or started.payload.get("version") != qa.spec_version or finished.payload.get("status") != "blocked"):
        return None
    attempt = finished.payload.get("attempt_id")
    if not attempt or started.payload.get("attempt_id") != attempt or (not prior and attempt != qa.attempt_id):
        return None
    original = qa.model_copy(update={"status": m.WorkOrderStatus.BLOCKED, "attempt_id": attempt,
                                     "blocked_reason": block.payload.get("reason")}) if prior else qa
    delivery = next((d for d in reversed(detail.deliverables) if d.order_id == qa.order_id
                     and (not prior or d.attempt_id == attempt)), None)
    if (not delivery or delivery.attempt_id != attempt or delivery.changed_files
            or delivery.result_snapshot != started.payload.get("snapshot")
            or delivery.result_snapshot != finished.payload.get("snapshot")):
        return None
    providers = _routed_wait(original, events, delivery, orders)
    if not providers:
        return None
    inbox = {}
    for item in detail.help_exchanges:
        if item.request.work_order_id == original.order_id:
            if item.request.request_id in inbox:
                return None
            inbox[item.request.request_id] = item
    waits = []
    for provider, requests in providers.items():
        for req in requests:
            item = inbox.get(req.request_id)
            if not item or item.request != req or not _qa_wait(item, original, orders[provider]):
                return None
            waits.append(item)
    refs = recheck_refs(waits)
    if any(marker.payload.get("qa_waits") != refs for marker in prior):
        return None
    return waits


def resolve_recheck(pm, brief, spec, qa, delivery, waits, before):
    """Close only the authorized waits that this fresh, read-only QA attempt actually verifies."""
    if (not waits or not delivery or delivery.changed_files or delivery.unresolved_issues
            or any(h.blocks_current_order for h in delivery.help_requests)
            or qa.status != m.WorkOrderStatus.AWAITING_REVIEW or qa.role_id != "qa" or qa.write_scope
            or not qa.allowed_tools or not READ_ONLY_TOOLS.issuperset(qa.allowed_tools)
            or not qa.attempt_id or delivery.attempt_id != qa.attempt_id or delivery.result_snapshot != qa.base_snapshot):
        return
    orders = pm._active_orders(spec.project_id)
    authors = authors_for(pm.store, spec.project_id) if hasattr(pm.runner, "model_bindings") else None
    new = [e for e in pm.store.list_evidence(spec.project_id) if e.evidence_id not in before
           and e.order_id == qa.order_id and e.attempt_id == qa.attempt_id]
    checks = review_evidence(new, spec, orders, [delivery], qa.base_snapshot, authors)
    if not checks or len(checks) != len(new):
        return
    current = pm.store.list_help_exchanges(spec.project_id)
    # Every wait belongs to this QA's same submission and acceptance scope.
    # Validate the whole group before closing any of its individual requests.
    if not qa.criteria_ids or any(item not in current or item.criteria_ids != qa.criteria_ids
                                 or item.source_attempt_id == qa.attempt_id for item in waits):
        return
    relevant = _answer_evidence(qa, delivery, waits[0], checks)
    if not _covers_request(pm, spec, orders, waits[0], relevant, qa.base_snapshot,
                           refactor=brief.change_intent == m.ChangeIntent.REFACTOR):
        return
    for item in waits:
        item.evidence_ids = [e.evidence_id for e in relevant]
        item.snapshot_hash, item.consumed_by_attempt_id = qa.base_snapshot, qa.attempt_id
        reason, item.reason = item.reason, ""
        _resolved(pm, item, resolution="qa_recheck", reason=reason, snapshot=item.snapshot_hash,
                  evidence_ids=item.evidence_ids, source_attempt_id=item.source_attempt_id)


def _for_worker(item, order):
    return (item.spec_version == order.spec_version and item.target_instance_id == order.instance_id
            and (item.answer_order_id or item.target_order_id) == order.order_id)


def receive(pm, order):
    """Refresh the inbox at the last safe point, including for queued parallel work."""
    grants = None

    def sender(instance_id, order_id, attempt_id):
        # A later repair can narrow the sender's order. The old message was
        # written under the earlier grant, even if that grant is now revoked.
        nonlocal grants
        if attempt_id and grants is None and hasattr(pm.store, "list_grants"):
            grants = {g.attempt_id: g for g in pm.store.list_grants(order.project_id)}
        record = (grants or {}).get(attempt_id)
        if not record:
            record = pm.store.get_work_order(order_id)
            if attempt_id and record and record.attempt_id != attempt_id:
                return None
        if record and (record.project_id, record.spec_version, record.instance_id, record.order_id) == (
                order.project_id, order.spec_version, instance_id, order_id):
            return record
        return None

    for item in pm.store.list_help_exchanges(order.project_id):
        if item.spec_version != order.spec_version:
            continue
        # Older attempts persist their generated notes in rework_feedback. Rebuild
        # just the live inbox, leaving unrelated repair instructions untouched.
        if item.request.work_order_id == order.order_id:
            reply_note = _reply_note(item)
            order.rework_feedback = [n for n in order.rework_feedback if n != reply_note]
            if item.request.from_instance_id == order.instance_id and item.status == "replied" and item.answer:
                provider = sender(item.target_instance_id, item.answer_order_id or item.target_order_id,
                                  item.target_attempt_id)
                if (item.answer not in {_CHECK_SUBMITTED, _REPAIR_SUBMITTED}
                        and not _can_share_summary(order, provider)):
                    reject(pm, item, "当前工单权限不足以接收原答复，请由 PM 核对")
                    continue
                order.rework_feedback.insert(0, reply_note)
                item.consumed_by_attempt_id = order.attempt_id
                pm.store.save_help_exchange(item)
            continue
        if order.order_id not in {item.target_order_id, item.answer_order_id}:
            continue
        if (order.order_id == item.target_order_id and order.instance_id == f"{order.role_id}@{item.request.work_order_id}"
                and order.goal in {item.request.discovered_dependency, f"受控 release：{item.request.discovered_dependency}"}):
            # Earlier releases also stored the first question as the temporary
            # worker's permanent goal, bypassing any later inbox restriction.
            order.goal = support_goal(item, order.phase)
        previous = {_question(item), _question(item, include_text=False)}
        order.rework_feedback = [n for n in order.rework_feedback if n not in previous]
        if item.status == "blocked" or not _for_worker(item, order):
            continue
        needs_check = item.verification and (item.status == "replied" or item.snapshot_hash != order.base_snapshot)
        if item.status in {"replied", "resolved"} and not needs_check:
            continue
        source = sender(item.request.from_instance_id, item.request.work_order_id, item.source_attempt_id)
        order.rework_feedback.insert(0, _question(item, include_text=_can_share_question(source, order)))
        if item.target_attempt_id == order.attempt_id and item.status == "received":
            continue
        item.status, item.reason, item.target_attempt_id = "received", "", order.attempt_id
        item.answer, item.evidence_ids, item.snapshot_hash = "", [], ""
        item.consumed_by_attempt_id = ""
        pm.store.save_help_exchange(item)
        _event(pm, item, "received")


def _resolved(pm, item, **payload):
    item.status = "resolved"
    pm.store.save_help_exchange(item)
    _event(pm, item, "resolved", actor=item.request.from_instance_id,
           consumed_by_attempt_id=item.consumed_by_attempt_id, **payload)


def _covers_request(pm, spec, orders, item, checks, snapshot, *, refactor):
    """Use the same named verifier and per-criterion proof rules for replies and rechecks."""
    if not checks or not item.criteria_ids:
        return False
    criteria = {c.id: c for c in spec.acceptance_criteria}
    covered = False
    for cid in item.criteria_ids:
        criterion = criteria.get(cid)
        if not criterion:
            return False
        if item.verification and not any(o.order_id == item.target_order_id and cid in o.criteria_ids
                for o in verifier_orders(criterion, orders, pm.registry)):
            # One developer may own both QA and security criteria. Only the
            # designated subset belongs to this reply. PM still checks all items.
            continue
        covered = True
        rows = [e for e in verified_by(criterion, orders, pm.registry, checks) if cid in e.criteria_ids]
        fingerprint = m.criterion_fingerprint(criterion)
        if not rows or any(e.criterion_fingerprints.get(cid, fingerprint) != fingerprint or not evidence_passed(
                e, cid, snapshot, refactor=refactor) for e in rows):
            return False
    return covered


def _answer_evidence(order, delivery, item, evidence):
    return [e for e in evidence if not e.stale and set(item.criteria_ids).intersection(e.criteria_ids)
            and (e.project_id, e.spec_version, e.order_id, e.attempt_id, e.produced_by, e.role_id, e.snapshot_hash)
            == (order.project_id, order.spec_version, order.order_id, order.attempt_id, order.instance_id,
                order.role_id, delivery.result_snapshot)]


def _requester(pm, item):
    source = pm.store.get_work_order(item.request.work_order_id)
    if source and (source.project_id, source.spec_version, source.instance_id) == (
            item.project_id, item.spec_version, item.request.from_instance_id):
        return source
    return None


def _shared_read_scope(left, right):
    """Keep only rules guaranteed to be covered by both grants."""
    # Validate even when one side is unrestricted. In particular, a stale
    # 'public/../private' must not pass a directory-prefix comparison.
    try:
        for scope in (left, right):
            if scope is None:
                continue
            if not isinstance(scope, list):
                return []
            for rule in scope:
                if not isinstance(rule, str):
                    return []
                normalize_relative(rule, pattern=True)
    except PolicyViolationError:
        return []
    if left is None or right is None:
        return right if left is None else left

    def covered(rule, limits):
        if rule in limits:
            return True
        for limit in limits:
            root = limit.removesuffix("/**")
            if root in {".", "**"}:
                return True
            # Arbitrary glob intersections cannot be expressed by a single
            # path rule. Only infer containment under a literal directory.
            if root and not any(c in root for c in "*?[") and (rule == root or rule.startswith(root + "/")):
                return True
        return False

    return list(dict.fromkeys([r for r in left if covered(r, right)] + [r for r in right if covered(r, left)]))


def _covers(allowed, used):
    return allowed is None or used is not None and set(used).issubset(allowed)


def _can_share_question(source, target):
    """Gate the question on file visibility, without requiring the recipient to run commands."""
    if not source or (source.project_id, source.spec_version) != (target.project_id, target.spec_version):
        return False
    if not _covers(_shared_read_scope(source.read_scope, target.read_scope), source.read_scope):
        return False
    if "read_file" in target.allowed_tools:
        return True
    # Commands can inspect their copy of the workspace even for list-only roles.
    if "run_command" in source.allowed_tools and ("run_command" not in target.allowed_tools
            or not _covers(target.allowed_commands, source.allowed_commands)
            or not _covers(target.allowed_environments, source.allowed_environments)):
        return False
    return READ_ONLY_TOOLS.intersection(source.allowed_tools).issubset(target.allowed_tools)


def _can_share_summary(source, provider):
    if not source or not provider or (source.project_id, source.spec_version) != (provider.project_id, provider.spec_version):
        return False
    shared = _shared_read_scope(source.read_scope, provider.read_scope)
    if not _covers(shared, provider.read_scope) or not set(provider.allowed_tools).issubset(source.allowed_tools):
        return False
    if "run_command" in provider.allowed_tools and not _covers(source.allowed_commands, provider.allowed_commands):
        return False
    return (not {"run_command", "deploy_release"}.intersection(provider.allowed_tools)
            or _covers(source.allowed_environments, provider.allowed_environments))


def _fallback(pm, item, order, delivery, source, *, allow_summary):
    # Only host-generated status messages may cross a read boundary.
    if not source:
        return ""
    if item.verification and item.evidence_ids:
        return _CHECK_SUBMITTED
    if source.role_id == "qa" and not delivery.unresolved_issues and any(
            e.event_type == "help.reopened" and e.actor == "pm" and e.payload.get("order_id") == source.order_id
            and e.payload.get("request_id") == item.request.request_id and e.payload.get("target_order_id") == order.order_id
            and e.payload.get("source_attempt_id") == item.source_attempt_id
            and e.payload.get("target_rework_count") == order.rework_count for e in pm.store.list_events(item.project_id)):
        # A read-only QA can independently recheck the result without receiving
        # command output or the implementation team's full report.
        return _REPAIR_SUBMITTED
    if allow_summary:
        return delivery.summary
    return ""


def complete(pm, spec, order, delivery, evidence):
    """Bind each answer only to a question delivered *before* this worker's invocation."""
    items = pm.store.list_help_exchanges(order.project_id)
    incoming = [x for x in items if _for_worker(x, order) and x.status == "received"
                and x.target_attempt_id == order.attempt_id]
    blockers = [h for h in delivery.help_requests if h.blocks_current_order]
    downstream_only = (order.phase == m.Phase.EXECUTION and bool(blockers) and all(
        h.needed_capability == "independent_verification" for h in blockers))
    refactor = False
    orders = []
    if incoming and evidence:
        orders = pm._active_orders(order.project_id)
        authors = authors_for(pm.store, order.project_id) if hasattr(pm.runner, "model_bindings") else None
        evidence = review_evidence(evidence, spec, orders, [delivery],
                                   delivery.result_snapshot, authors)
        brief = pm.store.get_brief(order.project_id)
        refactor = bool(brief and brief.change_intent == m.ChangeIntent.REFACTOR)
    for item in incoming:
        request = item.request
        matches = [r for r in delivery.help_replies if (r.work_order_id, r.request_id) ==
                   (request.work_order_id, request.request_id)]
        reply = matches[0] if len(matches) == 1 else None
        item.snapshot_hash = delivery.result_snapshot
        checks = _answer_evidence(order, delivery, item, evidence)
        item.evidence_ids = [e.evidence_id for e in checks]
        source = _requester(pm, item)
        share = _can_share_summary(source, order)
        # A targeted reply is as capable of disclosing file or command output
        # as a general report. Never persist restricted text in the exchange.
        explicit = redact(reply.answer.strip()) if reply else ""
        item.answer = explicit if share else ""
        if not delivery.help_replies or (not share and reply and reply.resolved and not delivery.unresolved_issues
                                         and explicit.replace("[已隐藏]", "").strip()):
            fallback = _fallback(pm, item, order, delivery, source, allow_summary=share and len(incoming) == 1)
            item.answer = redact(fallback.strip())
        # An explicit answer to a different member is still valid when the
        # developer has handed the finished candidate to QA for verification.
        blocked = bool(blockers) and not (downstream_only and reply and not item.verification and not order.answer_for)
        if blocked and not order.answer_for:
            # The provider itself is waiting for another member or a PM-authorized repair.
            continue
        if (not item.answer.replace("[已隐藏]", "").strip() or (reply and not reply.resolved) or blocked
                or (not reply and delivery.unresolved_issues)):
            reason = item.answer if reply else ""
            if not share and reply:
                reason = "支援成员的权限超出本工单，请由 PM 核对答复"
            elif not reply and delivery.unresolved_issues:
                reason = ("、".join(delivery.unresolved_issues) if item.answer and share
                          else "支援成员仍有未决事项，请按原工单核对")
            reject(pm, item, reason or "未收到对应请求的明确答复")
            continue
        item.status, item.reason = "replied", ""
        pm.store.save_help_exchange(item)
        _event(pm, item, "replied", answer=item.answer, evidence_ids=item.evidence_ids, snapshot=item.snapshot_hash)
        if (item.verification and not delivery.unresolved_issues
                and _covers_request(pm, spec, orders, item, checks, item.snapshot_hash, refactor=refactor)):
            _resolved(pm, item)
    for item in items:
        if (not item.verification and item.request.work_order_id == order.order_id and item.status == "replied"
                and item.consumed_by_attempt_id == order.attempt_id and not delivery.unresolved_issues
                and not any(h.request_id == item.request.request_id for h in delivery.help_requests)):
            _resolved(pm, item)


def fail(pm, order, reason):
    """Preserve the failure in the inbox without claiming a reply was received."""
    for item in pm.store.list_help_exchanges(order.project_id):
        if _for_worker(item, order) and item.status in {"received", "routed"}:
            failed_attempt = (item.status == "received" and order.attempt_id
                              and item.target_attempt_id == order.attempt_id)
            reject(pm, item, reason if _can_share_summary(_requester(pm, item), order)
                   else "支援成员执行受阻，请由 PM 核对原工单",
                   failure_stage="execution" if failed_attempt else None)


def _answer_goal(item):
    return (f"只读答疑。仅回答 {item.request.work_order_id} 的求助 {item.request.request_id}，"
            "不得修改文件、执行命令或派发工单。")


def _matches_answer(answer, target, item, source):
    return (answer is not None and answer.order_id == item.answer_order_id
            and answer.answer_for == target.order_id == item.target_order_id
            and answer.project_id == target.project_id == source.project_id == item.project_id
            and answer.spec_version == target.spec_version == source.spec_version == item.spec_version
            and answer.instance_id == target.instance_id == item.target_instance_id
            and answer.role_id == target.role_id and answer.routing_tier == target.routing_tier
            and not answer.task_guidance and not answer.routing_reason
            and answer.read_scope == _shared_read_scope(source.read_scope, target.read_scope)
            and answer.phase == target.phase and target.phase != m.Phase.RELEASE and not answer.write_scope
            and answer.goal == _answer_goal(item) and answer.criteria_ids == item.criteria_ids
            and answer.allowed_commands == [] and answer.allowed_environments == [] and bool(answer.allowed_tools)
            and set(answer.allowed_tools) <= READ_ONLY_TOOLS.intersection(target.allowed_tools, source.allowed_tools))


def _answer_order(pm, spec, item, target):
    """Reuse a pending read-only reply task on restart. Never replay the original job."""
    source = _requester(pm, item)
    if not source:
        reject(pm, item, "找不到原求助成员，不能自动答疑")
        return None
    goal = _answer_goal(item)
    if not item.answer_order_id:
        # A process can stop after work.created but before the inbox link commits.
        saved = next((o for o in pm.store.list_work_orders(spec.project_id)
                      if o.answer_for == target.order_id and o.goal == goal), None)
        if saved:
            item.answer_order_id = saved.order_id
            pm.store.save_help_exchange(item)
    if item.answer_order_id:
        answer = pm.store.get_work_order(item.answer_order_id)
        if not _matches_answer(answer, target, item, source):
            reject(pm, item, "只读答疑单与接收成员或权限不匹配")
            return None
        if answer.status in _DONE or answer.status == m.WorkOrderStatus.BLOCKED:
            reject(pm, item, answer.blocked_reason or "答疑单已结束，未收到有效回复")
            return None
        return answer
    if target.phase == m.Phase.RELEASE:
        reject(pm, item, "发布工单已结束，不能通过求助重新执行发布")
        return None
    tools = [t for t in target.allowed_tools if t in READ_ONLY_TOOLS and t in source.allowed_tools]
    member = m.RoleAssignment(instance_id=target.instance_id, role_id=target.role_id, rationale=goal,
                              routing_tier=target.routing_tier,
                              read_only=True, read_scope=_shared_read_scope(source.read_scope, target.read_scope),
                              allowed_tools=tools, allowed_commands=[], allowed_environments=[])
    answer = pm._order(spec, member, goal, item.criteria_ids, target.phase, [],
                       read_only=True, temporary=True, answer_for=target.order_id)
    item.answer_order_id = answer.order_id
    if answer.status == m.WorkOrderStatus.BLOCKED:
        reject(pm, item, answer.blocked_reason)
        return None
    pm.store.save_help_exchange(item)
    return answer


def pending(pm, spec, orders):
    """Return blocked source IDs and at most one late, read-only answer task."""
    by_id = {o.order_id: o for o in orders}
    waiting = set()
    for item in pm.store.list_help_exchanges(spec.project_id):
        source = by_id.get(item.request.work_order_id)
        if (not source or source.instance_id != item.request.from_instance_id or item.spec_version != spec.version
                or item.status in {"replied", "resolved"}):
            continue
        target = by_id.get(item.target_order_id)
        blocking = item.request.blocks_current_order and not item.verification
        if (blocking and item.status == "blocked" and source.role_id == "docs"
                and source.status == m.WorkOrderStatus.REWORK):
            # PM can allow an independent documentation edit while explicitly
            # carrying the missing attestation. Do not ask its provider again.
            marker = next((e for e in reversed(pm.store.list_events(spec.project_id))
                           if e.actor == source.instance_id and e.event_type.startswith("work.")
                           and e.payload.get("order_id") == source.order_id), None)
            if marker and marker.event_type == "work.rework" and marker.payload.get("held_dependency") == item.request.model_dump():
                continue
        if blocking:
            waiting.add(source.order_id)
        if not target or item.target_instance_id != target.instance_id:
            if blocking and source.status in _WAITING:
                pm._block(source, item.reason or "找不到原求助接收者，不能自动恢复")
            continue
        if target.status not in _DONE:
            continue
        if item.verification and item.status != "blocked":
            # Answer-only orders cannot produce verification evidence. A writable
            # or already accepted verifier needs explicit reassignment by PM.
            reject(pm, item, "验证工单已结束且不可自动重验，请由 PM 重新安排验证")
            continue
        if item.status != "blocked":
            answer = _answer_order(pm, spec, item, target)
            if answer:
                return waiting, answer
        if blocking and source.status in _WAITING:
            pm._block(source, f"求助 {item.request.request_id} 未解决：{item.reason}")
    return waiting, None


def unanswered(store, orders):
    """A dependency edge alone cannot establish that blocking help was provided."""
    if not orders:
        return []
    active = {o.order_id for o in orders}
    return [item.request.request_id for item in store.list_help_exchanges(orders[0].project_id)
            if item.request.work_order_id in active and item.request.blocks_current_order
            and item.status != "resolved"]


def resumable_request(detail, source, active, start):
    """Only resume a *finished* attempt that explicitly yielded to a verified wait edge."""
    if (not start or not source.attempt_id or source.status != m.WorkOrderStatus.PENDING or source.blocked_reason
            or start.project_id != source.project_id or start.actor != source.instance_id
            or start.payload.get("attempt_id") != source.attempt_id
            or start.payload.get("version") != source.spec_version):
        return False
    grant = next((g for g in detail.grants if g.attempt_id == source.attempt_id), None)
    if (not grant or not grant.revoked_at or grant.reason != "pending"
            or grant.issued_snapshot != start.payload.get("snapshot")
            or any(getattr(source, k) != getattr(grant, k)
                   for k in m.TaskGrant.model_fields.keys() & m.WorkOrder.model_fields.keys())):
        return False
    delivery = next((d for d in reversed(detail.deliverables) if d.order_id == source.order_id), None)
    if (not delivery or delivery.attempt_id != source.attempt_id or delivery.spec_version != source.spec_version
            or delivery.instance_id != source.instance_id or delivery.role_id != source.role_id):
        return False
    events = [e for e in detail.events if e.seq > start.seq and e.payload.get("order_id") == source.order_id
              and e.actor == source.instance_id and e.project_id == source.project_id]
    last = next((e for e in reversed(events) if e.event_type.startswith("work.")), None)
    if (not last or last.event_type != "work.finished" or last.payload.get("attempt_id") != source.attempt_id
            or last.payload.get("snapshot") != delivery.result_snapshot or last.payload.get("status") != "pending"):
        return False
    blockers = [x for x in detail.help_exchanges if x.request.work_order_id == source.order_id
                and x.source_attempt_id == source.attempt_id and x.request.blocks_current_order and not x.verification]
    for item in blockers:
        target = active.get(item.target_order_id)
        if (item.status == "blocked" or not target or target.instance_id != item.target_instance_id or target.order_id not in source.dependencies
                or item.spec_version != source.spec_version or item.project_id != source.project_id
                or item.request.from_instance_id != source.instance_id
                or not any(item.request == redacted_request(req) for req in delivery.help_requests)
                or not any(e.event_type == "help.routed" and e.seq < last.seq and e.payload.get("blocking") is True
                           and e.payload.get("request_id") == item.request.request_id
                           and e.payload.get("target_order_id") == item.target_order_id
                           and e.payload.get("target_instance_id") == item.target_instance_id for e in events)):
            return False
        if item.answer_order_id:
            answer = next((a for a in detail.answer_orders if a.order_id == item.answer_order_id), None)
            if not _matches_answer(answer, target, item, source):
                return False
    return bool(blockers)
