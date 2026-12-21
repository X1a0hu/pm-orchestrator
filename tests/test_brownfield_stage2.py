"""Stage 2: real workspace, policy, runner, SQLite and orchestration; only the LLM is scripted."""

import hashlib
import json
import sqlite3

import pytest

from pm_orchestrator import models as m
from pm_orchestrator.interfaces import LLMChatResponse, OrchestratorError, PolicyViolationError, ToolCallRequest
from pm_orchestrator.orchestrator import create_orchestrator
from pm_orchestrator.state import StateStore
from pm_orchestrator.workspace import WorkspaceManager
from test_full_stack_e2e import SCRIPTED_MODELS, _ContractScenarioLLM


def test_controlled_move_and_delete(tmp_path):
    ws = WorkspaceManager(tmp_path)
    scope = ["src/**"]
    a, b = "src/a", "src/b"
    ws.write_file(a, "old\n", write_scope=scope)
    ws.write_file(b, "target\n", write_scope=scope)
    for endpoint in (a, b):
        with pytest.raises(PolicyViolationError):
            ws.move_file(a, b, overwrite=True, write_scope=[endpoint])
        with pytest.raises(PolicyViolationError):
            ws.move_file(a, b, overwrite=True, write_scope=scope, shared_file_owners={endpoint: "other"})
    with pytest.raises(PolicyViolationError):
        ws.delete_file(a, write_scope=scope, shared_file_owners={a: "other"})
    with pytest.raises(OrchestratorError, match="Stale move"):
        ws.move_file(a, b, overwrite=True, expected_sha256="bad", write_scope=scope)
    with pytest.raises(OrchestratorError, match="Stale delete"):
        ws.delete_file(a, expected_sha256="bad", write_scope=scope)
    for dst in (a, b):
        with pytest.raises(OrchestratorError):
            ws.move_file(a, dst, write_scope=scope)
    digest = hashlib.sha256(b"old\n").hexdigest()
    base = {a: digest, b: hashlib.sha256(b"target\n").hexdigest()}
    assert ws.move_file(a, b, overwrite=True, expected_sha256=digest, write_scope=scope)["sha256"] == digest
    deleted, replaced = ws.build_changeset(base).patches
    assert deleted.change_type == "deleted" and "-old" in deleted.unified_diff
    assert "-target" in replaced.unified_diff and "+old" in replaced.unified_diff
    assert ws.delete_file(b, write_scope=scope, expected_sha256=digest)["before_sha256"] == digest
    assert "-old" in ws.build_changeset({b: digest}).patches[0].unified_diff
    with pytest.raises(OrchestratorError):
        ws.delete_file(b, write_scope=scope)


def test_reject_alias_directory_and_sensitive_paths(tmp_path):
    ws = WorkspaceManager(tmp_path)
    (tmp_path / "file").write_text("content")
    (tmp_path / "link").symlink_to("file")
    (tmp_path / "hard").hardlink_to(tmp_path / "file")
    (tmp_path / "dir").mkdir()
    (tmp_path / "source").write_text("safe")
    for name in ("link", "hard", "file", "dir", ".env", ".git/info", ".pm-agent/data"):
        with pytest.raises(PolicyViolationError):
            ws.delete_file(name, write_scope=["**"])
        with pytest.raises(PolicyViolationError):
            ws.move_file("source", name, overwrite=True, write_scope=["**"])
        with pytest.raises(PolicyViolationError):
            ws.move_file(name, "new", write_scope=["**"])


def test_execution_only(tmp_path):
    pm = create_orchestrator(tmp_path, llm=_ContractScenarioLLM())
    tools = {"move_file", "delete_file"}
    for role in ("architect", "implementer"):
        assert tools <= set(pm.policy.resolve_effective_tools(pm.registry.get(role), m.Phase.EXECUTION))
    qa = pm.registry.get("qa").model_copy(deep=True)
    qa.requested_tools_by_phase[m.Phase.VERIFICATION].extend(tools)
    assert not tools.intersection(pm.policy.resolve_effective_tools(qa, m.Phase.VERIFICATION))
    assert all(not tools.intersection(names) for phase, names in pm.policy.config.allowed_tools_by_phase.items()
               if phase != m.Phase.EXECUTION)


AC2 = m.AcceptanceCriterion(id="AC2", description="new behavior", verifiable_by="qa")
UPDATED = m.AcceptanceCriterion(id="AC1", description="changed behavior", verifiable_by="qa")


