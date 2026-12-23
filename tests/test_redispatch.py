"""Exercise an old read-only dispatch through the authenticated session action contract."""

import json
import os
import shutil
import sys
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest
import test_sandbox_dispatch
from fastapi.testclient import TestClient
from test_sandbox_dispatch import FILES, SCRIPTS, TESTS, WITH_QA, proposal
from test_sandbox_dispatch import sandbox as sandbox  # noqa: PLC0414

from pm_orchestrator import (
    conversation,
    cross_review,
    harnesses,
    recovery,
    redispatch,
    server,
    spec_review,
)
from pm_orchestrator import models as m
from pm_orchestrator.features import FeatureSettings
from pm_orchestrator.registry import RoleRegistry
from pm_orchestrator.verification_resume import verification_cursor

URL = "/api/projects/p"


def configured(reviewer="reader"):
    return m.ProjectHarnessConfig(
        default_backend="codex",
        default_model="writer",
        role_bindings={"review": {"backend": "codex", "model": reviewer}},
    )


@pytest.fixture
def old(request, monkeypatch):
    # Include the extra path before the fixture captures its first snapshot and confirmation.
    if extra := getattr(request, "param", None):
        monkeypatch.setattr(test_sandbox_dispatch, "FILES", [*FILES, extra])
    pm, plan = request.getfixturevalue("sandbox")
    original = proposal()
    original.change_intent = m.ChangeIntent.REFACTOR
    original.risk_signals = [m.RiskCategory.UI_CHANGE, m.RiskCategory.CORE_FLOW]

    def legacy(self, root, messages, schema, writable):
        assert not writable and self.actor == "dev"
        return schema(
            summary="read only",
            help_requests=[
                {
                    "request_id": "h",
                    "from_instance_id": "dev",
                    "work_order_id": "old",
                    "discovered_dependency": "read only",
                    "needed_capability": "edit",
                    "blocks_current_order": True,
                }
            ],
        )

    with monkeypatch.context() as patch:
        patch.setattr(conversation, "_intake", lambda *a, **kw: original)
        patch.setattr(harnesses.CodexHarnessRunner, "_invoke", legacy)
        conversation.execute(pm, "p", plan)
    assert pm.get_status("p").status == "blocked"
    pm.store.set_project_meta("p", harness_config=configured())
    for mod in (server, harnesses):
        monkeypatch.setattr(mod, "codex_sandbox", lambda: True)
        monkeypatch.setattr(
            mod,
            "probe_codex",
            lambda: SimpleNamespace(available=True, authenticated=True),
        )
        monkeypatch.setattr(
            mod,
            "probe_antigravity",
            lambda: SimpleNamespace(available=True, authenticated=True),
        )
    monkeypatch.setattr(harnesses, "_binary", lambda backend: "/offline/executable")
    monkeypatch.setattr(
        harnesses.CodexHarnessRunner,
        "_invoke",
        lambda *a, **kw: pytest.fail("unexpected model call"),
    )
    monkeypatch.setattr(server.delivery, "deliver", lambda *a, **kw: pytest.fail("unexpected delivery"))
    return pm, plan


@pytest.fixture
def client(old, tmp_path):
    pm, _ = old
    headers = {
        "X-PM-Session-Created-At": pm.store.get_project_meta("p")["created_at"],
        "X-PM-History-Limit": "1",
    }
    with TestClient(
        server.create_app(tmp_path, features=WITH_QA, auth_token="", auto_token=False),
        headers=headers,
    ) as client:
        yield client


def confirmation(detail):
    return {
        "plan": detail["workflow"]["plan"],
        "sync": True,
        "redispatch_key": detail["redispatch"]["key"],
        "rework_limit": 3,
    }


@pytest.mark.parametrize("text", ["继续", "请继续执行。", "继续派工", "resume", "重新派工"])
def test_continue_shows_verified_action_without_running_anything(old, client, text):
    pm, plan = old
    before = client.get(URL).raise_for_status().json()
    assert before["redispatch"]["criteria_count"] == 1
    assert before["redispatch"]["writer_model"] == "writer" and before["redispatch"]["reviewer_model"] == "reader"
    assert not before["resume_available"]
    after = client.post(URL + "/turn", json={"text": text, "sync": True}).raise_for_status().json()
    assert "确认并重新派工" in after["messages"][-1]["content"] and "没有启动" in after["messages"][-1]["content"]
    assert after["redispatch"] == before["redispatch"] and after["workflow"] == before["workflow"]
    assert after["view"] == before["view"] and after["grants"] == before["grants"]
    assert not after["external_operations"] and pm.workspace.compute_snapshot() == plan.snapshot
    assert client.post(URL + "/resume", json={"sync": True}).status_code == 409
    assert client.post(URL + "/execute", json={"plan": before["workflow"]["plan"], "sync": True}).status_code == 409


@pytest.mark.parametrize(
    "text",
    [
        "继续？",
        "别继续",
        "继续评审",
        "继续，顺便发布",
        "为什么不能继续",
        "请解释“继续”",
    ],
)
def test_continuation_matching_is_narrow(text):
    assert not conversation.is_continue_request(conversation.Turn(text=text))


def test_other_modes_are_not_intercepted():
    assert not conversation.is_continue_request(conversation.Turn(text="继续", mode="plan"))
    assert not conversation.is_continue_request(conversation.Turn(text="继续", consultants=["qa"]))
    assert not conversation.is_continue_request(
        conversation.Turn(
            text="继续",
            attachments=[conversation.Attachment(name="notes.md", mime="text/plain", data="YQ==")],
        )
    )


def test_status_works_offline_and_queue_acknowledgement_never_confirms(old, client, monkeypatch):
    pm, plan = old
    monkeypatch.setattr(server, "probe_codex", lambda: pytest.fail("should not require an engine"))
    monkeypatch.setattr(server, "RoutingAgentRunner", lambda *a, **kw: pytest.fail("unexpected runner"))
    before = client.get(URL).raise_for_status().json()
    direct = (
        client.post(URL + "/turn", json={"text": "继续", "mode": "assistant", "sync": True}).raise_for_status().json()
    )
    assert "确认并重新派工" in direct["messages"][-1]["content"]
    item = {
        "workspace": before["workspace_path"],
        "created_at": before["created_at"],
        "queued_id": "q" * 16,
    }
    queued = (
        client.post(URL + "/queue", json=item | {"queue_action": "add", "text": "继续"}).raise_for_status().json()
    )
    assert queued["pending_turns"] and not queued.get("redispatch")
    assert client.post(URL + "/execute", json=confirmation(before)).status_code == 409
    for _ in range(2):
        after = (
            client.post(
                URL + "/queue",
                json=item | {"queue_action": "send", "automatic": True, "sync": True},
            )
            .raise_for_status()
            .json()
        )
        assert after["grants"] == before["grants"] and after["workflow"] == before["workflow"]
        assert not after["pending_turns"] and after["redispatch"] == before["redispatch"]
    assert "确认并重新派工" in after["messages"][-1]["content"]
    assert sum(m.metadata.get("queued_id") == item["queued_id"] for m in pm.store.list_messages("p")) == 1
    assert pm.workspace.compute_snapshot() == plan.snapshot


