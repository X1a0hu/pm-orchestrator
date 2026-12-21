"""Offline integration checks for host-owned cross-model routing and review provenance."""

import json
from types import SimpleNamespace

import pytest

from pm_orchestrator import cli, cross_review, harness_rpc, models as m, recovery
from pm_orchestrator.features import FeatureSettings
from pm_orchestrator.harnesses import _export_strict_schema
from pm_orchestrator.interfaces import LLMChatResponse, OrchestratorError, ToolCallRequest, WorkspaceChangedError
from pm_orchestrator.llm import OpenAICompatibleClient, OpenAIConfig, output_schema
from pm_orchestrator.orchestrator import create_orchestrator
from pm_orchestrator.verification import verified_by


class Team:
    def __init__(self, actual=None, commands=(), *, write_qa=False):
        self.calls = []
        self.actual = actual or {}
        self.diffs = []
        self.commands = commands
        self.write_qa = write_qa
        self.reports = []
        self.content = "save\n"
        self.final_context = None
        self.inputs = {}

    def chat_with_tools(self, messages, tools, *, model=None):
        data = json.loads(messages[1]["content"])
        order = data["work_order"]
        actor = order["instance_id"]
        actual = self.actual.get(actor, model)
        if len(messages) > 2:
            return LLMChatResponse(model=actual)
        self.calls.append((actor, model))
        self.inputs[actor] = data
        if order["phase"] == "verification":
            if data.get("changeset"):
                self.diffs.append(data["changeset"])
            read = "diff_file" if "diff_file" in order["allowed_tools"] else "read_file"
            path = (order["read_scope"] or ["src/label.txt"])[0]
            calls = [ToolCallRequest("d", read, {"relative_path": path})]
            if self.write_qa and "write_file" in order["allowed_tools"]:
                calls.insert(0, ToolCallRequest("t", "write_file", {"relative_path": "src/qa.txt", "content": "test\n"}))
            calls.extend(ToolCallRequest(f"t-{i}", "run_command", {"command": c}) for i, c in enumerate(self.commands))
        else:
            calls = [ToolCallRequest("w", "write_file", {"relative_path": order["write_scope"][0], "content": self.content})]
        return LLMChatResponse(model=actual, tool_calls=calls)

    def complete_json(self, messages, schema, *, model=None):
        data = json.loads(messages[1]["content"])
        if schema.__name__ == "_ExecutionReport":
            actor = data["work_order"]["instance_id"]
            self.reports.append(actor)
            return schema(summary="checked", criteria_claimed=data["work_order"]["criteria_ids"], verification_passed=True)
        assert schema is m.ReviewReport
        self.calls.append(("final", model))
        self.final_context = data
        self.diffs.append(data["changeset"])
        cross_review.observe_model(self.actual.get("final", model))
        # The host must reject forged attribution and success without valid proof.
        return schema(review_id="forged", snapshot_hash=data["current_snapshot"], spec_version=1,
                      project_id="p", verdict="accepted", summary="success", code_accepted=True,
                      author_models=["forged"], model_identity=dict(backend="codex", model="forged", source="runtime"),
                      criteria_statuses=[dict(criterion_id=c["id"], status="verified", assurance="manual",
                                             evidence_ids=["forged"]) for c in data["spec"]["acceptance_criteria"]])


def config(default="writer", **models):
    return m.ProjectHarnessConfig(default_model=default, role_bindings={
        role: {"backend": "custom_api", "model": model} for role, model in models.items()})


def project(root, settings, client=None, *, native=False, writers=("dev",), reviewers=("qa",), verifier="qa",
            scopes=None):
    client = client or Team()
    (root / "src").mkdir()
    (root / "src/label.txt").write_text("submit\n")
    pm = create_orchestrator(root, llm=client, harness_config=settings, features=FeatureSettings.full())
    before = pm.workspace.compute_snapshot()
    pm.store.create_project("p", "update", before, harness_config=settings, workspace_path=None if native else str(root))
    if not native:
        plan = m.DraftPlan(revision=1, token="ok", snapshot=before, content="update", write_scope=["src"])
        pm.store.save_workflow("p", m.Workflow(mode="execute", revision=1, plan=plan))
        pm._event("p", "plan.confirmed", revision=1, snapshot=before, scope=plan.write_scope, lightweight=False)
        pm.workspace.authorized_scope = plan.write_scope
    members = [m.RoleAssignment(role_id="implementer", instance_id=actor, rationale="edit",
               write_scope=["src/label.txt" if i == 0 else f"src/{i}.txt"], deliverable_owner_for=["A"])
               for i, actor in enumerate(writers)]
    members.extend(m.RoleAssignment(role_id="security" if actor == "security" else "qa", instance_id=actor,
                   rationale="verify", read_only=not (client.commands or client.write_qa),
                   write_scope=["src/qa.txt"] if client.write_qa else []) for actor in reviewers)
    brief = m.RequirementBrief(project_id="p", summary="update", user_request="update", selected_members=members,
        acceptance_criteria=[dict(id="A", description="new label", verifiable_by=verifier)])
    if scopes:
        members[1].deliverable_owner_for = ["B"]
        brief.acceptance_criteria.append(m.AcceptanceCriterion(id="B", description="second", verifiable_by="qb"))
        members[2].read_scope, members[3].read_scope = scopes
    spec = m.UnifiedSpec(project_id="p", status="locked", version=1, summary="update",
        clauses=[dict(clause_id="c", owner_instance_id="dev", title="update", details="new label")],
        acceptance_criteria=brief.acceptance_criteria)
    pm.store.save_brief(brief)
    pm.store.save_spec(spec)
    pm._create_orders(brief, spec, members)
    pm._advance(brief, spec)
    return pm


