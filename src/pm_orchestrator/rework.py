"""Bind PM repairs to their original orders and the reviewed candidate."""

from dataclasses import dataclass, field

from pm_orchestrator import models as m


READ_ONLY_TOOLS = frozenset({"list_files", "read_file", "search_files", "diff_file"})


@dataclass
class ReworkPlan:
    progress: dict[str, dict] = field(default_factory=dict)
    stalled: set[str] = field(default_factory=set)
    repairs: dict[str, list[str]] = field(default_factory=dict)
    rechecks: set[str] = field(default_factory=set)
    exhausted: dict[str, list[str]] = field(default_factory=dict)
    reverify: set[str] = field(default_factory=set)
    held_docs: dict[str, m.HelpRequest] = field(default_factory=dict)


def rework_limit_reason(changes: list[str], *, stalled=False) -> str:
    reason = "连续两次返工未改善验收结果，已暂停：" if stalled else "达到返工上限："
    return reason + " / ".join(changes)


def repair_progress(order, report, events):
    """Compare this order's criteria with its best reviewed result since dispatch.

    Persist the baseline on the dispatch event so retrying a review or resuming
    the process never consumes an extra attempt. A different diff alone is not progress.
    """
    relevant = [s for s in report.criteria_statuses if s.criterion_id in order.criteria_ids]
    verified = sum(s.status == "verified" for s in relevant)
    failed = sum(s.status == "failed" for s in relevant)
    previous = next((e.payload.get("progress") for e in reversed(events)
                     if e.event_type == "work.rework" and e.payload.get("order_id") == order.order_id
                     and e.project_id == order.project_id and e.actor == order.instance_id), None)
    if previous and (previous["snapshot"] == report.snapshot_hash or
                     (verified, -failed) <= (previous["verified"], -previous["failed"])):
        # Keep the best scores, but compare the next delivery to the latest
        # snapshot even when this one regressed.
        return {**previous, "snapshot": report.snapshot_hash, "streak": previous["streak"] + 1}
    return dict(verified=verified, failed=failed, snapshot=report.snapshot_hash, streak=0)


def _blocked_attempt(order, events):
    relevant = [e for e in events if e.project_id == order.project_id and e.actor == order.instance_id]
    start = next((e for e in reversed(relevant) if e.event_type == "work.started"
                  and e.payload.get("order_id") == order.order_id), None)
    if not start or start.payload.get("version") != order.spec_version:
        return []
    attempt = [e for e in relevant if e.seq > start.seq]
    blocks = [e for e in attempt if e.event_type == "work.blocked" and e.payload.get("order_id") == order.order_id]
    if not blocks or blocks[-1].payload.get("reason") != order.blocked_reason:
        return []
    if any(e.event_type == "approval.requested" or
           (e.event_type == "diff.audited" and e.payload.get("finding", {}).get("out_of_scope_files"))
           for e in attempt):
        return []
    return attempt


def _legacy_block(order, events, delivery):
    """Recognize old handoff failures, never a denied release or a scope violation."""
    attempt = _blocked_attempt(order, events)
    if not attempt:
        return False
    blocks = [e for e in attempt if e.event_type == "work.blocked" and e.payload.get("order_id") == order.order_id]
    requests = [e for e in attempt if e.event_type == "help.requested"]
    for block in blocks:
        reason = block.payload["reason"]
        if reason.startswith(("缺少角色 ", "循环支援请求：")):
            if not delivery or not any(e.seq < block.seq and e.payload.get("dependency")
                                       and e.payload["dependency"] in reason for e in requests):
                return False
        elif reason.startswith(f"{order.role_id} cannot use run_command during execution in "):
            if not any(e.event_type == "diff.audited" and e.payload.get("order_id") == order.order_id
                       for e in attempt):
                return False
        elif reason != "未授权的操作: run_command" or order.write_scope or order.role_id != "devops":
            return False
    return True


