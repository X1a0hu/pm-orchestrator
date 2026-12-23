"""Bind reviewer selection and model provenance to the coordinator's actual writes."""

from __future__ import annotations

import hashlib
import re
import unicodedata
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field

from pm_orchestrator import models as m
from pm_orchestrator.interfaces import OrchestratorError
from pm_orchestrator.rework import READ_ONLY_TOOLS
from pm_orchestrator.verification import command_result, latest_checks, verified_by
from pm_orchestrator.workspace import foreign_owned, in_scope


class ReviewBlocked(OrchestratorError):
    """There is no independent reviewer for this candidate."""


def _safe_model(value: object) -> str:
    # Transport metadata is not part of the model's structured response. Never
    # persist arbitrary provider error text, URLs, tokens or tool output here.
    if not isinstance(value, str):
        return ""
    name = value.strip()
    if (not re.fullmatch(r"[\w.+@:/() -]{1,256}", name) or "://" in name
            or re.search(r"(?:^|[/ :])(?:sk-|bearer |api[_-]?key)", name, re.I)):
        return ""
    return name


def model_key(name: str) -> str:
    """Compare model IDs across providers, release dates and effort selectors."""
    name = unicodedata.normalize("NFKC", _safe_model(name)).casefold().strip()
    name = re.sub(r"^(?:openai|anthropic|google|codex|antigravity|custom_api)[: ]+", "", name.rsplit("/", 1)[-1])
    name = name.split(":", 1)[0].split("@", 1)[0].strip()
    # Short month/day stamps belong to preview labels. Applying that rule to
    # arbitrary numbers would collapse distinct model versions such as 4-6.
    preview = r"preview(?:-(?:0[1-9]|1[0-2])-?(?:0[1-9]|[12]\d|3[01]))?"
    qualifier = rf"latest|{preview}|thinking|x?high|medium|low|minimal|ultra|max|fast|20\d\d-?\d\d-?\d\d"
    name = re.sub(rf"(?:[._ -]+(?:{qualifier})| *\((?:{qualifier})\))+$", "", name)
    key = re.sub(r"[\W_]", "", name)
    if key in {"auto", "default", "unknown", "unspecified", "router", "latest", "none", "null"}:
        return ""
    # Common catalog display-name aliases use a different word order.
    key = re.sub(r"^claude(\d+)(opus|sonnet|haiku)$", r"claude\2\1", key)
    return {"geminineon": "gemini4neon"}.get(key, key)


def identity_keys(identity: m.ModelIdentity | None) -> set[str]:
    if identity is None or identity.source == "unknown" or not model_key(identity.model):
        return set()
    return {model_key(x) for x in (identity.model, identity.requested_model, *identity.observed_models)} - {""}


@dataclass
class Authors:
    """All contributing models, including earlier attempts and interrupted writes."""

    names: list[str] = field(default_factory=list)
    keys: set[str] = field(default_factory=set)
    unknown: bool = False
    contributions: list[tuple[str, list[str], m.ModelIdentity]] = field(default_factory=list)

    def include(self, identity: m.ModelIdentity | None, order_id="", paths=None) -> None:
        keys = identity_keys(identity)
        if not keys:
            self.unknown = True
            return
        self.keys.update(keys)
        self.contributions.append((order_id, paths or [], identity))
        for name in identity.observed_models or [identity.model]:
            if name not in self.names:
                self.names.append(name)

    def independent(self, identity: m.ModelIdentity | None) -> bool:
        keys = identity_keys(identity)
        return bool(keys and not self.unknown and keys.isdisjoint(self.keys))

    def for_reviewer(self, reviewer: m.WorkOrder, orders: list[m.WorkOrder]) -> Authors:
        """Narrow only a disjoint, explicitly assigned, strictly read-only QA check."""
        if (self.unknown or reviewer.role_id != "qa" or not reviewer.read_scope or reviewer.write_scope
                or not set(reviewer.allowed_tools) <= READ_ONLY_TOOLS or not reviewer.criteria_ids):
            return self
        assigned = set(reviewer.criteria_ids)
        if not any(o.role_id == "qa" and o.phase == m.Phase.VERIFICATION and not o.answer_for
                   and o.criteria_ids and assigned.isdisjoint(o.criteria_ids) for o in orders):
            return self
        active = {o.order_id: o for o in orders if o.phase == m.Phase.EXECUTION and o.criteria_ids}
        scoped, covered = Authors(), set()
        for oid, paths, identity in self.contributions:
            # Unknown owners, earlier unsatisfied batches and partially visible
            # contributions demand a reviewer independent of the whole batch.
            if oid not in active or not paths:
                return self
            related = assigned.intersection(active[oid].criteria_ids)
            try:
                visible = [in_scope(path, reviewer.read_scope) for path in paths]
            except OrchestratorError:
                return self
            if related and not all(visible):
                return self
            if any(visible):
                covered.update(related)
                scoped.include(identity, oid, paths)
        return scoped if covered == assigned else self