def test_explicit_alternate_routes_security_qa_and_final_without_rebinding_writer(tmp_path):
    team = Team()
    settings = config(qa="reviewer")
    pm = project(tmp_path, settings, team, reviewers=("qa", "security"))
    with pm.store:
        detail = pm.store.get_project_detail("p")
        assert detail.view.code_accepted
        assert team.calls == [("dev", "writer"), ("qa", "reviewer"), ("security", "reviewer"), ("final", "reviewer")]
        assert all(diff == team.diffs[0] for diff in team.diffs)
        assert "-submit\n+save" in team.diffs[0]["patches"][0]["unified_diff"]
        report = detail.view.latest_review
        assert report.model_identity.model == "reviewer" and report.author_models == ["writer"]
        assert report.review_id != "forged" and detail.harness_config == settings
        assert report.criteria_statuses[0].assurance == "independent"
        by_actor = {d.instance_id: d for d in detail.deliverables}
        assert by_actor["dev"].model_identity.model == "writer"
        for check in detail.evidence:
            item = by_actor[check.produced_by]
            assert item.model_identity == check.model_identity and item.model_identity.source == "runtime"
            assert check.attempt_id and item.attempt_id == check.attempt_id and check.order_id == item.order_id
        assert report.criteria_statuses[0].evidence_ids == [e.evidence_id for e in detail.evidence if e.role_id == "qa"]


@pytest.mark.parametrize("reviewer", ["WRITER", "gateway/writer-2026-08-24", "writer:free", "writer-high", "default", None])
def test_one_model_or_unknown_never_receives_its_own_review_request(tmp_path, reviewer):
    team = Team()
    pm = project(tmp_path, config(qa=reviewer), team)
    with pm.store:
        view = pm.get_status("p")
        assert view.status == "blocked" and not view.code_accepted
        assert team.calls == [("dev", "writer")] and team.reports == ["dev"]
        assert view.latest_review.criteria_statuses[0].status == "unverified"
        assert "独立模型" in view.latest_review.summary and not pm.store.list_evidence("p")


@pytest.mark.parametrize("actual", [{"qa": "writer"}, {"qa": "unknown"}, {"final": "WRITER"},
                                    {"dev": "default"}, {"dev": "gateway/reviewer"}])
def test_runtime_fallback_or_alias_never_passes(tmp_path, actual):
    team = Team(actual)
    pm = project(tmp_path, config(qa="reviewer"), team)
    with pm.store:
        view = pm.get_status("p")
        assert view.status == "blocked" and not view.code_accepted
        assert view.latest_review.criteria_statuses[0].assurance == "none"
        if "final" not in actual:
            assert team.reports == ["dev"] and not pm.store.list_evidence("p")


def test_shared_batch_requires_model_independent_of_both_real_authors(tmp_path):
    team = Team()
    pm = project(tmp_path, config(other="second", qa="second", pm="third"), team, writers=("dev", "other"))
    with pm.store:
        view = pm.get_status("p")
        assert view.code_accepted
        assert set(view.latest_review.author_models) == {"writer", "second"}
        assert team.calls[-2:] == [("qa", "third"), ("final", "third")]


def test_unknown_author_cannot_be_reconstructed_from_new_config(tmp_path):
    pm = project(tmp_path, config(default=None, qa="reviewer"))
    with pm.store:
        view = pm.get_status("p")
        assert view.status == "blocked" and not view.code_accepted
        assert "缺少原始作者" in view.latest_review.summary
        assert not recovery.resolve_resume(pm.store.get_project_detail("p"), pm.workspace)


def test_switch_reviewer_after_restart_runs_only_readonly_qa_and_pm(tmp_path):
    pm = project(tmp_path, config())
    with pm.store:
        initial = pm.get_status("p")
        assert not initial.code_accepted
        pm.store.set_project_meta("p", harness_config=config(default="new-default", qa="reviewer"))
    team = Team()
    restarted = create_orchestrator(tmp_path, llm=team, harness_config=config(default="new-default", qa="reviewer"))
    with restarted.store:
        detail = restarted.store.get_project_detail("p")
        assert recovery.resolve_resume(detail, restarted.workspace).phase == "cross_review"
        assert recovery.resolve_resume(detail, restarted.workspace, snapshot="changed") is None
        recovery.resume(restarted, "p")
        view = restarted.get_status("p")
        assert view.code_accepted and view.current_snapshot == initial.current_snapshot
        assert team.calls == [("qa", "reviewer"), ("final", "new-default")]
        assert next(o for o in view.work_orders if o.role_id == "qa").write_scope == []
        assert view.latest_review.author_models == ["writer"]
        assert len([d for d in restarted.store.list_deliverables("p") if d.instance_id == "dev"]) == 1
        with pytest.raises(WorkspaceChangedError):
            recovery.resume(restarted, "p")