def test_failed_probe_or_drift_during_admission_preserves_the_old_batch(old, client, monkeypatch, tmp_path):
    pm, plan = old
    config = configured()
    config.role_bindings["qa"] = m.RoleHarnessBinding(backend="antigravity", model="other", effort="max")
    pm.store.set_project_meta("p", harness_config=config)
    before = client.get(URL).raise_for_status().json()
    assert before["redispatch"]["qa_model"] == "other" and before["redispatch"]["reviewer_model"] == "reader"
    body = confirmation(before)
    offline = SimpleNamespace(available=False, authenticated=False, display_name="QA", detail="offline")
    monkeypatch.setattr(server, "probe_antigravity", lambda: offline)
    failed = client.post(URL + "/execute", json=body)
    assert failed.status_code == 400 and "offline" in failed.json()["detail"]
    assert client.get(URL).json()["redispatch"] == before["redispatch"]

    def drift():
        (tmp_path / "other.txt").write_text("changed during probe")
        return SimpleNamespace(available=True, authenticated=True)

    monkeypatch.setattr(server, "probe_antigravity", drift)
    assert client.post(URL + "/execute", json=body).status_code == 409
    after = client.get(URL).json()
    assert not after.get("redispatch") and after["candidate_changed"]
    assert after["grants"] == before["grants"] and after["workflow"] == before["workflow"]
    assert pm.store.workflow("p").plan == plan and pm.get_status("p").status == "blocked"


@pytest.mark.parametrize(
    "old,eligible",
    [
        ("src/web/api.js", True),
        ("src/web/types.ts", True),
        ("src/web/auth.js", False),
        ("deploy/service.js", False),
        ("src/migration.js", False),
    ],
    indirect=["old"],
)
def test_qa_covers_api_and_schema_paths_without_impersonating_specialists(old, client, eligible):
    detail = client.get(URL).raise_for_status().json()
    assert bool(detail.get("redispatch")) is eligible
    assert len(detail["workflow"]["plan"]["write_scope"]) == len(FILES) + 1
    assert detail["dispatch_issue"] and len(detail["grants"]) == 1


def test_unresolved_default_never_masks_an_explicit_reviewer_or_guesses_the_writer(old, client, monkeypatch):
    pm, plan = old
    cfg = configured()
    cfg.default_model = None
    pm.store.set_project_meta("p", harness_config=cfg)
    monkeypatch.setattr(harnesses, "_codex_settings", lambda home: ("", "", {}))
    missing = client.get(URL).raise_for_status().json()
    assert not missing.get("redispatch") and "开发成员" in missing["plan_warnings"][0]
    cfg.role_bindings["implementer"] = m.RoleHarnessBinding(backend="codex", model="writer")
    pm.store.set_project_meta("p", harness_config=cfg)
    before = client.get(URL).raise_for_status().json()
    offer = before["redispatch"]
    assert offer["writer_model"] == "writer" and offer["qa_model"] == offer["reviewer_model"] == "reader"
    assert not before["plan_warnings"]
    monkeypatch.setattr(harnesses, "_codex_settings", lambda home: ("new-qa", "", {}))
    changed = client.get(URL).raise_for_status().json()
    assert changed["redispatch"]["qa_model"] == "new-qa" and changed["redispatch"]["key"] != offer["key"]
    assert client.post(URL + "/execute", json=confirmation(before)).status_code == 409
    assert pm.store.workflow("p").plan == plan and pm.store.list_grants("p")[0].revoked_at


def test_custom_api_default_uses_the_runtime_catalog_without_opening_a_client(old, client, monkeypatch):
    pm, _ = old
    cfg = configured()
    cfg.role_bindings["review"] = m.RoleHarnessBinding(backend="custom_api")
    pm.store.set_project_meta("p", harness_config=cfg)
    monkeypatch.setattr(
        harnesses.CustomAPIConfigStore, "view", lambda self, root: SimpleNamespace(configured=True, model="alt")
    )
    monkeypatch.setattr(server, "OpenAICompatibleClient", lambda *a: pytest.fail("unexpected client"))
    detail = client.get(URL).raise_for_status().json()
    assert detail["redispatch"]["qa_model"] == detail["redispatch"]["reviewer_model"] == "alt"
    assert detail["harness_config"]["role_bindings"]["review"]["model"] is None
    assert not detail["plan_warnings"]


@pytest.mark.parametrize("verifier", ["QA", " DEV ", "ImpleMenter"])
def test_old_verifier_names_and_scoped_python_checks(old, verifier):
    pm, plan = old
    source = pm.store.get_project_detail("p")
    registry = RoleRegistry.load_default(disabled_roles=WITH_QA.disabled_roles)
    for row in (source.brief, source.specs[-1]):
        row.acceptance_criteria[0].verifiable_by = verifier
    for member in (source.brief.selected_members[0], source.view.work_orders[0], source.grants[0]):
        member.allowed_commands = [f"python -m pytest -q {TESTS[0]}"]
    ready = redispatch.prepare(source, pm.workspace, plan.snapshot, WITH_QA, registry, pm.store)
    assert ready.brief.acceptance_criteria[0].verifiable_by == "qa"
    writer, qa = ready.brief.selected_members
    assert writer.allowed_commands == [] and "自测" not in writer.task_guidance
    assert TESTS[0] in qa.task_guidance and not qa.write_scope


@pytest.mark.parametrize("conflict", ["different", "specialist"])
def test_new_ambiguous_criteria_go_back_to_pm_before_work(old, conflict):
    pm, plan = old
    source = pm.store.get_project_detail("p")
    registry = RoleRegistry.load_default(disabled_roles=WITH_QA.disabled_roles)
    brief = redispatch.prepare(source, pm.workspace, plan.snapshot, WITH_QA, registry, pm.store).brief
    spec = source.specs[-1].model_copy(deep=True)
    spec.acceptance_criteria.append(m.AcceptanceCriterion(id="B", description="new check", verifiable_by="dev"))
    if conflict == "different":
        spec.acceptance_criteria.append(
            m.AcceptanceCriterion(id="B", description="another check", verifiable_by="qa")
        )
    else:
        spec.acceptance_criteria[-1].verifiable_by = "security"
    spec_review.retain_redispatch_criteria(brief, spec)
    assert spec_review.spec_issues(brief, spec) and "B" in spec.blocked_reason
    assert ("唯一编号" if conflict == "different" else "核验人") in spec.blocked_reason