def verification_criteria(member, members, spec: m.UnifiedSpec, ids: list[str]) -> list[str]:
    """Split work only if all checks explicitly designate one of the QA instances."""
    if member.role_id != "qa" or not member.read_only or not member.read_scope:
        return ids
    targets = {c.id: c.verifiable_by.strip().casefold() for c in spec.acceptance_criteria if c.id in ids}
    named = {a.instance_id.casefold() for a in members if a.role_id == "qa" and a.read_only and a.read_scope}
    if (len(set(targets.values())) < 2 or "qa" in targets.values() or not set(targets.values()) <= named
            or targets.keys() != set(ids)):
        return ids
    return [cid for cid in ids if targets[cid] == member.instance_id.casefold()] or ids


def authors_for(store, pid: str) -> Authors:
    """A fresh plan cannot erase authorship of unaccepted edits on disk."""
    events = store.list_events(pid)
    completed = next((e.seq for e in reversed(events) if e.event_type == "project.completed"
                      and not e.payload.get("lightweight")), 0)
    rows = store.list_deliverables(pid)
    models = {(d.order_id, d.attempt_id): d.model_identity for d in rows}
    audited = set()
    authors = Authors()
    for event in events:
        if event.seq <= completed:
            continue
        data = event.payload
        key = data.get("order_id"), data.get("attempt_id", "")
        if event.event_type in {"model.bound", "model.observed"}:
            try:
                models[key] = m.ModelIdentity.model_validate(data.get("model_identity"))
            except ValueError:
                models[key] = None
        elif event.event_type == "diff.audited":
            audited.add(key)
            if paths := data.get("attempt_files", data.get("changed_files")):
                authors.include(models.get(key), key[0], paths)
    # Old stores may not have per-attempt audits. Unattributed writes cannot
    # safely be credited to a new model selected in the settings screen.
    _, active = store.get_project_view(pid).current_batch(events)
    current = {o.order_id for o in active}
    for delivery in rows:
        key = delivery.order_id, delivery.attempt_id
        if delivery.order_id in current and key not in audited and delivery.changed_files:
            authors.include(delivery.model_identity, delivery.order_id, delivery.changed_files)
    return authors


@dataclass
class ReviewSession:
    binding: m.RoleHarnessBinding | None = None
    authors: Authors | None = None
    observed: list[str] = field(default_factory=list)
    unresolved: bool = False
    alternate: bool = False

    @property
    def identity(self) -> m.ModelIdentity | None:
        if self.binding is None:
            return None
        requested = _safe_model(self.binding.model)
        actual = self.observed[-1] if self.observed else requested
        source = "runtime" if self.observed else "binding"
        if self.unresolved or not model_key(actual):
            source = "unknown"
        return m.ModelIdentity(backend=self.binding.backend, requested_model=requested,
                               model=actual, observed_models=self.observed, source=source)

    def check(self) -> None:
        if self.authors is not None and not self.authors.independent(self.identity):
            raise ReviewBlocked("实际审查模型与作者重合或身份无法确认，已停止本轮复核。请绑定其他独立模型后重试。")

    def stamp(self, delivery: m.Deliverable, evidence: list[m.VerificationEvidence]) -> None:
        self.check()
        delivery.model_identity = self.identity
        for item in evidence:
            item.model_identity = delivery.model_identity

    @contextmanager
    def active(self):
        token = _active.set(self)
        try:
            yield self
        finally:
            _active.reset(token)


_active: ContextVar[ReviewSession | None] = ContextVar("active_model_call", default=None)


def current_binding() -> m.RoleHarnessBinding | None:
    session = _active.get()
    return session.binding if session else None


def using_alternate_reviewer() -> bool:
    session = _active.get()
    return bool(session and session.alternate)