class RefactorLLM(_ContractScenarioLLM):
    def __init__(self):
        super().__init__()
        self.contract = m.PreservationContract(preserved_interfaces=["result"], baseline_checks=["test -f backend/old"],
                                              regression_checks=["test -f backend/new"])
        self.static = False
        self.delta = {}
        self.contexts = []

    def complete_json(self, messages, schema, **kwargs):
        data = json.loads(messages[-1]["content"])
        if schema is m.IncrementalPlan:
            return schema(feedback=data["feedback"], summary="iterate", affected_roles=data["brief"]["selected_members"][:1],
                          **self.delta)
        result = super().complete_json(messages, schema, **kwargs)
        if schema is m.UnifiedSpec:
            result.preservation_contract = self.contract
            result.contract_paths = ["backend/old", "backend/new", "backend/remove"]
        if schema is m.ReviewReport:
            self.contexts.append(data["latest_baseline"])
            result.review_id = f"review-{result.spec_version}"
            result.criteria_statuses = [m.CriterionStatus(criterion_id=c["id"], status="verified")
                                        for c in data["spec"]["acceptance_criteria"]]
        return result

    def chat_with_tools(self, messages, tools, **kwargs):
        data = json.loads(messages[1]["content"])
        order = data.get("work_order")
        if not order or len(messages) > 2:
            return LLMChatResponse(content="done")
        calls = []
        if order["role_id"] == "qa":
            self.contexts.append(data["latest_baseline"])
            calls = ([("read_file", {"relative_path": "backend/new"})] if self.static else
                     [("run_command", {"command": "test -f backend/new"})])
        elif order["instance_id"] == "implementer-backend" and order["spec_version"] == 2:
            calls = [("move_file", {"source_path": "backend/old", "destination_path": "backend/new"}),
                     ("delete_file", {"relative_path": "backend/remove"})]
        return LLMChatResponse(tool_calls=[ToolCallRequest(id=name, name=name, arguments=args) for name, args in calls])


@pytest.fixture
def pm(tmp_path):
    (tmp_path / "backend").mkdir()
    for name in ("old", "remove"):
        (tmp_path / "backend" / name).write_text("original\n")
    system = create_orchestrator(tmp_path, llm=RefactorLLM(), harness_config=SCRIPTED_MODELS)
    yield system
    system.store.close()


def start(pm):
    return pm.start_project("preserve result", project_id="p", change_intent=m.ChangeIntent.REFACTOR)


@pytest.mark.parametrize("contract", [None, m.PreservationContract(baseline_checks=["true"])])
def test_contract_required(pm, contract):
    pm.runner.llm.contract = contract
    assert start(pm).status == "waiting_user"
    assert "preservation_contract" in pm.store.get_latest_spec("p").blocked_reason
    assert not pm.store.list_work_orders("p")


@pytest.mark.parametrize("check,passed", [("test -f backend/old", True), ("test -f backend/new", False)])
def test_refactoring_flow(pm, check, passed):
    llm = pm.runner.llm
    llm.contract.baseline_checks = [check]
    before = pm.workspace.compute_snapshot()
    view = start(pm)
    assert view.status == "completed"
    detail = pm.store.get_project_detail("p")
    run, = detail.baseline_runs
    assert run.snapshot_hash == before != view.current_snapshot
    baseline, = (g for g in detail.grants if g.order_id == run.run_id)
    assert baseline.revoked_at and baseline.attempt_id == run.commands[0].attempt_id
    assert baseline.allowed_commands == [check] and baseline.allowed_environments == ["isolated"]
    assert baseline.allowed_tools == ["run_command"] and not baseline.write_scope
    assert run.passed is passed and run.commands[0].exit_code == int(not passed)
    assert [ctx["run_id"] for ctx in llm.contexts] == [run.run_id, run.run_id]
    evidence, = detail.evidence
    assert evidence.snapshot_hash == view.current_snapshot and evidence.spec_version == 2
    assert evidence.check_kind == "command_verification" and evidence.commands[0].exit_code == 0
    assert evidence.criterion_fingerprints == {"AC1": m.criterion_fingerprint(detail.brief.acceptance_criteria[0])}
    assert any(e.event_type == "baseline.completed" for e in detail.events)
    finding = next(e.payload["finding"] for e in detail.events if e.event_type == "diff.audited"
                   and e.actor == "implementer-backend")
    assert finding["touched_contract_files"] == sorted(detail.specs[-1].contract_paths)
    assert "qa" in finding["triggered_roles"]


def test_static_qa_and_passing_baseline_are_not_regression_proof(pm):
    pm.runner.llm.static = True
    view = start(pm)
    assert pm.store.list_baseline_runs("p")[0].passed
    check, = pm.store.list_evidence("p")
    assert check.check_kind == "static_inspection" and check.passed
    assert not view.code_accepted and view.latest_review.criteria_statuses[0].status == "unverified"


def test_guarded_baseline_and_mutation(pm, tmp_path):
    pm.runner.llm.contract.baseline_checks = ["printenv > denied", "touch changed", "touch skipped"]
    assert start(pm).status == "blocked"
    run, = pm.store.list_baseline_runs("p")
    assert not run.passed and "ApprovalRequiredError" in run.summary and "mutated" in run.summary
    assert not (tmp_path / "denied").exists() and not (tmp_path / "skipped").exists()
    assert not pm.store.list_work_orders("p") and not pm.store.list_evidence("p")