def test_features_and_delivery_are_bound_and_chat_never_publishes(old, client, monkeypatch):
    before = client.get(URL).raise_for_status().json()
    client.put("/api/features", json=FeatureSettings().model_dump()).raise_for_status()
    assert client.post(URL + "/execute", json=confirmation(before)).status_code == 409
    reply = client.post(URL + "/turn", json={"text": "继续", "sync": True}).raise_for_status().json()
    assert not reply.get("redispatch") and "请开启工单和 QA" in reply["messages"][-1]["content"]
    client.put("/api/features", json=WITH_QA.model_dump()).raise_for_status()
    monkeypatch.setattr(server.delivery, "enabled", lambda *args: True)
    assert not client.get(URL).json().get("redispatch")  # A delivery workspace accepts only its own path allowlist.
    monkeypatch.setattr(server.delivery, "allowed", lambda p: p in FILES)
    reply = client.post(URL + "/turn", json={"text": "继续", "sync": True}).raise_for_status().json()
    assert reply["auto_delivery_enabled"] and reply["redispatch"]["key"] != before["redispatch"]["key"]
    assert client.post(URL + "/execute", json=confirmation(before)).status_code == 409
    assert (
        reply["grants"] == before["grants"] and reply["workflow"] == before["workflow"] and not reply.get("delivery")
    )


def test_reject_changed_plan_settings_snapshot_or_missing_session(old, client, tmp_path):
    pm, plan = old
    detail = client.get(URL).raise_for_status().json()
    body = confirmation(detail)
    for fields in [
        {"redispatch_key": "0" * 64},
        {"plan": dict(body["plan"], write_scope=["."])},
        {"plan": dict(body["plan"], content="different")},
        {"plan": dict(body["plan"], token="fake")},
    ]:
        assert client.post(URL + "/execute", json=body | fields).status_code == 409
    stamp = client.headers.pop("X-PM-Session-Created-At")
    assert client.post(URL + "/execute", json=body).status_code == 409
    client.headers["X-PM-Session-Created-At"] = stamp
    pm.store.set_project_meta("p", harness_config=configured("writer-high"))
    assert not client.get(URL).json().get("redispatch")
    assert client.post(URL + "/execute", json=body).status_code == 409
    pm.store.set_project_meta("p", harness_config=configured("another"))
    assert client.get(URL).json()["redispatch"]["key"] != body["redispatch_key"]
    assert client.post(URL + "/execute", json=body).status_code == 409
    pm.store.set_project_meta("p", harness_config=configured())
    (tmp_path / "other.txt").write_text("changed")
    assert not client.get(URL).json().get("redispatch")
    assert client.post(URL + "/execute", json=body).status_code == 409
    reply = client.post(URL + "/turn", json={"sync": True, "text": "继续"}).json()
    assert "工作区已变化" in reply["messages"][-1]["content"] and "重新规划" in reply["messages"][-1]["content"]
    assert reply["grants"] == detail["grants"] and pm.store.workflow("p").plan == plan


def test_async_double_confirmation_finds_one_admitted_revision(old, client, monkeypatch):
    pm, original = old
    before = client.get(URL).raise_for_status().json()
    body = confirmation(before) | {"sync": False}
    started, release, finished = Event(), Event(), Event()
    attempts = []

    def hold(pm, pid, plan, *, redispatched):
        attempts.append((plan.revision, redispatched.project_id))
        started.set()
        release.wait(8)
        finished.set()

    monkeypatch.setattr(conversation, "execute", hold)
    try:
        accepted = client.post(URL + "/execute", json=body)
        assert accepted.status_code == 202 and started.wait(5)
        assert accepted.json()["executing"] and not accepted.json().get("redispatch")
        assert "verification_preparation" not in accepted.json()
        assert accepted.json()["workflow"]["plan"]["revision"] == original.revision + 1
        assert client.post(URL + "/execute", json=body).status_code == 409
        assert attempts == [(original.revision + 1, "p")]
        assert pm.store.get_project_view("p").status == "planning"
    finally:
        release.set()
    assert finished.wait(5)


def test_last_moment_queue_change_rolls_back_confirmation(old):
    pm, original = old
    item = m.QueuedTurn(queued_id="q" * 16, mode="chat", text="changed requirements")
    pm.store.queue_turn("p", pm.store.get_project_meta("p")["created_at"], item.queued_id, item)
    plan = original.model_copy(update={"revision": original.revision + 1, "token": "new"})
    with pytest.raises(conversation.OrchestratorError, match="队列"):
        conversation.confirm_plan(pm.store, "p", plan, replacing=original)
    assert pm.store.workflow("p").plan == original and pm.get_status("p").status == "blocked"
    assert pm.store.pending_turns("p") == [item]


def test_empty_attempt_evidence_and_settings_must_match(old):
    pm, plan = old
    source = pm.store.get_project_detail("p")
    registry = RoleRegistry.load_default(disabled_roles=WITH_QA.disabled_roles)

    def preview(detail, flags=WITH_QA):
        return redispatch.prepare(detail, pm.workspace, plan.snapshot, flags, registry, pm.store)

    ready = preview(source)
    assert ready and not preview(source, FeatureSettings())
    writer, qa = ready.brief.selected_members
    assert (
        writer.write_scope == FILES
        and "edit_file" in writer.allowed_tools
        and "write_file" not in writer.allowed_tools
    )
    assert writer.read_scope == source.brief.selected_members[0].read_scope
    assert len(writer.allowed_commands) == len(SCRIPTS) and not qa.write_scope
    assert all(path in qa.task_guidance for path in TESTS) and "pytest" not in qa.task_guidance
    assert not {"write_file", "edit_file", "move_file", "delete_file"}.intersection(qa.allowed_tools)
    assert source.brief.acceptance_criteria[0].verifiable_by == "dev"
    for change in [
        lambda d: setattr(d, "running", True),
        lambda d: setattr(d, "executing", True),
        lambda d: setattr(d, "discussing", True),
        lambda d: setattr(d, "session_state", "archived"),
        lambda d: setattr(d, "candidate_changed", True),
        lambda d: setattr(d, "resume_available", True),
        lambda d: setattr(d.grants[0], "revoked_at", ""),
        lambda d: d.grants[0].write_scope.append("x"),
        lambda d: d.deliverables[0].changed_files.append("x"),
        lambda d: d.view.latest_review.reviewed_attempts.clear(),
        lambda d: d.events.clear(),
        lambda d: d.workflow.plan.write_scope.append("extra"),
        lambda d: d.specs[-1].user_decisions_needed.append("choose"),
        lambda d: setattr(d.view.latest_review, "execution_complete", True),
        lambda d: d.view.latest_review.criteria_statuses[0].evidence_ids.append("bad"),
        lambda d: d.brief.risk_signals.append(m.RiskCategory.PRODUCTION_RELEASE),
        lambda d: setattr(d.view.work_orders[0], "project_id", "other"),
        lambda d: d.brief.selected_members[0].allowed_tools.append("search_files"),
        lambda d: next(e for e in d.events if e.event_type == "batch.started").payload["batch_base_files"].clear(),
        lambda d: next(e for e in d.events if e.event_type == "work.finished").payload.update(status="completed"),
        lambda d: next(e for e in d.events if e.event_type == "project.reviewed").payload.update(review_id="bad"),
        lambda d: d.brief.selected_members[0].allowed_commands.append("deploy"),
        lambda d: d.pending_turns.append(m.QueuedTurn(queued_id="q" * 16, mode="chat", text="later")),
        lambda d: next(e for e in d.events if e.event_type == "diff.audited").payload.update(attempt_files=["x"]),
    ]:
        changed = source.model_copy(deep=True)
        change(changed)
        assert preview(changed) is None