def _routed_wait(order, events, delivery, by_id):
    """Match each blocking request to its recorded provider and signed delivery."""
    if (order.status != m.WorkOrderStatus.BLOCKED or not delivery
            or delivery.order_id != order.order_id
            or (delivery.instance_id, delivery.role_id, delivery.spec_version) !=
               (order.instance_id, order.role_id, order.spec_version)):
        return {}
    attempt = _blocked_attempt(order, events)
    chain = [e for e in attempt if e.payload.get("order_id") == order.order_id
             and (e.event_type == "work.blocked" or e.payload.get("blocking") is True)]
    requests = [h for h in delivery.help_requests if h.blocks_current_order]
    # _support records the first blockage once, then routes the remaining requests.
    pair = ["help.requested", "help.routed"]
    if not requests or [e.event_type for e in chain] != (
            pair + ["help.unresolved", "work.blocked"] + pair * (len(requests) - 1)):
        return {}
    if (chain[2].payload.get("reason") != order.blocked_reason
            or order.blocked_reason != f"支援完成后依赖仍未解决：{requests[0].discovered_dependency}"):
        return {}
    routed = {}
    pairs = chain[:2] + chain[4:]
    for h, start, end in zip(requests, pairs[::2], pairs[1::2], strict=True):
        request, route = start.payload, end.payload
        provider = by_id.get(route.get("target_order_id"))
        if (not provider or provider.order_id not in order.dependencies or provider.role_id == "docs"
                or provider.phase != m.Phase.EXECUTION or route.get("verification") is not False
                or (provider.project_id, provider.spec_version, provider.instance_id, provider.role_id) !=
                   (order.project_id, order.spec_version, route.get("target_instance_id"), request.get("role"))
                or (h.request_id, h.work_order_id, h.from_instance_id, h.discovered_dependency) !=
                   (request.get("request_id"), order.order_id, order.instance_id, request.get("dependency"))
                or (h.suggested_role_id or "").strip() not in {"", provider.instance_id, provider.role_id}):
            return {}
        routed[provider.order_id] = h
    return routed


def _documentation_wait(order, events, delivery, by_id):
    return (order.role_id == "docs" and order.phase == m.Phase.EXECUTION
            and bool(_routed_wait(order, events, delivery, by_id)))


def _qa_failures(order, delivery, report, evidence):
    """Static findings can support ordinary repairs, never an extra attempt after a block."""
    if (order.role_id != "qa" or order.phase != m.Phase.VERIFICATION or order.write_scope
            or not order.allowed_tools or not READ_ONLY_TOOLS.issuperset(order.allowed_tools)
            or not delivery or delivery.result_snapshot != report.snapshot_hash
            or (order.project_id, order.spec_version) != (report.project_id, report.spec_version)):
        return set()
    return {e.evidence_id for e in evidence if not e.stale and not e.passed
            and ((e.check_kind == "command_verification" and e.commands)
                 or (report.verdict == m.AuditVerdict.CHANGES_REQUESTED and e.check_kind == "static_inspection"))
            and (e.project_id, e.spec_version, e.snapshot_hash, e.produced_by, e.role_id) ==
                (report.project_id, report.spec_version, report.snapshot_hash, order.instance_id, "qa")}


def _completed_qa_dependencies(orders, report, latest, evidence):
    """Bind a PM-directed return to a submitted QA finding, without a help request."""
    required = {}
    for qa in orders:
        delivery = latest.get(qa.order_id)
        if (qa.status != m.WorkOrderStatus.AWAITING_REVIEW or not delivery
                or (delivery.instance_id, delivery.role_id, delivery.spec_version) !=
                   (qa.instance_id, qa.role_id, qa.spec_version)
                or delivery.changed_files or any(h.blocks_current_order for h in delivery.help_requests)):
            continue
        failed = _qa_failures(qa, delivery, report, evidence)
        if not failed:
            continue
        for order in orders:
            if order.order_id not in qa.dependencies:
                continue
            linked = {eid for s in report.criteria_statuses if s.status == "failed"
                      and s.criterion_id in order.criteria_ids and s.criterion_id in qa.criteria_ids
                      for eid in s.evidence_ids if eid in failed}
            if linked and any(item.order_id == order.order_id for item in report.rework_instructions):
                required.setdefault(order.order_id, []).append(linked)
    return required