def observe_model(model: object) -> None:
    """Only trusted transport callbacks call this, never parsed agent reports."""
    session = _active.get()
    if session is None or session.binding is None or model is None or model == "":
        return
    name = _safe_model(model)
    if not model_key(name):
        session.unresolved = True
    elif not session.observed or session.observed[-1] != name:
        if name in session.observed:
            session.observed.remove(name)
        session.observed.append(name)
    session.check()


def adopt_stage(stage: ReviewSession) -> None:
    """The coordinator finalizes the *worker's* actual binding after a parallel turn."""
    session = _active.get()
    if session is not None:
        session.binding = stage.binding
        session.observed = stage.observed.copy()
        session.unresolved = stage.unresolved
        session.check()


def review_candidates(config: m.ProjectHarnessConfig, reviewers: list[m.RoleAssignment] | list[m.WorkOrder],
                      primary: m.RoleHarnessBinding | None = None) -> list[m.RoleHarnessBinding]:
    """Shared preview and runtime order. Only designated reviewers may receive the diff."""
    primary = primary or config.role_bindings.get("review") or config.resolve("pm")
    alternates = ["review", *(o.role_id for o in reviewers), "pm", *(o.instance_id for o in reviewers)]
    return [primary, *(config.role_bindings[key] for key in alternates if key in config.role_bindings),
            config.default_binding()]


def preview_has_reviewer(config: m.ProjectHarnessConfig, preview: m.DispatchPreview) -> bool:
    """Forecast from proposed writes. The actual gate still checks all observed authors."""
    members = preview.proposal.selected_members
    by_actor = {r.instance_id: model_key(r.binding.model or "") for r in preview.routes}
    authors = {by_actor.get(a.instance_id, "") for a in members if a.write_scope and not a.read_only}
    reviewers = [a for a in members if a.role_id == "qa"]
    candidates = {model_key(b.model or "") for b in review_candidates(config, reviewers)}
    return "" not in authors and bool(candidates - authors - {""})


def reviewer_session(runner, authors: Authors | None, orders, member=None, *, attachment=False) -> ReviewSession:
    if authors is None:
        # Deterministic host integrations (e.g. the offline demo) have no LLM.
        return ReviewSession()
    if authors.unknown:
        raise ReviewBlocked("部分改动缺少原始作者模型记录，无法证明复核独立性。请人工核对该版本。")
    if member and not (attachment or getattr(runner, "_review_attachment", None)):
        authors = authors.for_reviewer(member, orders)
    # Admission sees the validated bundle before it is pinned to a runner.
    # Apply the same restricted catalog as the actual attachment review.
    options = {"attachment": True} if attachment else {}
    for index, binding in enumerate(runner.model_bindings(member, orders, **options)):
        key = model_key(binding.model)
        if key and key not in authors.keys:
            return ReviewSession(binding=binding, authors=authors, alternate=index > 0)
    writer = "、".join(authors.names) or "未知"
    who = member.instance_id if member else "PM 终审"
    raise ReviewBlocked(f"{who} 缺少独立模型。请为 QA 或 PM 绑定与作者（{writer}）不同的明确模型后重试。")


@contextmanager
def execution_review(runner, store, order):
    if not hasattr(runner, "model_bindings"):
        yield ReviewSession()
        return
    pid = order.project_id

    def record(kind, **metadata):
        store.append_event(m.ProjectEvent(project_id=pid, event_type=kind, actor=order.instance_id,
            payload=dict(order_id=order.order_id, attempt_id=order.attempt_id, **metadata)))

    try:
        if order.phase == m.Phase.VERIFICATION and not order.answer_for:
            authors = authors_for(store, pid)
            _, batch = store.get_project_view(pid).current_batch(store.list_events(pid))
            session = reviewer_session(runner, authors, batch, order)
        else:
            session = ReviewSession(binding=next(iter(runner.model_bindings(order))))
        initial = session.identity
        record("model.bound", model_identity=initial.model_dump(mode="json"))
        try:
            with session.active():
                yield session
        finally:
            if session.identity != initial:
                record("model.observed", model_identity=session.identity.model_dump(mode="json"))
    except ReviewBlocked as exc:
        record("review.model_blocked", reason=str(exc), snapshot=order.base_snapshot)
        raise


def blocked_reviewers(events, orders):
    failures = {(e.payload.get("order_id"), e.payload.get("attempt_id")): e.payload.get("reason")
                for e in events if e.event_type == "review.model_blocked"}
    return [o for o in orders if o.phase == m.Phase.VERIFICATION and not o.answer_for
            and o.status == m.WorkOrderStatus.BLOCKED
            and failures.get((o.order_id, o.attempt_id)) == o.blocked_reason]