NEON = "gemini-4-neon-xhigh"
CONFLICT = f'invalid model selection (--model "{NEON}" --effort "max"): --model {NEON} conflicts with --effort=max'


def _check_verifier_resume(pm, client, monkeypatch, body, calls, delivered, tmp_path, report_failure=False):
    """Recreate the old launch failure using the real queue, runner events and PM error handler."""
    def rejected(self, root, messages, schema, writable):
        assert self.model == NEON and self.effort == "max" and not writable
        self.event_sink("harness.activity", self.actor, {
            "backend": "antigravity", "step": 1, "effort": "max", "summary": "transport.fallback",
            "transport": "headless", "tool_name": "",
        })
        raise harnesses.OrchestratorError(CONFLICT)

    with monkeypatch.context() as old_runtime:
        old_runtime.setattr(harnesses, "preset_effort", lambda *args: None)
        # These releases predate execution of signed regressions before the model turn.
        old_runtime.setattr(harnesses.AntigravityHarnessRunner, '_candidate_regressions', lambda *args: [])
        old_runtime.setattr(harnesses.AntigravityHarnessRunner, "_invoke", rejected)
        response = client.post(URL + "/execute", json=body)
        assert response.status_code == 500 and response.json()["detail"] == CONFLICT
    monkeypatch.setattr(harnesses, "_codex_settings", lambda home: ("writer", "", {}))
    before = client.get(URL).raise_for_status().json()
    assert before["resume_available"] and not before.get("redispatch") and not delivered
    offer = before["verification_resume"]
    assert offer == {"changed_files": 3, "passed_checks": len(SCRIPTS), "criteria_count": 2, "key": offer["key"]}
    raw = pm.store.get_project_detail("p")
    snapshot = raw.view.current_snapshot
    assert raw.view.work_orders[-1].blocked_reason == CONFLICT
    assert raw.view.work_orders[-2].status == "awaiting_review"
    assert raw.grants[-1].reason == "blocked" and raw.grants[-1].revoked_at
    assert pm.workspace.compute_snapshot() == snapshot != body["plan"]["snapshot"]
    for change in [
        lambda d: d.events[-1].payload.update(error="other"),
        lambda d: d.events[-2].payload.update(tool_name="run_command"),
        lambda d: d.events[-4].payload.update(summary="turn.started"),
        lambda d: d.events[-5].payload.update(attempt_id="other"),
        lambda d: d.events[-5].payload.update(effort="high"),
        lambda d: d.events[-5].payload.update(source="default"),
        lambda d: d.events[-6].payload["model_identity"].update(model="unknown"),
        lambda d: d.events[-7].payload.update(snapshot="elsewhere"),
        lambda d: d.events[-8].payload.update(snapshot="different"),
        lambda d: d.grants[-1].write_scope.append("src/web"),
        lambda d: setattr(d.grants[-1], "revoked_at", ""),
        lambda d: setattr(d.view.work_orders[-1], "phase", m.Phase.EXECUTION),
        lambda d: d.view.work_orders[-1].write_scope.append("src/web"),
        lambda d: d.view.work_orders[-1].allowed_tools.append("edit_file"),
        lambda d: d.view.work_orders[-1].dependencies.clear(),
        lambda d: d.deliverables[-1].changed_files.clear(),
        lambda d: d.deliverables[-1].unresolved_issues.append("pending"),
        lambda d: setattr(d.grants[-2], "reason", "approved"),
        lambda d: setattr(d.view, "code_accepted", True),
        lambda d: d.pending_turns.append(m.QueuedTurn(queued_id="a" * 16, mode="chat", text="later")),
    ]:
        altered = raw.model_copy(deep=True)
        change(altered)
        assert not recovery.resolve_resume(altered, pm.workspace, snapshot=snapshot, features=WITH_QA)
    assert not recovery.resolve_resume(raw, pm.workspace, snapshot=snapshot, features=FeatureSettings(work_orders_enabled=True))
    count = len(calls)
    after = client.post(URL + "/turn", json={"text": "继续验收", "sync": True}).raise_for_status().json()
    assert "继续验收" in after["messages"][-1]["content"] and after["verification_resume"] == offer
    assert after["grants"] == before["grants"] and len(calls) == count
    url = URL + "/resume"
    action = {"sync": True, "verification_key": offer["key"]}
    assert client.post(url, json={"sync": True}).status_code == 409
    assert client.post(url, json=action | {"verification_key": "f" * 64}).status_code == 409
    stamp = client.headers.pop("X-PM-Session-Created-At")
    assert client.post(url, json=action).status_code == 409
    client.headers["X-PM-Session-Created-At"] = stamp
    with monkeypatch.context() as changed:
        changed.setattr(server.delivery, "enabled", lambda *args: False)
        assert client.post(url, json=action).status_code == 409
    pm.store.set_project_meta("p", harness_config=configured("other"))
    assert client.post(url, json=action).status_code == 409
    pm.store.set_project_meta("p", harness_config=raw.harness_config)
    (tmp_path / "other.txt").write_text("drifted")
    assert client.post(url, json=action).status_code == 409 and not client.get(URL).json()["resume_available"]
    (tmp_path / "other.txt").write_text("unchanged")
    with monkeypatch.context() as offline:
        offline.setattr(server, "probe_antigravity", lambda: SimpleNamespace(
            available=False, authenticated=False, display_name="QA", detail="offline"))
        assert client.post(url, json=action).status_code == 400
    # Slow checks may race an external edit either before or after acquiring the workspace lock.
    def drift():
        (tmp_path / "other.txt").write_text("changed during probe")
        return SimpleNamespace(available=True, authenticated=True)

    for module in (server, harnesses):
        with monkeypatch.context() as changed:
            changed.setattr(module, "probe_antigravity", drift)
            assert client.post(url, json=action).status_code == 409
        assert (tmp_path / "other.txt").read_text() == "changed during probe"
        (tmp_path / "other.txt").write_text("unchanged")
        assert client.get(URL).json()["verification_resume"] == offer
    with monkeypatch.context() as changed:
        def disable_qa():
            client.put("/api/features", json=WITH_QA.model_dump() | {"qa_enabled": False}).raise_for_status()
            return SimpleNamespace(available=True, authenticated=True)

        changed.setattr(harnesses, "probe_antigravity", disable_qa)
        assert client.post(url, json=action).status_code == 409
    client.put("/api/features", json=WITH_QA.model_dump()).raise_for_status()
    assert client.get(URL).json()["verification_resume"] == offer
    assert pm.store.list_grants("p") == raw.grants and len(calls) == count and not delivered
    if report_failure:
        before = _check_report_interruptions(pm, client, monkeypatch, action, snapshot,
                                             denied=report_failure == 'correction')
        action = {"sync": True, "verification_key": before["verification_resume"]["key"]}
        _check_async_verification_ack(pm, client, monkeypatch, before, action)
        assert not delivered and len(calls) == count
    result = client.post(url, json=action).raise_for_status().json()
    assert calls[count:] == [("qa", NEON, "_ExternalExecutionReport"), ("pm", NEON, "ReviewReport")]
    assert result["grants"][:-1] == before["grants"] and result["grants"][-1]["role_id"] == "qa"
    assert not result["grants"][-1]["write_scope"] and result["workflow"] == before["workflow"]
    assert result["deliverables"][:-1] == before["deliverables"]
    assert result["view"]["current_snapshot"] == snapshot and not result.get("verification_resume")
    assert client.post(url, json=action).status_code == 409
    return result