def test_failure_cannot_be_cleared_by_unrelated_success(tmp_path):
    pm = project(tmp_path, config(qa="reviewer"), Team(commands=("false", "true")))
    with pm.store:
        view = pm.get_status("p")
        check, = pm.store.list_evidence("p")
        assert not check.passed and [c.exit_code for c in check.commands] == [1, 0]
        assert not view.code_accepted and view.latest_review.criteria_statuses[0].status == "failed"


def test_qa_writer_restarts_as_read_only_independent_reader_on_exact_candidate(tmp_path, monkeypatch):
    team = Team(write_qa=True)
    pm = project(tmp_path, config(qa="second"), team)
    with pm.store:
        before = pm.store.get_project_detail("p")
        snapshot = before.view.current_snapshot
        dev, qa = before.view.work_orders
        assert before.view.status == "blocked" and not before.view.code_accepted
        assert before.view.latest_review.author_models == ["writer", "second"]
        assert before.view.latest_review.criteria_statuses[0].evidence_ids == []
        assert recovery.pending_model_review(before, snapshot) == [qa]
        # A still-conflicting route must not consume the checkpoint.
        recovery.resume(pm, "p")
        assert pm.store.list_events("p") == before.events
        assert team.calls == [("dev", "writer"), ("qa", "second")]
        settings = config(qa="second", pm="third")
        pm.store.set_project_meta("p", harness_config=settings)
    restarted = create_orchestrator(tmp_path, llm=team, harness_config=settings, features=FeatureSettings.full())
    with restarted.store:
        def forbidden(*a, **kw):
            pytest.fail("A read-only review may neither write nor execute a command")

        for method in ("run_command", "write_file", "edit_file", "move_file", "delete_file"):
            monkeypatch.setattr(restarted.workspace, method, forbidden)
        recovery.resume(restarted, "p")
        current = restarted.store.get_project_detail("p")
        assert current.view.code_accepted and current.view.current_snapshot == snapshot
        assert team.calls == [("dev", "writer"), ("qa", "second"), ("qa", "third"), ("final", "third")]
        assert (tmp_path / "src/qa.txt").read_text() == "test\n"
        report = current.view.latest_review
        assert report.author_models == ["writer", "second"] and report.model_identity.model == "third"
        assert report.reviewed_attempts[dev.order_id] == dev.attempt_id
        assert report.reviewed_attempts[qa.order_id] != qa.attempt_id
        original, independent = current.evidence
        assert original == before.evidence[0] and original.model_identity.model == "second"
        assert independent.model_identity.model == "third" and independent.attempt_id == report.reviewed_attempts[qa.order_id]
        assert report.criteria_statuses[0].evidence_ids == [independent.evidence_id]
        assert current.deliverables[:-1] == before.deliverables
        assert current.deliverables[-1].changed_files == [] and current.deliverables[-1].base_snapshot == snapshot
        assert [d["attempt_id"] for d in team.final_context["earlier_attempts"]] == [qa.attempt_id]
        first, second = [g for g in current.grants if g.order_id == qa.order_id]
        assert first.revoked_at and second.revoked_at and first.attempt_id != second.attempt_id
        assert set(second.allowed_tools) == cross_review.READ_ONLY_TOOLS and not second.write_scope
        assert second.allowed_commands == second.allowed_environments == []
        prior, latest = [e for e in current.events if e.actor == "qa" and e.event_type == "diff.audited"]
        assert prior.payload["attempt_files"] == latest.payload["changed_files"] == ["src/qa.txt"]
        assert not latest.payload["attempt_files"] and not current.external_operations
        assert recovery.pending_model_review(current, snapshot) is None


@pytest.mark.parametrize("fault", ["stale", "failed", "producer", "scope", "lease", "snapshot", "attempt", "spec",
                                   "audit", "finding", "identity", "observer", "blocked", "help", "approval", "external"])