def qa_rework(orders, report, events, deliveries, evidence, selected):
    """Explicit recovery of a failed independent check. Never used by automatic dispatch."""
    if report.verdict != m.AuditVerdict.BLOCKED or report.code_accepted:
        return None
    by_id = {o.order_id: o for o in orders}
    latest = {d.order_id: d for d in deliveries}
    plan = ReworkPlan()
    required = {}
    held = {}
    for o in orders:
        if o.status in {m.WorkOrderStatus.AWAITING_REVIEW, m.WorkOrderStatus.ACCEPTED}:
            continue
        delivery = latest.get(o.order_id)
        providers = _routed_wait(o, events, delivery, by_id)
        if not providers:
            return None
        if o.role_id == "docs" and o.phase == m.Phase.EXECUTION and len(providers) == 1:
            held[o.order_id] = next(iter(providers.values()))
            continue
        failed = _qa_failures(o, delivery, report, evidence)
        if not failed:
            return None
        plan.reverify.add(o.order_id)
        for provider in providers:
            required.setdefault(provider, []).append(failed)
    if not required and not held:
        # QA can finish with a negative report and let PM name the owner.
        # Never infer owners for interrupted QA or a blocked dependency chain.
        required = _completed_qa_dependencies(orders, report, latest, evidence)
    if not required or selected != required.keys():
        return None
    for item in report.rework_instructions:
        order = by_id.get(item.order_id)
        if not order or (order.project_id, order.spec_version, order.instance_id) != (
                report.project_id, report.spec_version, item.instance_id):
            return None
        if item.order_id in held:
            if order.rework_count < order.max_reworks and order.write_scope:
                plan.held_docs[item.order_id] = held[item.order_id]
                plan.repairs[item.order_id] = [item.reason, *item.required_changes]
            continue
        if (item.order_id not in required or
                not all(ids.intersection(item.evidence_ids) for ids in required[item.order_id])):
            return None
        plan.exhausted.setdefault(item.order_id, []).extend([item.reason, *item.required_changes])
        if order.rework_count < order.max_reworks and repair_progress(order, report, events)["streak"] >= 2:
            plan.stalled.add(order.order_id)
    return plan if plan.exhausted.keys() == selected else None


def independent_checks(orders, done, events, deliveries):
    """Only a read-only inspection may proceed without the final documentation."""
    by_id = {o.order_id: o for o in orders}
    latest = {d.order_id: d for d in deliveries}
    waiting = {o.order_id for o in orders if done.issuperset(o.dependencies)
               and _documentation_wait(o, events, latest.get(o.order_id), by_id)}
    if not waiting:
        return []
    markers = {(e.payload.get("order_id"), e.actor): e.event_type for e in events
               if e.event_type in {"work.recheck", "work.rework", "work.started"}}
    return [o for o in orders if o.status == m.WorkOrderStatus.PENDING and not o.write_scope
            and o.allowed_tools and READ_ONLY_TOOLS.issuperset(o.allowed_tools)
            and (o.phase == m.Phase.VERIFICATION and o.role_id == "qa"
                 or o.phase == m.Phase.EXECUTION and markers.get((o.order_id, o.instance_id)) == "work.recheck")
            and set() < set(o.dependencies) - done <= waiting]


def plan_rework(orders, report, events, deliveries, evidence=(), *, extra_ids=frozenset()) -> ReworkPlan:
    plan = ReworkPlan()
    if report.verdict != m.AuditVerdict.CHANGES_REQUESTED or report.code_accepted:
        return plan
    latest = {d.order_id: d for d in deliveries}
    by_id = {o.order_id: o for o in orders}
    blocked, waiting = set(), set()
    qa_waits = {}
    for order in orders:
        if order.status != m.WorkOrderStatus.BLOCKED:
            continue
        # Keep the draft blocked. It is neither a repair target nor a recheck.
        if _documentation_wait(order, events, latest.get(order.order_id), by_id):
            waiting.add(order.order_id)
            continue
        if order.role_id == "qa":
            delivery = latest.get(order.order_id)
            providers = _routed_wait(order, events, delivery, by_id)
            failed = _qa_failures(order, delivery, report, evidence)
            if (not providers or not failed
                    or any(by_id[key].status != m.WorkOrderStatus.AWAITING_REVIEW for key in providers)):
                return ReworkPlan()
            qa_waits[order.order_id] = (set(providers), failed)
            continue
        if (order.phase != m.Phase.EXECUTION or order.rework_count >= order.max_reworks
                or not _legacy_block(order, events, latest.get(order.order_id))):
            return ReworkPlan()
        blocked.add(order.order_id)
    for item in report.rework_instructions:
        order = by_id.get(item.order_id)
        if (not order or (order.project_id, order.spec_version, order.instance_id) !=
                (report.project_id, report.spec_version, item.instance_id)
                or order.phase == m.Phase.RELEASE
                or (order.status != m.WorkOrderStatus.AWAITING_REVIEW
                    and item.order_id not in blocked and item.order_id not in waiting
                    and item.order_id not in qa_waits)):
            return ReworkPlan()
        if item.order_id in waiting:
            continue
        exhausted = order.rework_count >= order.max_reworks
        if not exhausted and order.write_scope and order.phase == m.Phase.EXECUTION:
            progress = repair_progress(order, report, events)
            plan.progress[item.order_id] = progress
            if progress["streak"] >= 2:
                plan.stalled.add(item.order_id)
        target = plan.exhausted if exhausted or item.order_id in plan.stalled else plan.repairs
        target.setdefault(item.order_id, []).extend([item.reason, *item.required_changes])
    # A paused dependency may only join the plan for an explicit grant.
    # pending_rework checks the grant before moving it into repairs.
    candidates = plan.repairs.keys() | (plan.exhausted.keys() & extra_ids)
    for qa_id, (providers, failed) in qa_waits.items():
        # QA cannot trigger an edit by itself. PM must return every dependency
        # to its owner on this candidate and cite the failed QA evidence.
        if not providers <= candidates or any(
                not failed.intersection(item.evidence_ids) for item in report.rework_instructions
                if item.order_id in providers or item.order_id == qa_id):
            return ReworkPlan()
        # An exhausted verifier stays blocked while the provider uses its own budget.
        qa = by_id[qa_id]
        if qa_id not in plan.repairs and qa.rework_count < qa.max_reworks:
            plan.reverify.add(qa_id)
    if candidates:
        # Recheck interrupted deliveries only. Open notes on completed work
        # are reviewed by QA, not a request to dispatch their authors again.
        plan.rechecks = blocked - candidates
    return plan