def test_verification_cursor_never_skips_execution_errors_or_unknown_events():
    chat = m.ProjectEvent(seq=3, project_id="p", event_type="conversation.started", actor="pm")
    assert verification_cursor([chat]) is None
    for kind in ("work.blocked", "project.error", "project.stopped", "approval.requested", "unfamiliar"):
        change = m.ProjectEvent(seq=2, project_id="p", actor="system", event_type=kind, payload={"lane": "discussion"})
        assert verification_cursor([change, chat]) == 2


def _check_async_verification_ack(pm, client, monkeypatch, before, action):
    """Hold the worker at submit so both the 202 and a fresh GET see the same preparation."""
    queued = []
    run = server.ProjectJobs.run

    def defer(jobs, *args, **kwargs):
        with monkeypatch.context() as patch:
            patch.setattr(jobs.pool, "submit", queued.append)
            return run(jobs, *args, **kwargs)

    def changed(*args, **kwargs):
        raise recovery.VerificationChanged("验收条件已变化")

    url = URL + "/resume"
    expected = before["view"]["work_orders"][-1]
    original = pm.store.list_events("p")
    follow_up = m.ProjectEvent(project_id="p", actor="pm", event_type="conversation.completed",
                               payload={"mode": "chat", "follow_up": True})
    background = [pm.store.append_event(follow_up)]
    with monkeypatch.context() as patch:
        patch.setattr(server.ProjectJobs, "run", defer)
        patch.setattr(recovery, "resume", changed)
        response = client.post(url, json=action | {"sync": False})
        assert response.status_code == 202 and len(queued) == 1
        admitted = response.json()
        marker = admitted["verification_preparation"]
        assert marker["created_at"] and marker["after_seq"] == original[-1].seq
        assert marker["order_id"] == expected["order_id"] and marker["attempt_id"] == expected["attempt_id"]
        assert marker["spec_version"] == expected["spec_version"] and marker["snapshot"] == expected["base_snapshot"]
        for actor, kind, payload in [
            ("pm", "conversation.started", {"mode": "chat", "follow_up": True}),
            ("qa", "consult.started", {}),
            ("consult:qa", "harness.activity", {"lane": "discussion"}),
            ("system", "queue.changed", {"action": "cancel", "queued_id": "q" * 16}),
        ]:
            event = m.ProjectEvent(project_id="p", actor=actor, event_type=kind, payload=payload)
            background.append(pm.store.append_event(event))
        for detail in (admitted, client.get(URL).raise_for_status().json()):
            assert detail["executing"] and detail["verification_preparation"] == marker
            assert not detail["resume_available"] and "verification_resume" not in detail
            assert detail["grants"] == before["grants"] and detail["view"] == before["view"]
            assert action["verification_key"] not in str(detail)
        assert client.post(url, json=action).status_code == 409
        queued.pop()()
    after = client.get(URL).raise_for_status().json()
    assert "verification_preparation" not in after and not after["executing"]
    assert before["verification_resume"] == after["verification_resume"]
    assert pm.store.list_events("p") == original + background