def test_same_snapshot_semantic_mismatch_at_review(pm):
    assert start(pm).status == "completed"
    brief, spec = pm._context("p")
    original = spec.acceptance_criteria[0]
    equivalent = original.model_copy(update={"verifiable_by": " QA ", "description": original.description + " "})
    assert m.criterion_fingerprint(original) == m.criterion_fingerprint(equivalent)
    assert m.criterion_fingerprint(original) != m.criterion_fingerprint(UPDATED)
    spec.acceptance_criteria = [UPDATED]
    report = pm._review(brief, spec, pm._active_orders("p"))
    assert report.criteria_statuses[0].status == "unverified"
    assert not report.code_accepted


def test_multi_round_delta_and_history(pm, tmp_path):
    initial = start(pm)
    assert initial.status == "completed"
    llm = pm.runner.llm
    llm.delta = {"added_criteria": [AC2], "affected_criteria_ids": ["AC2"]}
    for version, delta, expected in [
        (3, llm.delta, ["AC1", "AC2"]),
        (4, {"updated_criteria": [UPDATED], "affected_criteria_ids": ["AC1"]}, ["AC1", "AC2"]),
        (5, {"deprecated_criteria_ids": ["AC1"]}, ["AC2"]),
    ]:
        llm.delta = delta
        view = pm.iterate("p", f"change {version}")
        assert view.status == "completed" and view.current_spec_version == version
        assert initial.current_snapshot == view.current_snapshot
        qa, = [o for o in view.work_orders if o.role_id == "qa" and o.spec_version == version]
        assert sorted(qa.criteria_ids) == expected
        spec = pm.store.get_latest_spec("p")
        assert spec.acceptance_criteria == pm.store.get_brief("p").acceptance_criteria
        assert spec.status == m.SpecStatus.LOCKED
        assert len(pm.store.list_evidence("p", only_fresh=True)) == 1
        assert all(e.stale for e in pm.store.list_evidence("p")[:-1])
    pm.store.save_brief(pm.store.get_brief("p"))
    with StateStore(tmp_path / ".pm-agent/state.db") as store:
        revisions = store.list_brief_revisions("p")
        assert len(revisions) == 4
        assert revisions[0].acceptance_criteria[0] != UPDATED
        assert revisions[1].acceptance_criteria == [revisions[0].acceptance_criteria[0], AC2]
        assert revisions[2].acceptance_criteria == [UPDATED, AC2]
        assert revisions[3].acceptance_criteria == [AC2]
        assert [p.iteration for p in store.list_proposals("p") if p.instance_id == "implementer-backend"] == [1, 2, 3, 4]
        assert [r.spec_version for r in store.list_baseline_runs("p")] == [2, 3, 4, 5]


@pytest.mark.parametrize("delta", [
    {"added_criteria": [UPDATED]}, {"added_criteria": [AC2, AC2]}, {"updated_criteria": [AC2]},
    {"deprecated_criteria_ids": ["AC2"]}, {"deprecated_criteria_ids": ["AC1"]},
    {"updated_criteria": [UPDATED], "deprecated_criteria_ids": ["AC1"]},
])
def test_invalid_delta_leaves_accepted_project_intact(pm, delta):
    assert start(pm).code_accepted
    pm.runner.llm.delta = delta
    with pytest.raises(OrchestratorError):
        pm.iterate("p", "invalid")
    assert pm.get_status("p").code_accepted
    assert len(pm.store.list_brief_revisions("p")) == 1
    assert not any(e.event_type == "iteration.planned" for e in pm.store.list_events("p"))


def test_migrate_legacy_proposals_and_brief(pm, tmp_path):
    assert start(pm).status == "completed"
    db_path = tmp_path / ".pm-agent/state.db"
    original = pm.store.list_proposals("p")
    with sqlite3.connect(db_path) as db:
        db.executescript("""
            DROP TABLE brief_revisions;
            ALTER TABLE proposals RENAME TO current_proposals;
            CREATE TABLE proposals (
                project_id TEXT NOT NULL REFERENCES projects, data TEXT NOT NULL,
                round_number INTEGER AS (json_extract(data, '$.round_number')),
                instance_id TEXT AS (json_extract(data, '$.instance_id')),
                UNIQUE(project_id, round_number, instance_id));
            INSERT INTO proposals(project_id,data)
                SELECT project_id,json_remove(data,'$.iteration') FROM current_proposals;
            DROP TABLE current_proposals;
        """)
    with StateStore(db_path) as store:
        assert store.list_proposals("p") == original
        assert store.list_brief_revisions("p") == [store.get_brief("p")]
        updated = original[0].model_copy(update={"design_summary": "clarified"})
        store.save_proposal("p", updated)
        store.save_proposal("p", updated.model_copy(update={"iteration": 2}))
    with StateStore(db_path) as reopened:
        rows = reopened.list_proposals("p")
        assert len(rows) == len(original) + 1
        assert rows[0] == updated and rows[-1].iteration == 2