def restore_rechecked_order(order, events, brief, role, policy):
    """End the temporary read-only assignment when PM explicitly requests a new edit."""
    if order.phase != m.Phase.EXECUTION or order.write_scope or not brief:
        return
    history = [e for e in events if e.project_id == order.project_id and e.actor == order.instance_id
               and e.payload.get("order_id") == order.order_id]
    marker = next((e for e in reversed(history) if e.event_type in {"work.recheck", "work.rework"}), None)
    created = next((e for e in history if e.event_type == "work.created"), None)
    member = next((a for a in brief.selected_members if a.instance_id == order.instance_id), None)
    if (not marker or marker.event_type != "work.recheck" or not created or created.seq >= marker.seq
            or brief.project_id != order.project_id or not member or member.read_only
            or member.role_id != order.role_id or role.id != order.role_id
            or not READ_ONLY_TOOLS.issuperset(order.allowed_tools)):
        return
    # Older rechecks stored only the order ID. Require a previously audited
    # edit for those orders, and use only the member's explicit assignment.
    prior = marker.payload
    if "write_scope" not in prior and not any(
            e.event_type == "diff.audited" and e.seq < marker.seq and e.payload.get("changed_files")
            and not e.payload["finding"].get("out_of_scope_files") for e in history):
        return
    assigned = member.write_scope or (role.default_write_scope if "write_scope" in prior else [])
    scope = [path for path in prior.get("write_scope", assigned) if path in assigned]
    if not scope:
        return
    original = order.model_copy(update={"write_scope": scope, "allowed_tools": prior.get("allowed_tools", [])})
    tools = policy.resolve_effective_tools(role, order.phase, work_order=original)
    file_tools = READ_ONLY_TOOLS | {"edit_file", "write_file", "move_file", "delete_file"}
    if "allowed_tools" in prior:
        file_tools = file_tools.intersection(prior["allowed_tools"])
    else:
        # Old audits establish file edits, not permission to move or remove files.
        file_tools = file_tools.difference({"move_file", "delete_file"})
    if not {"edit_file", "write_file"}.intersection(tools, file_tools):
        return
    order.allowed_tools = [t for t in tools if t in file_tools]
    order.write_scope = scope
    # Only the extra ordering edges of the read-only pass are temporary.
    deps = set(prior.get("dependencies", created.payload["dependencies"]))
    deps.update(e.payload["target_order_id"] for e in history if e.event_type == "help.routed"
                and e.payload.get("blocking") and not e.payload.get("verification"))
    order.dependencies = [oid for oid in order.dependencies if oid in deps]
    order.rework_feedback.append("上次只读复核已结束。本轮按最新返工要求在原文件范围内修改，验证交独立 QA。")


def safe_dependencies(order, candidates, by_id):
    """Wait for related changes only if this cannot introduce a cycle."""
    dependencies = list(order.dependencies)
    for candidate in candidates:
        stack, seen = [candidate], set()
        while stack:
            oid = stack.pop()
            if oid == order.order_id:
                break
            if oid not in seen and oid in by_id:
                seen.add(oid)
                stack.extend(by_id[oid].dependencies)
        else:
            if candidate not in dependencies:
                dependencies.append(candidate)
    return dependencies