def _check_report_interruptions(pm, client, monkeypatch, action, snapshot, *, denied=False):
    """Old selector rejection -> legacy malformed report + PM review -> typed report failure."""
    def legacy(self, root, messages, schema, writable):
        assert not writable and self.actor in {"pm", "qa"} and self.effort == "xhigh"
        for step, kind in enumerate(["turn.started", "item.started", "item.completed", "turn.completed"], 1):
            self.event_sink("harness.activity", self.actor, {"backend": "antigravity", "step": step,
                "effort": "xhigh", "summary": kind, "transport": "acp", "tool_name": "read_file" if step in (2, 3) else ""})
        if self.actor == "qa":
            raise harnesses.OrchestratorError("antigravity: 无法读取有效的 _ExternalExecutionReport 输出")
        return schema(review_id="old", project_id="p", spec_version=2, snapshot_hash=snapshot, verdict="blocked",
            summary="no independent evidence", criteria_statuses=[{"criterion_id": c, "status": "unverified"}
            for c in ("A", "B")], blocking_reasons=["QA report missing"])

    url = URL + "/resume"
    with monkeypatch.context() as patch:
        patch.setattr(harnesses.AntigravityHarnessRunner, '_candidate_regressions', lambda *args: [])
        patch.setattr(harnesses.AntigravityHarnessRunner, "_invoke", legacy)
        paused = client.post(url, json=action).raise_for_status().json()
    assert paused["view"]["status"] == "blocked" and not paused["evidence"]
    offer = paused["verification_resume"]
    assert offer["reason"] == "report" and offer["key"] != action["verification_key"]
    assert client.post(url, json=action).status_code == 409
    raw = pm.store.get_project_detail("p")
    assert raw.view.latest_review and raw.view.latest_review.verdict == "blocked"
    for edit in [
        lambda d: d.grants.pop(-2),
        lambda d: setattr(d.grants[-1], "issued_snapshot", "other"),
        lambda d: setattr(d.grants[-2], "revoked_at", ""),
        lambda d: d.grants[-1].write_scope.append("x"),
        lambda d: d.events[-1].payload.update(review_id="different"),
        lambda d: d.events[-1].payload.update(failed=["A"]),
        lambda d: d.events[-2].payload.update(summary="turn.timeout"),
        lambda d: d.events[-6].payload.update(reason="QA failed"),
        lambda d: d.events[-8].payload.update(tool_name="edit_file"),
        lambda d: d.events[-10].payload.update(transport="other"),
        lambda d: d.events[-11].payload.update(effort="max"),
        lambda d: d.events[-12].payload["model_identity"].update(model="writer"),
        lambda d: d.events[-13].payload.update(snapshot="changed"),
        lambda d: d.events[-14].payload.update(order_ids=["other"]),
        lambda d: setattr(d.view.latest_review, "execution_complete", True),
        lambda d: setattr(d.view.latest_review, "code_accepted", True),
        lambda d: setattr(d.view.latest_review, "deployed_to_production", True),
        lambda d: d.view.latest_review.author_models.clear(),
        lambda d: d.view.latest_review.reviewed_attempts.clear(),
        lambda d: d.view.latest_review.criteria_statuses[0].evidence_ids.append("real"),
        lambda d: setattr(d.view.latest_review.criteria_statuses[0], "status", "failed"),
        lambda d: d.view.latest_review.rework_instructions.append(m.ReworkInstruction(
            order_id="dev", instance_id="dev", reason="fix", required_changes=["real failure"])),
        lambda d: d.pending_turns.append(m.QueuedTurn(queued_id="q" * 16, mode="chat", text="new task")),
        lambda d: d.view.pending_approvals.append(object()),
        lambda d: d.evidence.append(SimpleNamespace(order_id="prior", attempt_id=d.grants[-2].attempt_id)),
    ]:
        altered = raw.model_copy(deep=True)
        edit(altered)
        assert not recovery.resolve_resume(altered, pm.workspace, snapshot=snapshot, features=WITH_QA), edit
    assert not recovery.resolve_resume(raw, pm.workspace, snapshot="changed", features=WITH_QA)
    again = client.post(URL + "/turn", json={"text": "继续验收", "sync": True}).raise_for_status().json()
    assert "格式校验" in again["messages"][-1]["content"] and again["verification_resume"] == offer
    assert again["grants"] == paused["grants"]
    if denied:
        return _check_persisted_correction(pm, client, monkeypatch, paused, snapshot)
    submitted = []

    def invalid(backend, binary, env, cwd, writable, model, prompt, schema, deadline, limit, activity, **kwargs):
        assert not writable and schema["title"] == "_ExternalExecutionReport"
        submitted.append(prompt)
        deadline.submitted = True
        activity("turn.started", "", "acp")
        activity("turn.completed", "")
        return '{"summary":"do-not-forward", "unexpected private key": "sensitive"}'

    action = {"sync": True, "verification_key": offer["key"]}
    with monkeypatch.context() as patch:
        patch.setattr(harnesses.AntigravityHarnessRunner, "_invoke", harnesses._ExternalRunner._invoke)
        patch.setattr(harnesses, "run_primary", invalid)
        missing = client.post(url, json=action).raise_for_status().json()
    assert len(submitted) == 2 and "do-not-forward" not in submitted[-1]
    assert "do-not-forward" not in str(missing) and "unexpected private key" not in str(missing)
    assert missing["view"]["latest_review"] == paused["view"]["latest_review"]
    assert missing["verification_resume"]["reason"] == "report" and not missing["evidence"]
    assert missing["verification_resume"]["key"] != offer["key"]
    assert missing["deliverables"] == paused["deliverables"] and missing["grants"][:-1] == paused["grants"]
    assert all(g["revoked_at"] for g in missing["grants"])
    assert client.post(url, json=action).status_code == 409
    raw = pm.store.get_project_detail("p")
    assert raw.events[-1].payload["failure_kind"] == "qa_report_invalid"
    assert raw.events[-1].payload["diagnostic"] == "extra_forbidden"
    assert not recovery.resume_orders(raw, snapshot)
    for edit in [
        lambda d: d.events[-1].payload.pop("failure_kind"),
        lambda d: d.events[-1].payload.update(failure_kind="other"),
        lambda d: next(e for e in d.events if e.event_type == "qa.report_retry").payload.update(host_commands=["other"]),
        lambda d: next(e for e in d.events if e.event_type == "qa.report_retry").payload.update(checks_unavailable=True),
        lambda d: d.events[-1].payload.update(attempt_id="other"),
        lambda d: d.events[-1].payload.update(snapshot="other"),
        lambda d: d.events[-1].payload.update(transient=False),
        lambda d: next(e for e in d.events if e.event_type == "qa.report_retry").payload.update(order_id="other"),
        lambda d: d.grants[-2].allowed_tools.append("edit_file"),
    ]:
        altered = raw.model_copy(deep=True)
        edit(altered)
        assert not recovery.resolve_resume(altered, pm.workspace, snapshot=snapshot, features=WITH_QA), edit
    _check_report_receipts(pm, raw, snapshot)
    return missing