def spec_digest(spec: m.UnifiedSpec) -> str:
    return hashlib.sha256(spec.model_dump_json().encode()).hexdigest()


def verified_audit(detail, batch, order, delivery, *, status=m.WorkOrderStatus.AWAITING_REVIEW):
    """Reconcile the persisted lease and the host's ordered attempt receipts."""
    grants = [g for g in detail.grants if g.attempt_id == order.attempt_id]
    if (order.status != status or len(grants) != 1 or not grants[0].revoked_at or grants[0].reason != status
            or any(getattr(grants[0], k) != getattr(order, k)
                   for k in m.TaskGrant.model_fields.keys() & m.WorkOrder.model_fields.keys())):
        return None
    events = [e for e in detail.events if e.seq > batch.seq and e.payload.get("order_id") == order.order_id
              and e.payload.get("attempt_id") == order.attempt_id and e.event_type in {
                  "work.started", "model.bound", "model.observed", "diff.audited", "work.finished"}]
    expected = ["work.started", "model.bound", "diff.audited", "work.finished"]
    identity = delivery.model_identity
    if not identity_keys(identity):
        return None
    if identity.source == "runtime":
        expected.insert(2, "model.observed")
    if ([e.event_type for e in events] != expected
            or any((e.project_id, e.actor) != (order.project_id, order.instance_id) for e in events)):
        return None
    start, bound, *_, audit, finish = events
    source = "binding" if model_key(identity.requested_model) else "unknown"
    initial = identity.model_copy(update=dict(source=source, model=identity.requested_model, observed_models=[]))
    if (start.payload.get("snapshot") != grants[0].issued_snapshot or start.payload.get("version") != order.spec_version
            or bound.payload.get("model_identity") != initial.model_dump(mode="json")
            or events[-3].payload.get("model_identity") != identity.model_dump(mode="json")
            or finish.payload.get("snapshot") != delivery.result_snapshot
            or finish.payload.get("status") != status
            or audit.payload.get("first_base_snapshot") != delivery.base_snapshot
            or audit.payload.get("changed_files") != delivery.changed_files
            or not isinstance(audit.payload.get("attempt_files"), list)
            or any(p not in delivery.changed_files for p in audit.payload["attempt_files"])):
        return None
    try:
        finding = m.DiffRoutingFinding.model_validate(audit.payload.get("finding"))
        plan = detail.workflow.plan
        if (finding.out_of_scope_files or finding.touched_shared_files
                or any(not in_scope(p, order.write_scope) or plan and not in_scope(p, plan.write_scope)
                       or order.read_scope is not None and not in_scope(p, order.read_scope)
                       or foreign_owned(p, detail.specs[-1].shared_file_owners, order.instance_id)
                       for p in delivery.changed_files)):
            return None
    except (ValueError, OrchestratorError):
        return None
    return audit