def test_qa_writer_recheck_requires_unambiguous_complete_receipts(tmp_path, fault):
    team = Team(write_qa=True)
    pm = project(tmp_path, config(qa="second", pm="third"), team)
    with pm.store:
        detail = pm.store.get_project_detail("p")
        snapshot = detail.view.current_snapshot
        qa = detail.view.work_orders[-1]
        assert recovery.pending_model_review(detail, snapshot) == [qa]
        audit = next(e for e in detail.events if e.actor == "qa" and e.event_type == "diff.audited")
        if fault == "stale":
            detail.evidence[-1].stale = True
        elif fault == "failed":
            detail.evidence[-1].passed = False
        elif fault == "producer":
            detail.evidence[-1].produced_by = "dev"
        elif fault == "scope":
            qa.write_scope = detail.grants[-1].write_scope = ["src/elsewhere.txt"]
        elif fault == "lease":
            detail.grants[-1].revoked_at = ""
        elif fault == "snapshot":
            detail.deliverables[-1].result_snapshot = "changed"
        elif fault == "attempt":
            qa.attempt_id = "other"
        elif fault == "spec":
            detail.specs[-1].clauses[0].details = "different, same version"
        elif fault == "audit":
            audit.payload["attempt_files"] = []
        elif fault == "finding":
            audit.payload["finding"]["out_of_scope_files"] = ["src/qa.txt"]
        elif fault == "identity":
            detail.deliverables[0].model_identity = None
        elif fault == "observer":
            next(e for e in detail.events if e.actor == "qa" and e.event_type == "model.observed").actor = "dev"
        elif fault == "blocked":
            detail.view.latest_review.blocking_reasons.append("waiting for approval")
        elif fault == "help":
            detail.deliverables[0].unresolved_issues.append("needs help")
        elif fault == "approval":
            detail.view.pending_approvals.append(SimpleNamespace(work_order_id=qa.order_id))
        elif fault == "external":
            detail.external_operations.append(SimpleNamespace(work_order_id=qa.order_id,
                                                              status=m.ExternalOpStatus.CONFIRMED_FAILED))
        assert recovery.pending_model_review(detail, snapshot) is None
        assert team.calls == [("dev", "writer"), ("qa", "second")]


def test_qa_writer_cannot_hide_failed_tests_behind_model_reassignment(tmp_path):
    team = Team(write_qa=True, commands=("false",))
    pm = project(tmp_path, config(qa="second", pm="third"), team)
    with pm.store:
        detail = pm.store.get_project_detail("p")
        assert not detail.view.code_accepted and not detail.evidence[0].passed
        assert detail.view.latest_review.criteria_statuses[0].status == "failed"
        assert recovery.pending_model_review(detail, detail.view.current_snapshot) is None


def test_missing_named_security_review_is_not_a_qa_self_review_checkpoint(tmp_path):
    team = Team(write_qa=True)
    pm = project(tmp_path, config(qa="second", pm="third"), team, verifier="security")
    with pm.store:
        detail = pm.store.get_project_detail("p")
        assert not detail.view.code_accepted and team.calls[-1] == ("final", "third")
        assert recovery.pending_model_review(detail, detail.view.current_snapshot) is None


def test_qa_writer_does_not_lose_the_audited_version_if_gateway_falls_back_to_an_author(tmp_path):
    team = Team(write_qa=True)
    pm = project(tmp_path, config(qa="second", pm="third"), team)
    with pm.store:
        before = pm.store.get_project_detail("p")
        qa = before.view.work_orders[-1]
        team.actual["qa"] = "writer"
        recovery.resume(pm, "p")
        declined = pm.store.get_project_detail("p")
        assert declined.view.status == "blocked" and not declined.view.code_accepted
        assert declined.deliverables == before.deliverables and declined.evidence == before.evidence
        assert declined.grants[-1].reason == "blocked" and declined.grants[-1].revoked_at
        assert declined.grants[-1].write_scope == [] and declined.grants[-1].allowed_commands == []
        assert recovery.pending_model_review(declined, before.view.current_snapshot) == [qa]
        team.actual.clear()
        recovery.resume(pm, "p")
        assert pm.get_status("p").code_accepted
        assert team.calls == [("dev", "writer"), ("qa", "second"), ("qa", "third"), ("qa", "third"), ("final", "third")]
        assert team.reports == ["dev", "qa", "qa"]


def test_recheck_authorization_is_revalidated_before_execution(tmp_path):
    team = Team(write_qa=True)
    pm = project(tmp_path, config(qa="second", pm="third"), team)
    with pm.store:
        detail = pm.store.get_project_detail("p")
        retry = recovery.pending_model_review(detail, detail.view.current_snapshot)
        retry[0].read_scope = ["src/unrelated.txt"]
        with pytest.raises(WorkspaceChangedError):
            recovery.retry_model_review(pm, detail, retry)
        assert pm.store.list_events("p") == detail.events and len(team.calls) == 2


