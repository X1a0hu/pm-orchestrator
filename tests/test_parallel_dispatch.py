"""Exercise the actual staging and promotion paths without launching any agent."""

from threading import Barrier, Event

import pytest

from pm_orchestrator import models as m
from pm_orchestrator.cancellation import Stopped, stop_signal
from pm_orchestrator.concurrency import ConcurrencySettings
from pm_orchestrator.cross_review import observe_model
from pm_orchestrator.cli import DemoRunner
from pm_orchestrator.harness_rpc import HarnessRateLimit, HarnessTimeout, is_rate_limit
from pm_orchestrator.harnesses import CodexHarnessRunner
from pm_orchestrator.orchestrator import create_orchestrator


@pytest.fixture
def batch(tmp_path, monkeypatch):
    monkeypatch.setattr("pm_orchestrator.harnesses.codex_sandbox", lambda: True)
    pm = create_orchestrator(tmp_path, harness_config=m.ProjectHarnessConfig(default_backend="codex",
        default_model="fixture-writer", role_bindings={"qa": {"backend": "codex", "model": "fixture-reviewer"}}))
    snapshot = pm.workspace.compute_snapshot()
    pm.store.create_project("p", "build", snapshot)
    demo = DemoRunner("contract", pm.workspace, pm.policy)
    brief = demo.run_pm_intake(project_id="p", user_request="build", available_roles=[], workspace_files=[])
    spec = demo.run_pm_synthesize_spec(brief=brief, proposals=[])
    spec.status = m.SpecStatus.LOCKED
    pm.store.save_brief(brief)
    pm.store.save_spec(spec)
    pm.workspace.authorized_scope = ["frontend", "backend"]
    pm._create_orders(brief, spec, brief.selected_members)
    yield pm, spec
    pm.runner.close()


@pytest.mark.parametrize("timeout", [False, True])
def test_staging_is_concurrent_but_promotion_and_qa_are_ordered(batch, monkeypatch, tmp_path, timeout):
    pm, spec = batch
    stage_ready = Barrier(2, timeout=5)
    frontend_saved = Event()
    cancel = Event()
    calls = []
    save = pm.store.save_deliverable

    def record_delivery(pid, delivery):
        save(pid, delivery)
        if delivery.instance_id == "frontend":
            frontend_saved.set()

    def invoke(self, root, messages, schema, writable):
        assert stop_signal.get() is cancel
        observe_model(f"runtime-{self.actor}")
        calls.append(self.actor)
        if self.actor == "qa":
            assert all((root / part / "new.txt").exists() for part in ("backend", "frontend"))
        else:
            assert writable and root != tmp_path
            (root / self.actor).mkdir()
            (root / self.actor / "new.txt").write_text("ready")
            stage_ready.wait()
            assert not (root / ("frontend" if self.actor == "backend" else "backend")).exists()
            if self.actor == "backend":
                # A later order must be able to finish before this one.
                assert frontend_saved.wait(5)
                if timeout:
                    raise HarnessTimeout("codex", "idle", True)
        return schema(summary="done", criteria_claimed=["AC1"])

    monkeypatch.setattr(CodexHarnessRunner, "_invoke", invoke)
    monkeypatch.setattr(pm.store, "save_deliverable", record_delivery)
    token = stop_signal.set(cancel)
    try:
        with pm.workspace.lock:
            orders = pm._dispatch_ready(spec)
    finally:
        stop_signal.reset(token)
    assert (tmp_path / "frontend/new.txt").read_text() == "ready"
    assert (tmp_path / "backend/new.txt").exists() is not timeout
    assert sorted(calls[:2]) == ["backend", "frontend"]
    assert calls[2:] == ([] if timeout else ["qa"])
    assert pm.get_status("p").current_snapshot == pm.workspace.compute_snapshot()
    by_actor = {o.instance_id: o.status.value for o in orders}
    assert by_actor["frontend"] == "awaiting_review"
    assert by_actor["backend"] == ("blocked" if timeout else "awaiting_review")
    assert by_actor["qa"] == ("pending" if timeout else "awaiting_review")
    failed = [e for e in pm.store.list_events("p") if e.event_type == "work.blocked"]
    assert [e.payload["transient"] for e in failed] == ([True] if timeout else [])
    for d in pm.store.list_deliverables("p"):
        assert d.model_identity.model == f"runtime-{d.instance_id}"
        if d.role_id == "implementer":
            assert d.changed_files == [f"{d.instance_id}/new.txt"]