def _check_persisted_correction(pm, client, monkeypatch, paused, snapshot):
    """Replay a denied operation on both sides of the typed-error migration, through the real API."""
    from pm_orchestrator.interfaces import PolicyViolationError, QAReportOperationDenied

    url = URL + '/resume'
    qa = paused['view']['work_orders'][-1]
    turns = []

    def invalid(backend, binary, env, cwd, writable, model, prompt, schema, deadline, limit, activity, **kwargs):
        assert not writable
        deadline.submitted = True
        activity('turn.started', '', 'acp')
        activity('turn.completed', '')
        turns.append(schema['title'])
        if schema['title'] == 'ReviewReport':
            return json.dumps(dict(review_id='repeat', project_id='p', spec_version=2, snapshot_hash=snapshot,
                verdict='changes_requested', summary='resubmit', blocking_reasons=['missing QA report'],
                criteria_statuses=[dict(criterion_id=k, status='unverified') for k in ('A', 'B')],
                rework_instructions=[dict(order_id=qa['order_id'], instance_id='qa', reason='correction',
                                          required_changes=['verify only the recorded checks'])]))
        if 'requested_operations' in schema['properties']:
            return 'malformed'
        return json.dumps(dict(summary='unexpected', verification_passed=True,
                               proposed_verification_commands=['echo must-never-run']))

    for legacy in (True, False):
        turns.clear()
        action = {'sync': True, 'verification_key': paused['verification_resume']['key']}
        with monkeypatch.context() as patch:
            if legacy:
                patch.setattr(harnesses, 'QAReportOperationDenied', lambda: PolicyViolationError(QAReportOperationDenied.reason))
            patch.setattr(harnesses.AntigravityHarnessRunner, '_invoke', harnesses._ExternalRunner._invoke)
            patch.setattr(harnesses, 'run_primary', invalid)
            denied = client.post(url, json=action).raise_for_status().json()
        assert turns == ['_ExternalExecutionReport'] * 2 + (['ReviewReport'] if legacy else [])
        assert denied['view']['status'] == 'blocked' and not denied['evidence'] and 'must-never-run' not in str(denied)
        assert denied['deliverables'] == paused['deliverables'] and not denied['view']['code_accepted']
        assert denied['verification_resume']['key'] != action['verification_key']
        assert client.post(url, json=action).status_code == client.post(url, json={'sync': True}).status_code == 409
        saved = pm.store.get_project_detail('p', history_limit=1)
        assert saved._previous_verification_review.verdict == 'blocked'
        assert saved.view.latest_review.verdict == 'changes_requested'
        assert saved.grants[-1].revoked_at and saved.grants[-1].reason == 'blocked'
        assert not recovery.resume_orders(saved, snapshot)
        if legacy:
            _check_correction_guards(pm, saved, snapshot)
        else:
            assert saved.events[-1].payload['diagnostic'] == 'operation_requested'
            assert saved.view.latest_review.model_dump(mode='json') == paused['view']['latest_review']
            saved.events[-1].payload['diagnostic'] = 'json_invalid'
            assert not recovery.resolve_resume(saved, pm.workspace, snapshot=snapshot, features=WITH_QA)
        paused = denied
    return paused


def _check_report_receipts(pm, raw, snapshot):
    # Replay a read-only verifier whose host ran a signed command before its
    # first response. The retry's command list binds the diagnostic receipt.
    detail = raw.model_copy(deep=True)
    qa = detail.view.work_orders[-1]
    command = "python -m pytest -q " + TESTS[0]
    contract = detail.specs[-1].preservation_contract
    contract.baseline_checks = contract.regression_checks = [command]
    routed = next(e for e in detail.events if e.event_type == "work.routed" and e.payload["attempt_id"] == qa.attempt_id)
    retry = next(e for e in detail.events if e.event_type == "qa.report_retry")
    retry.payload.update(host_commands=[command])
    check = {"command": command, "exit_code": 0, "sandboxed": True, "verification_eligible": True}
    receipt = m.ProjectEvent(project_id="p", actor=qa.instance_id, event_type="qa.regression", seq=routed.seq + 1,
        payload={"order_id": qa.order_id, "attempt_id": qa.attempt_id, "snapshot": snapshot,
                 "checks": [check], "unavailable": []})
    position = detail.events.index(routed) + 1
    for event in detail.events[position:]:
        event.seq += 1
    detail.events.insert(position, receipt)

    def offer():
        return recovery.resolve_resume(detail, pm.workspace, snapshot=snapshot, features=WITH_QA)

    assert offer().verification.reason == "report"
    for changed in [{"exit_code": 1}, {"exit_code": False}, {"sandboxed": False},
                    {"verification_eligible": False}, {"command": "other"}]:
        receipt.payload["checks"] = [check | changed]
        assert not offer(), changed
    receipt.payload["checks"] = [check]
    receipt.payload["unavailable"] = ["missing"]
    assert not offer()
    detail.events.pop(position)
    assert not offer()


def _check_correction_guards(pm, detail, snapshot):
    """The original reviews, grants and successful receipts must all still agree."""
    latest = detail.view.latest_review
    assert '_previous_verification_review' not in detail.model_dump()
    assert recovery.resolve_resume(detail, pm.workspace, snapshot=snapshot, features=WITH_QA).verification
    for mutate in [
        lambda d: setattr(d, '_previous_verification_review', None),
        lambda d: setattr(d._previous_verification_review, 'review_id', 'foreign'),
        lambda d: setattr(d.view.latest_review.rework_instructions[0], 'instance_id', 'dev'),
        lambda d: setattr(d.view.latest_review.rework_instructions[0], 'order_id', 'different'),
        lambda d: d.view.latest_review.rework_instructions.clear(),
        lambda d: d.view.latest_review.rework_instructions.append(latest.rework_instructions[0]),
        lambda d: setattr(d.view.latest_review.criteria_statuses[0], 'status', 'failed'),
        lambda d: d.events[-1].payload.update(failed=['A']),
        lambda d: d.events[-4].payload.update(reason='other denial'),
        lambda d: d.events[-5].payload.update(tool_name='run_command'),
        lambda d: d.events[-6].payload.update(summary='turn.timeout'),
        lambda d: next(e for e in d.events if e.event_type == 'qa.regression').payload['checks'][0].update(exit_code=1),
        lambda d: next(e for e in d.events if e.event_type == 'qa.report_retry').payload.update(host_commands=[]),
        lambda d: d.grants[-1].write_scope.append('tests'),
    ]:
        damaged = detail.model_copy(deep=True)
        mutate(damaged)
        assert not recovery.resume_orders(damaged, snapshot)
        assert not recovery.resolve_resume(damaged, pm.workspace, snapshot=snapshot, features=WITH_QA), mutate