def test_recheck_cannot_inherit_previous_audit_for_an_actual_change(tmp_path, monkeypatch):
    team = Team(write_qa=True)
    pm = project(tmp_path, config(qa="second", pm="third"), team)
    with pm.store:
        run = pm.runner.run_member_execution

        def unexpected_change(**kwargs):
            result = run(**kwargs)
            (tmp_path / "src/qa.txt").write_text("changed outside the agent\n")
            return result

        monkeypatch.setattr(pm.runner, "run_member_execution", unexpected_change)
        with pytest.raises(WorkspaceChangedError):
            recovery.resume(pm, "p")
        current = pm.store.get_project_detail("p")
        assert not current.view.code_accepted and current.view.work_orders[-1].status == "blocked"
        audit = next(e for e in reversed(current.events) if e.event_type == "diff.audited")
        assert audit.payload["attempt_files"] == audit.payload["finding"]["out_of_scope_files"] == ["src/qa.txt"]
        assert recovery.pending_model_review(current, current.view.current_snapshot) is None
        assert team.calls[-1] == ("qa", "third")


@pytest.mark.parametrize("wrong", ["spec_version", "order_id", "attempt_id", "snapshot_hash", "artifact_version",
                                    "criterion_fingerprints", "model_identity", "produced_by", "role_id", "stale"])
def test_proofs_are_bound_to_the_current_attempt_version_actor_artifact_and_model(tmp_path, wrong):
    pm = project(tmp_path, config(qa="reviewer"))
    with pm.store:
        detail = pm.store.get_project_detail("p")
        check, = detail.evidence
        author = cross_review.Authors()
        author.include(detail.deliverables[0].model_identity)
        context = detail.specs[-1], detail.view.work_orders, detail.deliverables, detail.view.current_snapshot, author
        assert cross_review.review_evidence([check], *context) == [check]
        update = {"stale": True, "model_identity": detail.deliverables[0].model_identity,
                  "spec_version": 2, "criterion_fingerprints": {}}.get(wrong, "other")
        assert not cross_review.review_evidence([check.model_copy(update={wrong: update})], *context)
        with pytest.raises(OrchestratorError):
            pm.store.save_evidence(check.model_copy(update={"passed": False}))
        assert pm.store.list_evidence("p") == [check]


def test_named_or_missing_verifier_cannot_be_replaced_by_another_qa(tmp_path):
    pm = project(tmp_path, config(qa="reviewer"), reviewers=("qa-assigned", "qa-other"), verifier="qa-assigned")
    with pm.store:
        detail = pm.store.get_project_detail("p")
        assigned, other = detail.evidence
        assert detail.view.latest_review.criteria_statuses[0].evidence_ids == [assigned.evidence_id]
        criterion = detail.specs[0].acceptance_criteria[0]
        assert not verified_by(criterion, detail.view.work_orders, pm.registry, [other])
        criterion.verifiable_by = "qa-removed"
        assert not verified_by(criterion, detail.view.work_orders, pm.registry, [other])


def test_cli_review_cannot_replay_writes_or_bypass_a_web_confirmation(tmp_path, monkeypatch):
    pm = project(tmp_path, config(), native=True)
    pm.store.close()
    team = Team()
    monkeypatch.setattr(cli, "create_orchestrator", lambda *a, **kw: create_orchestrator(*a, llm=team, **kw))
    args = ["review", "p", "--workspace", str(tmp_path), "--review-model", "reviewer"]
    assert cli.main(args) == 0
    assert team.calls == [("qa", "reviewer"), ("final", "reviewer")]
    with pytest.raises(SystemExit):
        cli.main(args)