def test_parallelism_limit_scope_conflicts_and_serial_fallback(batch):
    pm, _ = batch
    first, second, verifier = pm._active_orders("p")
    assert pm._parallel_batch([first, second, verifier]) == [first, second]
    for path in ["backend/subfolder", "Backend", "**/result", "."]:
        second.write_scope = [path]
        assert pm._parallel_batch([first, second]) == [first]
    many = [first.model_copy(update={"write_scope": [str(n)]}) for n in range(8)]
    assert len(pm._parallel_batch(many)) == 5  # Six Codex slots including one for PM.
    pm.runner.concurrency.rate_limited("codex")
    assert len(pm._parallel_batch(many)) == 2
    pm.runner.concurrency.update(ConcurrencySettings(global_limit=9, codex=9, adaptive=False))
    assert len(pm._parallel_batch(many)) == 8
    pm.runner.harness_config.default_backend = m.HarnessBackend.CUSTOM_API
    assert not pm._parallel_batch(many)  # Host-side tools must stay on the coordinator.


def test_refill_does_not_wait_for_slowest_order(batch, monkeypatch):
    pm, spec = batch
    pm.runner.concurrency.update(ConcurrencySettings(global_limit=3, adaptive=False))
    extra = m.RoleAssignment(instance_id="third", role_id="implementer", rationale="extra",
                             write_scope=["extra"])
    pm._order(spec, extra, "extra", ["AC1"], m.Phase.EXECUTION, [])
    third_started = Event()

    def invoke(self, root, messages, schema, writable):
        if self.actor == "backend":
            assert third_started.wait(5)
        elif self.actor == "third":
            third_started.set()
        return schema(summary="done", criteria_claimed=["AC1"])

    monkeypatch.setattr(CodexHarnessRunner, "_invoke", invoke)
    with pm.workspace.lock:
        pm._dispatch_ready(spec)
    assert third_started.is_set()


def test_codex_rate_limit_applies_to_the_shared_queue_only_once(batch, monkeypatch):
    pm, _ = batch
    runner = pm.runner._runner("p")
    assert is_rate_limit({"httpStatusCode": 429})
    assert not is_rate_limit({"code": 1429})

    def limited(*args):
        assert pm.runner.concurrency.status()["active"]["codex"] == 1
        raise HarnessRateLimit()

    monkeypatch.setattr(runner, "_run_turn", limited)
    with pytest.raises(HarnessRateLimit):
        runner._invoke(pm.workspace.root_path, [], m.SpecReview, False)
    status = pm.runner.concurrency.status()
    assert status["active"]["total"] == 0
    assert status["effective"]["codex"] == 3
    assert status["effective"]["antigravity"] == 2


@pytest.mark.parametrize("failure", [HarnessRateLimit, Stopped])
def test_host_side_interruption_is_never_a_discarded_attempt(batch, monkeypatch, failure):
    pm, spec = batch
    order = pm._active_orders("p")[0]

    def interrupt(**kwargs):
        raise failure()

    monkeypatch.setattr(pm.runner, "run_member_execution", interrupt)
    if failure is Stopped:
        with pytest.raises(Stopped):
            pm._execute(spec, order)
    else:
        assert pm._execute(spec, order) is None
    assert order.status == m.WorkOrderStatus.BLOCKED
    event = pm.store.list_events("p")[-1]
    assert event.event_type == "work.blocked" and event.payload["reason"]
    assert event.payload["transient"] is False


def test_confirmed_mvp_skips_proposals_but_checks_required_signatures(batch, monkeypatch):
    pm, spec = batch
    brief = pm.store.get_brief("p")
    barrier = Barrier(3, timeout=5)

    def synthesize(**kwargs):
        assert kwargs["proposals"] == []
        return spec.model_copy(deep=True, update={"version": kwargs["version"]})

    def invoke(self, root, messages, schema, writable):
        assert schema is m.SpecReview and not writable
        barrier.wait()
        return schema(reviewer_instance_id=self.actor, role_id="qa" if self.actor == "qa" else "implementer",
                      spec_version=2, round_number=1, clause_feedbacks=[
                          m.ClauseFeedback(clause_id="S1", decision="approve", basis_or_conflict="OK")])

    monkeypatch.setattr(pm.runner, "run_pm_synthesize_spec", synthesize)
    monkeypatch.setattr(CodexHarnessRunner, "_invoke", invoke)
    with pm.workspace.lock:
        locked = pm._negotiate(brief, brief.selected_members, prior=spec, confirmed=True)
    assert locked.status == m.SpecStatus.LOCKED
    assert len(pm.store.list_spec_reviews("p", 2)) == 3