def written_reviewers(detail: m.ProjectDetailResponse, snapshot: str, *, registry=None) -> dict[str, int]:
    """Only a successful but self-authored check can open a read-only checkpoint.

    Return order IDs together with their exact audit sequence. Never promote the
    original QA pass or use a new model to clear an old failure on this version.
    """
    view = detail.view
    batch, orders = view.current_batch(detail.events)
    if (not batch or not detail.brief or not detail.specs or not orders or view.pending_approvals
            or detail.brief.change_intent == m.ChangeIntent.REFACTOR or snapshot != view.current_snapshot):
        return {}
    spec = detail.specs[-1]
    ids = {o.order_id for o in orders}
    if (spec.project_id != view.project_id or spec.status != m.SpecStatus.LOCKED
            or spec.version != view.current_spec_version or spec.user_decisions_needed
            or any(a.work_order_id in ids for a in [*detail.approval_requests, *detail.external_operations])
            or any(h.request.work_order_id in ids and h.request.blocks_current_order and h.status != "resolved"
                   for h in detail.help_exchanges)):
        return {}
    fresh = [e for e in detail.evidence if e.order_id in ids and not e.stale and e.snapshot_hash == snapshot]
    # Use an empty author list here solely to classify the rejected self-check.
    # Acceptance still requires independent evidence from the new attempt.
    checked = review_evidence(fresh, spec, orders, detail.deliverables, snapshot, Authors())
    if (len(checked) != len(fresh) or any(not e.passed or e.inconclusive or
            (e.check_kind == "static_inspection" and e.commands) or
            (e.check_kind == "command_verification" and any(command_result(e.commands, snapshot, cid) != "verified"
                                                            for cid in e.criteria_ids)) for e in checked)):
        return {}
    if registry and any(c.mandatory and not verified_by(c, orders, registry,
                        [e for e in checked if c.id in e.criteria_ids]) for c in spec.acceptance_criteria):
        return {}
    candidates = {}
    for order in orders:
        current = [d for d in detail.deliverables if d.order_id == order.order_id and d.attempt_id == order.attempt_id]
        if (len(current) != 1 or not order.attempt_id or order.status != m.WorkOrderStatus.AWAITING_REVIEW
                or order.phase not in {m.Phase.EXECUTION, m.Phase.VERIFICATION} or order.blocked_reason
                or order.spec_version != spec.version or order.project_id != spec.project_id):
            return {}
        d = current[0]
        if ((d.instance_id, d.role_id, d.spec_version) != (order.instance_id, order.role_id, spec.version)
                or d.unresolved_issues or any(h.blocks_current_order for h in d.help_requests)
                or command_result(d.self_check_commands, d.result_snapshot) == "failed"):
            return {}
        audit = verified_audit(detail, batch, order, d)
        if not audit:
            return {}
        if order.phase != m.Phase.VERIFICATION or not audit.payload["attempt_files"]:
            continue
        if (order.role_id != "qa" or order.answer_for or d.result_snapshot != snapshot
                or order.base_snapshot == snapshot or not order.criteria_ids
                or not (READ_ONLY_TOOLS - {"list_files"}).intersection(order.allowed_tools)
                or not {"write_file", "edit_file"}.intersection(order.allowed_tools)
                or not any(e.order_id == order.order_id and set(e.criteria_ids) == set(order.criteria_ids)
                           for e in checked)):
            return {}
        candidates[order.order_id] = audit.seq
    return candidates


def review_evidence(items, spec, orders, deliveries, snapshot: str, authors: Authors | None):
    """Keep prior negative findings, but only count a current signed pass."""
    active = {o.order_id: o for o in orders if not o.answer_for}
    attempts = {(d.order_id, d.attempt_id): d for d in deliveries}
    fingerprints = {c.id: m.criterion_fingerprint(c) for c in spec.acceptance_criteria}
    result = []
    for item in items:
        if (item.stale or item.project_id != spec.project_id or item.snapshot_hash != snapshot
                or item.artifact_version != snapshot or item.spec_version not in (0, spec.version)):
            continue
        order = active.get(item.order_id)
        if not item.order_id and not item.attempt_id and authors is None:
            # Legacy deterministic integrations may have no attempt IDs. Keep
            # their negative findings; passing checks still need a unique actor.
            matches = [o for o in active.values() if (o.instance_id, o.role_id) == (item.produced_by, item.role_id)
                       and not o.attempt_id]
            if len(matches) == 1:
                order = matches[0]
            elif not item.passed:
                result.append(item)
                continue
        if (not order or (order.instance_id, order.role_id, order.spec_version) !=
                (item.produced_by, item.role_id, spec.version) or not set(item.criteria_ids) <= set(order.criteria_ids)):
            continue
        if item.passed and order.attempt_id != item.attempt_id:
            continue
        delivery = attempts.get((order.order_id, item.attempt_id))
        if item.attempt_id or authors is not None:
            if (not delivery or (delivery.instance_id, delivery.role_id, delivery.spec_version, delivery.result_snapshot) !=
                    (order.instance_id, order.role_id, spec.version, snapshot)
                    or (item.passed and not set(item.criteria_ids) <= set(delivery.criteria_claimed))):
                continue
        if authors is not None and (
                not item.attempt_id or item.spec_version != spec.version or item.model_identity != delivery.model_identity
                or (item.passed and (order.phase != m.Phase.VERIFICATION
                    or not authors.for_reviewer(order, orders).independent(item.model_identity)))
                or item.commands != delivery.self_check_commands
                or any(c.attempt_id != item.attempt_id for c in item.commands)
                or (item.passed and any(c.snapshot_hash != snapshot or not c.sandboxed
                    for cid in item.criteria_ids for c in latest_checks(item.commands, cid) if c.exit_code == 0))
                or any(not fingerprints.get(cid) or item.criterion_fingerprints.get(cid) != fingerprints[cid]
                       for cid in item.criteria_ids)):
            continue
        result.append(item)
    return result