@pytest.mark.skipif(not shutil.which("node"), reason="real Node syntax check")
@pytest.mark.parametrize("reviewer,passing,resume", [
    ("reader", True, False), (NEON, True, False), (NEON, False, False), (NEON, True, True), (NEON, False, True),
    (NEON, True, "report"), (NEON, False, "report"), (NEON, True, "correction"),
])
def test_new_confirmation_issues_fresh_grants_and_runs_independent_checks_once(
    old, client, monkeypatch, tmp_path, reviewer, passing, resume
):
    pm, original = old
    monkeypatch.setenv("PATH", str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"])
    additional = {"id": "B", "description": "regression", "verifiable_by": "qa", "mandatory": True}
    delivered = []

    def deliver(store, pid, workspace, config):
        detail = store.get_project_detail(pid)
        server.delivery.accepted(detail, workspace, config)
        delivered.append(detail.view.current_snapshot)

    if reviewer != "reader":
        cfg = configured()
        cfg.default_model = None
        monkeypatch.setattr(harnesses, "_codex_settings", lambda home: ("writer", "", {}))
        cfg.role_bindings["review"] = m.RoleHarnessBinding(backend="antigravity", model=reviewer, effort="max")
        pm.store.set_project_meta("p", harness_config=cfg)
        monkeypatch.setattr(server.delivery, "enabled", lambda *args: True)
        monkeypatch.setattr(server.delivery, "allowed", lambda path: path in FILES)
        monkeypatch.setattr(server.delivery, "deliver", deliver)
    before = client.get(URL).raise_for_status().json()
    assert not before["plan_warnings"] and before["redispatch"]["writer_model"] == "writer"
    assert before["redispatch"]["qa_model"] == before["redispatch"]["reviewer_model"] == reviewer
    body = confirmation(before)
    calls = []

    def invoke(self, root, messages, schema, writable):
        ctx = json.loads(messages[1]["content"])
        calls.append((self.actor, self.model, schema.__name__))
        cross_review.observe_model(self.model)
        assert root != tmp_path
        if schema is m.UnifiedSpec:
            assert not writable and ctx["version"] == 2
            assert ctx["brief"]["acceptance_criteria"][0]["verifiable_by"] == "qa"
            # A subsequent engine-default change must not alter the admitted run.
            monkeypatch.setattr(harnesses, "_codex_settings", lambda home: ("drifted", "", {}))
            return schema(
                project_id="p",
                version=2,
                summary="new spec",
                status="reviewing",
                clauses=[
                    {
                        "clause_id": "S",
                        "title": "edit",
                        "owner_instance_id": "dev",
                        "details": "update",
                        "related_criteria_ids": ["A"],
                    }
                ],
                preservation_contract={"preserved_behaviors": ["read"],
                    "regression_checks": ["python -m pytest -q -rs"] if resume == 'correction' else []},
                acceptance_criteria=[
                    {
                        "id": "A",
                        "description": "weaker",
                        "verifiable_by": "dev",
                        "mandatory": False,
                    },
                    additional | {"verifiable_by": " DEV "},
                    additional | {"verifiable_by": "implementer"},
                ],
            )
        if schema is m.SpecReview:
            return schema(
                reviewer_instance_id=self.actor,
                role_id="qa",
                spec_version=2,
                round_number=1,
                clause_feedbacks=[
                    {
                        "clause_id": "S",
                        "decision": "approve",
                        "basis_or_conflict": "testable",
                    }
                ],
            )
        if schema is m.ReviewReport:
            assert self.model == reviewer and not writable
            if reviewer != "reader":
                assert self.backend == "antigravity" and self.effort == "xhigh"
            return schema(
                review_id="fake",
                project_id="p",
                spec_version=2,
                snapshot_hash=ctx["current_snapshot"],
                verdict="accepted",
                summary="ok",
                code_accepted=True,
                criteria_statuses=[{"criterion_id": k, "status": "verified", "evidence_ids": []} for k in ("A", "B")],
            )
        order = ctx["work_order"]
        if self.actor == "qa":
            assert not writable and not order["write_scope"] and self.model == reviewer
            assert order["criteria_ids"] == ["A", "B"]
            assert (root / "other.txt").exists() and not (root / ".env").exists()
            assert all(path in order["task_guidance"] for path in TESTS)
            if resume == 'correction':
                assert order['rework_feedback'] == ['verify only the recorded checks']
                assert ctx['host_regression'][0]['exit_code'] == 0
            return schema(
                summary="checked",
                criteria_claimed=["A", "B"],
                verification_passed=passing,
                proposed_verification_commands=[] if resume == 'correction' else ["python -m pytest -q " + " ".join(TESTS)],
            )
        assert self.actor == "dev" and writable and self.model == "writer"
        assert set(order["allowed_tools"]) == {
            "read_file",
            "edit_file",
            "run_command",
            "diff_file",
        }
        (root / FILES[0]).write_text("new")
        assert not (root / "other.txt").exists()
        expected = "new" if passing else "unmet"
        for test in TESTS:
            (root / test).write_text(
                "from pathlib import Path\ndef test_candidate():\n"
                f'    assert Path("src/web/index.html").read_text() == {expected!r}\n'
                '    assert Path("other.txt").read_text() == "unchanged"\n'
                '    assert not Path(".env").exists()\n'
            )
        return schema(
            summary="edited",
            criteria_claimed=["A"],
            requested_operations=[
                {
                    "tool_name": "run_command",
                    "operation": operation,
                    "target_environment": "isolated",
                    "criteria_ids": ["A"],
                    "diff_summary": "updated",
                    "impact": "test",
                    "rollback_plan": "discard",
                }
                for operation in order["allowed_commands"]
            ],
        )

    monkeypatch.setattr(harnesses.CodexHarnessRunner, "_invoke", invoke)
    monkeypatch.setattr(harnesses.AntigravityHarnessRunner, "_invoke", invoke)
    result = (_check_verifier_resume(pm, client, monkeypatch, body, calls, delivered, tmp_path,
                                      resume if isinstance(resume, str) else False) if resume
              else client.post(URL + "/execute", json=body).raise_for_status().json())
    assert result["harness_config"] == before["harness_config"]
    assert delivered == ([result["view"]["current_snapshot"]] if passing and reviewer != "reader" else [])
    if not passing:
        assert not result["view"]["code_accepted"] and not result["view"]["deployed_to_production"]
        assert result["evidence"][-1]["commands"][0]["exit_code"] != 0
        assert result["view"]["status"] == "blocked" and not result.get("redispatch")
        return
    assert result["view"]["code_accepted"], (calls, result["view"]["latest_review"])
    assert result["view"]["status"] == "completed" and not result.get("redispatch")
    assert result["workflow"]["plan"]["revision"] == 2 and result["workflow"]["plan"]["token"] != original.token
    assert result["workflow"]["plan"]["write_scope"] == original.write_scope
    assert result["view"]["work_orders"][0] == before["view"]["work_orders"][0]
    attempts = {'correction': 4, 'report': 3, True: 1, False: 0}
    assert result["grants"][0] == before["grants"][0] and len(result["grants"]) == 3 + attempts[resume]
    assert all(g["revoked_at"] for g in result["grants"])
    assert result["specs"][-1]["acceptance_criteria"] == [
        {"id": "A", "description": "label", "verifiable_by": "qa", "mandatory": True},
        additional,
    ]
    assert all(row["assurance"] == "independent" for row in result["view"]["latest_review"]["criteria_statuses"])
    assert len(result["deliverables"][-2]["self_check_commands"]) == len(SCRIPTS)
    (check,) = result["evidence"][-1]["commands"]
    assert check["exit_code"] == 0 and check["sandboxed"]
    if resume == 'correction':
        assert check['command'] == 'python -m pytest -q -rs'
    else:
        assert all(path in check["command"] for path in TESTS)
    assert result["view"]["latest_review"]["model_identity"]["model"] == reviewer
    assert sum(e["event_type"] == "plan.confirmed" for e in result["events"]) == 2
    assert (tmp_path / FILES[0]).read_text() == "new" and (tmp_path / "other.txt").read_text() == "unchanged"
    assert client.post(URL + "/execute", json=body).status_code == 409
    assert client.get(URL).json()["grants"] == result["grants"]
