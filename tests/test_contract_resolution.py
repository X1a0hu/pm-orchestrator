"""Targeted PM contract amendments, using only local model doubles."""

import json
from unittest.mock import Mock

import pytest
from pydantic import ValidationError

from pm_orchestrator import models as m
from pm_orchestrator.agent_runner import AgentRunner
from pm_orchestrator.cli import DemoRunner
from pm_orchestrator.harnesses import RoutingAgentRunner, _export_strict_schema, _structured
from pm_orchestrator.interfaces import OrchestratorError
from pm_orchestrator.registry import RoleRegistry
from pm_orchestrator.resolution import Resolution, apply_resolution, related_contract_ids


@pytest.fixture
def contract():
    runner = DemoRunner("contract", None, None)
    brief = runner.run_pm_intake(project_id="p", user_request="List", available_roles=[], workspace_files=[])
    spec = runner.run_pm_synthesize_spec(brief=brief, proposals=[])
    spec.status, spec.blocked_reason = m.SpecStatus.BLOCKED, "Resolve response convention"
    clause = spec.clauses[0]
    clause.details = "See contract C-10."
    spec.clauses.append(clause.model_copy(deep=True, update={"clause_id": "S2", "details": "See C-1."}))
    spec.contracts[0].contract_id = "C-10"
    spec.contracts.append(spec.contracts[0].model_copy(deep=True, update={"contract_id": "C-1"}))
    return brief, spec


def test_resolution_corrects_one_example_and_adds_case_without_overwriting_old_spec(contract):
    _, spec = contract
    original = spec.model_copy(deep=True)
    error = spec.contracts[0].examples[1]
    fixed = error.model_copy(update={"notes": "Only when the resource is absent"})
    extra = error.model_copy(update={"name": "Timeout", "expected_output": {"status": 408}})
    resolution = Resolution(summary="Define response precedence",
                            contracts=[dict(contract_id="C-10", examples=[fixed, extra])])
    assert related_contract_ids(spec, {"S1"}) == {"C-10"}
    revised = apply_resolution(spec, resolution, {"S1"})
    assert spec == original
    assert revised.version == 2 and revised.status == m.SpecStatus.REVIEWING
    assert revised.revision_reason == resolution.summary and not revised.blocked_reason
    assert revised.contracts[0].examples == [spec.contracts[0].examples[0], fixed, extra]
    assert revised.contracts[1] == spec.contracts[1]
    assert revised.acceptance_criteria == spec.acceptance_criteria
    assert revised.clauses == spec.clauses


@pytest.mark.parametrize("change", [
    {},
    {"contracts": [dict(contract_id="C-1", spec_summary="outside the dispute")]},
    {"clauses": [dict(clause_id="S2", details="outside the dispute")]},
    {"clauses": [dict(clause_id="S1", details="See C-1 instead.")]},
    {"clauses": [dict(clause_id="S1", details="See C-10.")]*2},
    {"user_decisions_needed": ["Expand scope?"], "contracts": [dict(contract_id="C-10", spec_summary="new")]},
])
def test_resolution_rejects_invalid_amendments(contract, change):
    _, spec = contract
    with pytest.raises(OrchestratorError):
        apply_resolution(spec, Resolution(summary="summary", **change), {"S1"})


def test_signature_and_criterion_changes_cannot_be_encoded(contract):
    _, spec = contract
    with pytest.raises(ValidationError):
        Resolution(summary="summary", acceptance_criteria=[])
    with pytest.raises(ValidationError):
        Resolution(summary="summary", clauses=[dict(clause_id="S1", details="See C-10.", required_reviewers=[])])
    example = spec.contracts[0].examples[0].model_copy(update={"kind": "error"})
    with pytest.raises(OrchestratorError):
        apply_resolution(spec, Resolution(summary="summary", contracts=[dict(contract_id="C-10", examples=[example])]),
                         {"S1"})


def test_external_schema_nested_examples_decode():
    schema = _export_strict_schema(Resolution)
    assert schema["$defs"]["ContractExample"]["properties"]["expected_output"]["type"] == "string"
    result = _structured(json.dumps(dict(summary="ok", contracts=[dict(contract_id="api", examples=[
        dict(name="absent", kind="error", request_or_input="{}", expected_output='{"code":404}')])])), Resolution)
    assert result.contracts[0].examples[0].expected_output == {"code": 404}


def test_pm_and_member_get_objection_then_targeted_feedback_only(contract, tmp_path):
    brief, spec = contract
    member = brief.selected_members[1]
    role = RoleRegistry.load_default().get(member.role_id)
    review = DemoRunner("contract", None, None).run_member_spec_review(
        spec=spec, assignment=member, role=role, round_number=1)
    client = Mock()
    result = Resolution(summary="Clarify C-10", clauses=[dict(clause_id="S1", details="C-10 covers missing items")])
    client.complete_json.return_value = result
    router = RoutingAgentRunner(None, None, m.ProjectHarnessConfig(), llm=client, config_root=tmp_path)
    assert router.run_pm_resolve_review(brief=brief, spec=spec, reviews=[review]) == result
    messages, schema = client.complete_json.call_args.args
    data = json.loads(messages[1]["content"])
    assert schema == Resolution and data["disputed"] == ["S1"]
    assert data["objections"][0]["feedback"]["resolution_condition"] == review.clause_feedbacks[0].resolution_condition
    assert [c["contract_id"] for c in data["editable_contracts"]] == ["C-10"]
    revised = apply_resolution(spec, result, {"S1"})
    revised.revision_reason = "PM 定向修订 " + result.summary
    revised.clauses = revised.clauses[:1]
    revised.clauses[0].required_reviewers = [member.instance_id]
    client.complete_json.return_value = review.model_copy(update={"spec_version": 2, "round_number": 2})
    AgentRunner(client, None, None).run_member_spec_review(
        spec=revised, assignment=member, role=role, round_number=2)
    prompt = json.loads(client.complete_json.call_args.args[0][1]["content"])
    assert prompt["revision_reason"] == revised.revision_reason
    assert [c["clause_id"] for c in prompt["clauses"]] == ["S1"]