def test_transport_metadata_and_strict_schema_do_not_trust_generated_identity():
    calls = []

    def create(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(model="gateway/writer-2025-02-03", choices=[SimpleNamespace(
            message=SimpleNamespace(content='{"answer":"ok"}', tool_calls=[]))])

    class Reply(m.StrictModel):
        answer: str

    sdk = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    api = OpenAICompatibleClient(OpenAIConfig(api_key="dummy", model="alias"), client=sdk)
    session = cross_review.ReviewSession(m.RoleHarnessBinding(backend="custom_api", model="alias"))
    with session.active():
        api.complete_json([], Reply)
        api.chat_with_tools([], [])
    assert len(calls) == 2 and session.identity.model == "gateway/writer-2025-02-03"
    assert cross_review.identity_keys(session.identity) == {"writer", "alias"}
    for schema in [output_schema(m.ReviewReport), _export_strict_schema(m.ReviewReport)]:
        assert not {"author_models", "model_identity", "reviewed_attempts", "execution_complete"}.intersection(schema["properties"])
        assert "assurance" not in schema["$defs"]["CriterionStatus"]["properties"]


@pytest.mark.parametrize(("requested", "display"), [
    ("gemini-neon", "Google Gemini 4 Neon (High)"),
    ("openai/gpt-5.4", "Codex:GPT-5.4-20261218 (Fast)"),
    ("anthropic/claude-sonnet-4-6", "Claude 4.6 Sonnet (Thinking)"),
])
def test_catalog_display_names_cannot_disguise_an_author(requested, display):
    assert cross_review.model_key(requested) == cross_review.model_key(display) != ""


@pytest.mark.parametrize("backend", ["codex", "antigravity"])
def test_local_rpc_uses_engine_selected_model(backend, tmp_path):
    replies = {
        "initialize": {"protocolVersion": 1},
        "thread/start": {"thread": {"id": "x"}, "model": "actual", "sandbox": {"type": "readOnly"},
                         "approvalPolicy": "never"},
        "session/new": {"sessionId": "x", "models": {"currentModelId": "actual"}, "modes": {"currentModeId": "plan"}},
    }
    rpc = SimpleNamespace(call=lambda method, params: replies[method], send=lambda **kwargs: None)
    session = cross_review.ReviewSession(m.RoleHarnessBinding(backend=backend))
    with session.active():
        if backend == "codex":
            harness_rpc._start_codex(rpc, tmp_path, False, None)
        else:
            harness_rpc._start_acp(rpc, tmp_path, False, None, None)
    assert session.identity.model == "actual" and session.identity.source == "runtime"


@pytest.mark.parametrize("wide", [False, True])
def test_two_models_can_cross_review_disjoint_read_only_scopes_but_never_their_own_files(tmp_path, wide):
    team = Team()
    paths = ["src/label.txt", "src/1.txt"]
    scopes = ([paths[0], paths[1]] if wide else [paths[0]], [paths[1]])
    pm = project(tmp_path, config(other="second", qa_left="second", qb="writer", pm="third"), team,
                 writers=("dev", "other"), reviewers=("qa_left", "qb"), verifier="qa_left", scopes=scopes)
    with pm.store:
        view = pm.get_status("p")
        assert view.code_accepted
        assert team.calls[-3:] == [("qa_left", "third" if wide else "second"), ("qb", "writer"), ("final", "third")]
        for name, cid, scope in zip(("qa_left", "qb"), ("A", "B"), scopes):
            data = team.inputs[name]
            assert data["work_order"]["criteria_ids"] == [cid]
            assert {patch["path"] for patch in data["changeset"]["patches"]} == set(scope)
            assert "private_handoffs" not in data["context_notes"]
        assert {patch["path"] for patch in team.final_context["changeset"]["patches"]} == set(paths)
        assert all(c.assurance == "independent" for c in view.latest_review.criteria_statuses)


def test_both_writers_can_check_the_other_file_but_neither_can_finalize_the_combined_patch(tmp_path):
    team = Team()
    pm = project(tmp_path, config(other="second", qa_left="second", qb="writer"), team,
                 writers=("dev", "other"), reviewers=("qa_left", "qb"), verifier="qa_left",
                 scopes=(["src/label.txt"], ["src/1.txt"]))
    with pm.store:
        view = pm.get_status("p")
        assert not view.code_accepted and "PM 终审" in view.latest_review.summary
        assert team.calls[-2:] == [("qa_left", "second"), ("qb", "writer")]
        saved = pm.store.get_project_detail("p")
        no_qa = FeatureSettings.full().model_copy(update={"qa_enabled": False})
        assert recovery.resolve_resume(saved, pm.workspace, features=no_qa) is None
        pm.runner.harness_config = config(other="second", qa_left="second", qb="writer", pm="third")
        recovery.resume(pm, "p")
        assert pm.get_status("p").code_accepted
        assert team.calls[-2:] == [("qb", "writer"), ("final", "third")]


def test_previous_attempts_retain_authors_but_are_not_current_deliveries(tmp_path):
    team = Team()
    pm = project(tmp_path, config(), team)
    with pm.store:
        brief, spec = pm._context("p")
        dev, qa = pm._active_orders("p")
        old = dev.attempt_id
        team.content = "updated-again\n"
        pm.runner.harness_config = config(default="new-writer", qa="writer", pm="reviewer")
        pm._execute(spec, dev)
        pm._execute(spec, qa)
        result = pm._review(brief, spec, pm._active_orders("p"))
        assert result.code_accepted and set(result.author_models) == {"writer", "new-writer"}
        assert team.calls[-2:] == [("qa", "reviewer"), ("final", "reviewer")]
        assert {d["attempt_id"] for d in team.final_context["deliverables"]} == {dev.attempt_id, qa.attempt_id}
        assert [d["attempt_id"] for d in team.final_context["earlier_attempts"]] == [old]


def test_interrupted_writer_has_no_delivery_but_remains_an_author_after_replanning(tmp_path):
    class Interrupted(Team):
        def complete_json(self, messages, schema, **kwargs):
            if schema.__name__ == "_ExecutionReport":
                raise OrchestratorError("lost after writing")
            return super().complete_json(messages, schema, **kwargs)

    pm = project(tmp_path, config(), Interrupted())
    with pm.store:
        assert not pm.store.list_deliverables("p") and (tmp_path / "src/label.txt").read_text() == "save\n"
        brief, spec = pm._context("p")
        team = Team()
        team.content = "next-version\n"
        pm.runner.llm = team
        pm.runner.harness_config = config(default="second", qa="writer", pm="third")
        pm._create_orders(brief, spec, brief.selected_members)
        pm._advance(brief, spec)
        view = pm.get_status("p")
        assert view.code_accepted and set(view.latest_review.author_models) == {"writer", "second"}
        assert team.calls[-2:] == [("qa", "third"), ("final", "third")]


def test_cross_backend_alias_blocked_before_external_model_can_be_invoked(tmp_path):
    settings = config(default="openai/gpt-4o")
    settings.role_bindings["qa"] = m.RoleHarnessBinding(backend="codex", model="GPT-4o-2024-08-06")
    pm = project(tmp_path, settings)
    with pm.store:
        assert not pm.get_status("p").code_accepted
        assert "独立模型" in pm.get_status("p").latest_review.summary
        assert not any(e.event_type == "harness.activity" and e.payload.get("backend") == "codex"
                       for e in pm.store.list_events("p"))


@pytest.mark.parametrize("route", ["dedicated", "fallback", "pm_only"])
def test_web_resume_probes_selected_codex_before_any_reviewer_runs(tmp_path, monkeypatch, route):
    from fastapi.testclient import TestClient
    from pm_orchestrator import server

    team = Team()
    if route == "pm_only":
        team.actual["final"] = "writer"
    pm = project(tmp_path, config(qa="reader" if route == "pm_only" else "writer"), team,
                 reviewers=("qa-instance",), verifier="qa-instance")
    settings = config(qa="reader", pm="other")
    independent = m.RoleHarnessBinding(backend="codex", model="independent")
    if route == "fallback":
        settings = config(review="WRITER", pm="writer", **{"qa-instance": "writer"})
        settings.role_bindings["qa"] = independent
    else:
        settings.role_bindings["review"] = independent
    with pm.store:
        pm.store.set_project_meta("p", harness_config=settings)
        before = pm.store.get_project_detail("p")
        assert len(recovery.pending_model_review(before, before.view.current_snapshot)) == (0 if route == "pm_only" else 1)
    monkeypatch.delenv("PM_AUTH_TOKEN", raising=False)
    monkeypatch.setattr(server, "codex_sandbox", lambda: False)
    monkeypatch.setattr(server, "probe_codex", lambda: pytest.fail("must reject before starting the job"))
    with TestClient(server.create_app(tmp_path)) as client:
        response = client.post("/api/projects/p/resume", json={"sync": True})
        assert response.status_code == 409 and "Codex 沙箱" in response.json()["detail"]
        after = client.get("/api/projects/p").json()
        assert after["resume_available"] and after["view"]["status"] == "blocked"
        assert len(after["grants"]) == len(before.grants) and len(after["events"]) == len(before.events)


@pytest.mark.parametrize("unused", ["pm", "qa", "review"])
def test_web_resume_does_not_probe_unused_or_same_author_codex(tmp_path, monkeypatch, unused):
    from fastapi.testclient import TestClient
    from pm_orchestrator import server

    pm = project(tmp_path, config())
    settings = config(qa="reader", review="reviewer")
    settings.role_bindings[unused] = m.RoleHarnessBinding(backend="codex", model="writer-2026-08-01")
    with pm.store:
        pm.store.set_project_meta("p", harness_config=settings)
    monkeypatch.delenv("PM_AUTH_TOKEN", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "offline")
    unexpected = lambda: pytest.fail("Codex is not a selected route")
    monkeypatch.setattr(server, "codex_sandbox", unexpected)
    monkeypatch.setattr(server, "probe_codex", unexpected)
    monkeypatch.setattr("pm_orchestrator.harnesses.codex_sandbox", unexpected)
    team = Team()
    team.client = SimpleNamespace(close=lambda: None)
    monkeypatch.setattr(server, "OpenAICompatibleClient", lambda config: team)
    with TestClient(server.create_app(tmp_path)) as client:
        response = client.post("/api/projects/p/resume", json={"sync": True})
        assert response.status_code == 200 and response.json()["view"]["code_accepted"]
        assert team.calls == [("qa", "reviewer" if unused == "qa" else "reader"),
                              ("final", "reader" if unused == "review" else "reviewer")]


@pytest.mark.parametrize("probe", [False, None])
def test_cli_review_failed_sandbox_preserves_configuration_and_checkpoint(tmp_path, monkeypatch, capsys, probe):
    from pm_orchestrator.state import StateStore

    pm = project(tmp_path, config(), native=True)
    with pm.store:
        before = pm.store.get_project_detail("p")
    monkeypatch.setattr("pm_orchestrator.harnesses.codex_sandbox", lambda: probe)
    monkeypatch.setattr("pm_orchestrator.harnesses._binary", lambda name: None)
    with pytest.raises(SystemExit):
        cli.main(["review", "p", "--workspace", str(tmp_path), "--review-backend", "codex", "--review-model", "other"])
    assert ("Codex 沙箱" if probe is False else "未检测到 Codex CLI") in capsys.readouterr().err
    with StateStore(tmp_path / ".pm-agent/state.db") as store:
        after = store.get_project_detail("p")
        assert after.events == before.events and after.grants == before.grants
        assert after.harness_config == before.harness_config
        assert recovery.pending_model_review(after, before.view.current_snapshot, native=True)


@pytest.mark.parametrize("qa", ["writer", "independent"])
def test_first_candidate_checks_actual_route_before_codex_gets_files(tmp_path, monkeypatch, qa):
    from pm_orchestrator import harnesses

    monkeypatch.setattr(harnesses, "codex_sandbox", lambda: False)
    monkeypatch.setattr(harnesses.CodexHarnessRunner, "_invoke", lambda *a, **kw: pytest.fail("unsafe Codex call"))
    settings = config(qa=qa)
    settings.role_bindings["review"] = m.RoleHarnessBinding(backend="codex", model="third")
    team = Team()
    pm = project(tmp_path, settings, team)
    with pm.store:
        detail = pm.store.get_project_detail("p")
        assert not detail.view.code_accepted and "Codex 沙箱" in detail.view.latest_review.summary
        assert recovery.pending_model_review(detail, detail.view.current_snapshot) is not None
        assert team.calls == [("dev", "writer")] + ([] if qa == "writer" else [("qa", qa)])


def test_direct_plan_defers_qa_preflight_until_the_author_is_known(tmp_path, monkeypatch):
    from pm_orchestrator import conversation, harnesses

    monkeypatch.setattr(harnesses, "codex_sandbox", lambda: pytest.fail("QA must skip the author route"))
    settings = config(review="reader")
    settings.role_bindings["qa"] = m.RoleHarnessBinding(backend="codex", model="writer")
    team = Team()
    (tmp_path / "src").mkdir()
    (tmp_path / "src/label.txt").write_text("submit\n")
    pm = create_orchestrator(tmp_path, llm=team, harness_config=settings, features=FeatureSettings.full())
    with pm.store:
        before = pm.workspace.compute_snapshot()
        pm.store.create_project("p", "update", before, harness_config=settings, workspace_path=str(tmp_path))
        plan = m.DraftPlan(revision=1, token="ok", snapshot=before, content="update", write_scope=["src"])
        pm.store.save_workflow("p", m.Workflow(mode="execute", revision=1, plan=plan))
        brief = m.RequirementBrief(project_id="p", summary="update", user_request="update", selected_members=[
            dict(role_id="implementer", instance_id="dev", rationale="edit", write_scope=["src/label.txt"]),
            dict(role_id="qa", instance_id="qa", rationale="verify", read_only=True)],
            acceptance_criteria=[dict(id="A", description="new label", verifiable_by="qa")])
        monkeypatch.setattr(pm.runner, "run_pm_intake", lambda **kw: brief)
        conversation.execute(pm, "p", plan)
        assert pm.get_status("p").code_accepted
        assert team.calls == [("dev", "writer"), ("qa", "reader"), ("final", "reader")]


@pytest.mark.parametrize("phase", ["orders", "qa_recheck", "rework"])
def test_verifier_only_resume_uses_author_aware_routes_in_other_phases(tmp_path, phase):
    pm = project(tmp_path, config())
    with pm.store:
        detail = pm.store.get_project_detail("p")
        dev, qa = detail.view.work_orders
        plan = recovery.ResumePlan(phase, [qa])
        if phase == "rework":
            plan = recovery.ResumePlan(phase, [dev, qa], repair=recovery.ReworkPlan(reverify={qa.order_id}))
        settings = config(qa="reader")
        pm.runner.harness_config = detail.harness_config = settings
        settings.role_bindings["review"] = m.RoleHarnessBinding(backend="codex", model="other")
        assert recovery.resume_backends(pm.store, pm.runner, detail, plan) == {"custom_api", "codex"}
        settings.role_bindings["review"].model = "writer"
        settings.role_bindings["dev"] = m.RoleHarnessBinding(backend="codex", model="unused")
        assert recovery.resume_backends(pm.store, pm.runner, detail, plan) == {"custom_api"}


def test_sandbox_is_checked_again_under_the_workspace_lock_without_consuming_retry(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from pm_orchestrator import server

    pm = project(tmp_path, config())
    settings = config()
    settings.role_bindings["review"] = m.RoleHarnessBinding(backend="codex", model="reader")
    with pm.store:
        pm.store.set_project_meta("p", harness_config=settings)
        before = pm.store.get_project_detail("p")
    monkeypatch.delenv("PM_AUTH_TOKEN", raising=False)
    monkeypatch.setattr(server, "codex_sandbox", lambda: True)
    monkeypatch.setattr(server, "probe_codex", lambda: SimpleNamespace(available=True, authenticated=True))
    monkeypatch.setattr("pm_orchestrator.harnesses.codex_sandbox", lambda: False)
    with TestClient(server.create_app(tmp_path)) as client:
        response = client.post("/api/projects/p/resume", json={"sync": True})
        response.raise_for_status()
        after = response.json()
        assert after["resume_available"] and after["view"]["status"] == "blocked"
        assert "Codex 沙箱" in after["messages"][-1]["content"]
        assert len(after["grants"]) == len(before.grants) and len(after["events"]) == len(before.events)
