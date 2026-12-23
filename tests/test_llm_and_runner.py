from __future__ import annotations

import hashlib
import json
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import openai
import pytest

from pm_orchestrator.agent_runner import AgentRunner
from pm_orchestrator.interfaces import (
    ApprovalRequiredError, LLMChatResponse, OrchestratorError, PolicyViolationError, ToolCallRequest,
)
from pm_orchestrator.llm import OpenAICompatibleClient, OpenAIConfig
from pm_orchestrator.models import (
    AcceptanceCriterion, ApprovalDecision, ApprovalRequest, CommandExecutionRecord, Phase,
    RequirementBrief, RoleAssignment, SpecReview, StrictModel, UnifiedSpec, VerificationEvidence, WorkOrder,
)
from pm_orchestrator.registry import RoleRegistry


class Answer(StrictModel):
    value: int


def completion(text=None, calls=None):
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=text, tool_calls=calls))], model="returned-model",
        usage=SimpleNamespace(prompt_tokens=5, completion_tokens=3, total_tokens=8, details=None),
    )


def client_for(*responses):
    create = Mock(side_effect=responses)
    sdk = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    return OpenAICompatibleClient(OpenAIConfig(api_key="test-key", model="default-model"), client=sdk), create


@pytest.fixture
def clean_env(monkeypatch):
    for key in ("OPENAI_API_KEY", "OPENAI_BASE_URL", "OPENAI_MODEL", "OPENAI_TIMEOUT_SECONDS", "OPENAI_MAX_RETRIES"):
        # dotenv adds missing variables directly to os.environ. Restore their initial state after the test.
        monkeypatch.setenv(key, "")
        monkeypatch.delenv(key)


@pytest.mark.parametrize("url", ["", "https://compatible.example/v1"])
def test_config_from_dotenv_and_sdk_endpoint(clean_env, monkeypatch, url):
    monkeypatch.setenv("OPENAI_BASE_URL", url)
    monkeypatch.setenv("OPENAI_TIMEOUT_SECONDS", "12.5")
    monkeypatch.setenv("OPENAI_MAX_RETRIES", "0")
    monkeypatch.setenv("OPENAI_MODEL", "local-model")
    config = OpenAIConfig.from_env(Path(__file__).resolve().parents[1] / ".env.example")
    assert config.api_key == "your-api-key-here"
    assert config.base_url == (url or None)
    assert (config.model, config.timeout_seconds, config.max_retries) == ("local-model", 12.5, 0)
    config.extra_headers["X-Test"] = "offline"
    with OpenAICompatibleClient(config).client as sdk:
        assert str(sdk.base_url).rstrip("/") == (url or "https://api.openai.com/v1")
        assert sdk.default_headers["X-Test"] == "offline"


def test_config_requires_api_key(clean_env):
    with pytest.raises(OrchestratorError, match="OPENAI_API_KEY"):
        OpenAIConfig.from_env(Path(__file__).with_suffix(".missing"))


def test_complete_json_advertises_schema_and_preserves_messages():
    client, create = client_for(completion('{"value":42}'))
    messages = [{"role": "system", "content": "Answer."}, {"role": "user", "content": "Calculate"}]
    assert client.complete_json(messages, Answer, model="chosen").value == 42
    args = create.call_args.kwargs
    assert (args["response_format"], args["model"]) == ({"type": "json_object"}, "chosen")
    assert '"value"' in args["messages"][0]["content"]
    assert messages[0]["content"] == "Answer."


def test_effort_for_structured_and_tool_calls():
    client, create = client_for(completion('{"value":42}'), completion("ok"))
    client.complete_json([], Answer, reasoning_effort="high")
    client.chat_with_tools([], reasoning_effort="high")
    for call in create.call_args_list:
        assert call.kwargs["reasoning_effort"] == "high"
        assert "temperature" not in call.kwargs


def bad_request(message):
    response = SimpleNamespace(status_code=400, headers={}, request=SimpleNamespace(headers={}), history=[], next_request=None)
    return openai.BadRequestError(message, response=response, body=None)


@pytest.mark.parametrize("text", ['Result:\n```json\n{"value":7}\n```\nDone.', 'Here is the JSON: {"value":7}. Done.'])
def test_unsupported_json_mode_falls_back_to_text(text):
    client, create = client_for(bad_request("Unsupported parameter: response_format"), completion(text))
    assert client.complete_json([], Answer).value == 7
    first, second = create.call_args_list
    assert first.kwargs["response_format"] == {"type": "json_object"}
    assert "response_format" not in second.kwargs
    assert first.kwargs["messages"] == second.kwargs["messages"]


def test_unrelated_api_error_is_not_reissued():
    client, create = client_for(bad_request("Model does not exist"))
    with pytest.raises(openai.BadRequestError):
        client.complete_json([], Answer)
    assert create.call_count == 1


def test_schema_error_requests_only_one_correction():
    client, create = client_for(completion('{"value":"abc"}'), completion('{"value":3}'))
    assert client.complete_json([], Answer).value == 3
    correction = create.call_args.kwargs["messages"]
    assert correction[-2] == {"role": "assistant", "content": '{"value":"abc"}'}
    assert "value" in correction[-1]["content"] and "integer" in correction[-1]["content"]
    client, create = client_for(completion("invalid"), completion("{}"))
    with pytest.raises(OrchestratorError, match="Answer"):
        client.complete_json([], Answer)
    assert create.call_count == 2


def sdk_call(arguments):
    return SimpleNamespace(id="call-1", function=SimpleNamespace(name="read_file", arguments=arguments))


def test_chat_parses_tool_arguments_usage_and_model():
    client, create = client_for(completion(calls=[sdk_call('{"relative_path":"app.py"}')]))
    tools = [{"type": "function", "function": {"name": "read_file"}}]
    response = client.chat_with_tools([], tools)
    assert response == LLMChatResponse(
        content="", tool_calls=[ToolCallRequest("call-1", "read_file", {"relative_path": "app.py"})],
        model="returned-model", usage={"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8},
    )
    assert create.call_args.kwargs["tools"] == tools
    assert create.call_args.kwargs["model"] == "default-model"


@pytest.mark.parametrize("bad_args", ["{truncated", "[]", "null"])
def test_invalid_tool_arguments_raise_before_dispatch(bad_args):
    client, _ = client_for(completion(calls=[sdk_call(bad_args)]))
    with pytest.raises(OrchestratorError, match="arguments"):
        client.chat_with_tools([])


class ScriptedLLM:
    def __init__(self, reports=(), turns=()):
        self.reports = iter(reports)
        self.turns = iter(turns)
        self.chats = []
        self.prompts = []

    def complete_json(self, messages, schema, *, model=None, temperature=0.2):
        self.prompts.append((schema, json.loads(messages[-1]["content"]), model))
        return schema.model_validate(next(self.reports))

    def chat_with_tools(self, messages, tools=None, *, model=None, temperature=0.2):
        self.chats.append((deepcopy(messages), [t["function"]["name"] for t in tools or []], model))
        return next(self.turns)


class WorkspaceStub:
    def __init__(self):
        self.files = {"tests/a.py": "old"}
        self.writes = []
        self.commands = []

    def capture_file_hashes(self):
        return {path: hashlib.sha256(content.encode()).hexdigest() for path, content in self.files.items()}

    def compute_snapshot(self):
        return hashlib.sha256(json.dumps(self.capture_file_hashes(), sort_keys=True).encode()).hexdigest()

    def diff_since_snapshot(self, base_files):
        current = self.capture_file_hashes()
        return sorted(path for path in current.keys() | base_files.keys() if current.get(path) != base_files.get(path))

    def read_file(self, relative_path):
        return self.files[relative_path]

    def write_file(self, relative_path, content, *, write_scope, shared_file_owners, instance_id):
        self.writes.append((relative_path, write_scope, shared_file_owners, instance_id))
        if relative_path == "forbidden":
            raise PolicyViolationError("outside write scope")
        self.files[relative_path] = content
        return relative_path

    def run_command(self, command, **context):
        self.commands.append(context)
        return CommandExecutionRecord(command=command, exit_code=0, stdout_excerpt="1 passed")


class PolicyStub:
    def __init__(self, denied=None):
        self.phases = []
        self.operations = []
        self.denied = denied

    def resolve_effective_tools(self, role, phase, work_order=None, environment="isolated"):
        self.phases.append(phase)
        if work_order is None:
            return list(role.requested_tools_by_phase[phase])
        return sorted(set(role.requested_tools_by_phase[phase]).intersection(work_order.allowed_tools))

    def check_operation(self, **context):
        self.operations.append(context)
        if self.denied:
            raise self.denied


def contract(identifier, provider, consumer):
    return dict(contract_id=identifier, title=identifier, provider_instance_id=provider, consumer_instance_ids=[consumer],
                spec_summary="JSON response", examples=[dict(name=k, kind=k, request_or_input={}, expected_output={})
                                                      for k in ("normal", "error")])


@pytest.fixture
def spec():
    clauses = [
        ("own", "qa-1", [], "uses api-shared"), ("direct", "backend", ["qa-1"], "edge cases"),
        ("by-role", "ui", ["qa"], "layout"), ("unrelated", "infra", ["devops"], "private-service-details"),
    ]
    return UnifiedSpec(
        project_id="project", version=2, status="locked", summary="all modules",
        clauses=[dict(clause_id=cid, title=cid, owner_instance_id=owner, required_reviewers=reviewers,
                      details=details, related_criteria_ids=["AC1"]) for cid, owner, reviewers, details in clauses],
        contracts=[contract("api-shared", "backend", "ui"), contract("api-qa", "backend", "qa-1"),
                   contract("api-private", "infra", "ops")], shared_file_owners={"tests/a.py": "qa-1"},
        acceptance_criteria=[AcceptanceCriterion(id="AC1", description="works", verifiable_by="qa")],
    )


def role_for(name):
    return RoleRegistry.load_default().get(name).model_copy(update={"recommended_model": f"model-{name}"})


def assignment(name):
    return RoleAssignment(instance_id=f"{name}-1", role_id=name, rationale="required")


def order_for(name, goal, tools):
    return WorkOrder(order_id="order-1", project_id="project", instance_id=f"{name}-1", role_id=name, title="task",
                     goal=goal, spec_version=2, base_snapshot="old-planning-hash", write_scope=["tests/**"],
                     allowed_tools=tools, criteria_ids=["AC1"])


def test_spec_review_projects_only_related_clauses_and_contracts(spec):
    relevant = ["own", "direct", "by-role"]
    review = dict(reviewer_instance_id="qa-1", role_id="qa", spec_version=2, round_number=2,
                  clause_feedbacks=[dict(clause_id=c, decision="approve", basis_or_conflict="testable") for c in relevant])
    llm = ScriptedLLM([review])
    actual = AgentRunner(llm, PolicyStub(), WorkspaceStub()).run_member_spec_review(
        spec=spec, role=role_for("qa"), assignment=assignment("qa"), round_number=2)
    assert actual == SpecReview.model_validate(review)
    schema, context, model = llm.prompts[0]
    assert schema is SpecReview and model == "model-qa"
    assert [c["clause_id"] for c in context["clauses"]] == relevant
    assert {c["contract_id"] for c in context["contracts"]} == {"api-shared", "api-qa"}
    assert "private" not in json.dumps(context)


def test_execution_uses_observed_files_commands_and_current_snapshot(spec):
    workspace = WorkspaceStub()
    base = workspace.compute_snapshot()
    policy = PolicyStub()
    calls = [ToolCallRequest("1", "read_file", {"relative_path": "private.txt"}),
             ToolCallRequest("2", "write_file", {"relative_path": "forbidden", "content": "bad"}),
             ToolCallRequest("3", "write_file", {"relative_path": "tests/a.py", "content": "new"}),
             ToolCallRequest("4", "run_command", {"command": "pytest"})]
    llm = ScriptedLLM(
        reports=[dict(summary="Checked", criteria_claimed=["AC1", "invented"], verification_passed=True,
                      test_cases=["test_a"], expected_vs_actual="Expected 1 pass, observed 1 pass")],
        turns=[LLMChatResponse(tool_calls=calls), LLMChatResponse(content="Changed imaginary.py and ran fake-command")],
    )
    order = order_for("qa", "verify", ["write_file", "run_command", "deploy_release"])
    deliverable, evidence = AgentRunner(llm, policy, workspace).run_member_execution(spec=spec, work_order=order, role=role_for("qa"))
    assert policy.phases == [Phase.VERIFICATION]
    assert all(set(tools) == {"write_file", "run_command"} and model == "model-qa" for _, tools, model in llm.chats)
    tool_results = [json.loads(m["content"]) for m in llm.chats[1][0] if m["role"] == "tool"]
    assert "read_file" in tool_results[0]["error"] and "outside write scope" in tool_results[1]["error"]
    assert len(deliverable.unresolved_issues) == 2
    assert workspace.writes[-1] == ("tests/a.py", order.write_scope, spec.shared_file_owners, "qa-1")
    assert workspace.commands[0]["policy"] is policy and workspace.commands[0]["target_environment"] == "isolated"
    assert deliverable.changed_files == ["tests/a.py"]
    assert deliverable.base_snapshot == base != deliverable.result_snapshot == workspace.compute_snapshot()
    assert [c.command for c in deliverable.self_check_commands] == ["pytest"]
    assert evidence[0].commands == deliverable.self_check_commands
    # The successful pytest receipt cannot clear two policy violations on this attempt.
    assert not evidence[0].passed and evidence[0].criteria_ids == ["AC1"]
    assert evidence[0].snapshot_hash == deliverable.result_snapshot
    assert llm.prompts[-1][2] == "model-qa"


def test_earlier_test_run_cannot_attest_a_later_edit(spec):
    calls = [
        ToolCallRequest("test", "run_command", {"command": "pytest"}),
        ToolCallRequest("edit", "write_file", {"relative_path": "tests/a.py", "content": "changed since test"}),
        ToolCallRequest("read", "read_file", {"relative_path": "tests/a.py"}),
    ]
    llm = ScriptedLLM(reports=[dict(summary="claims pass", criteria_claimed=["AC1"], verification_passed=True)],
                      turns=[LLMChatResponse(tool_calls=calls)])
    runner = AgentRunner(llm, PolicyStub(), WorkspaceStub(), max_tool_steps=1)
    order = order_for("qa", "verify", ["run_command", "write_file", "read_file"])
    deliverable, evidence = runner.run_member_execution(spec=spec, work_order=order, role=role_for("qa"))
    assert deliverable.self_check_commands[0].exit_code == 0
    assert evidence[0].snapshot_hash == deliverable.result_snapshot and not evidence[0].passed


@pytest.mark.parametrize("approved", [False, True])
def test_release_uses_policy_and_propagates_approval_immediately(spec, approved):
    args = dict(operation="deploy", target_environment="production", artifact_version="v2", diff_summary="config",
                impact="service restart", rollback_plan="redeploy v1")
    request = ApprovalRequest(approval_id="approval", project_id="project", work_order_id="order-1", requested_by="devops-1",
                              expires_at="2099-12-12T12:12:12Z", **args)
    decision = ApprovalDecision(approval_id="approval", approved=True, approver="owner", operation="deploy", artifact_version="v2")
    denial = ApprovalRequiredError(request)
    policy = PolicyStub(denied=None if approved else denial)
    llm = ScriptedLLM(reports=[dict(summary="authorized")], turns=[LLMChatResponse(tool_calls=[ToolCallRequest("1", "deploy_release", args)])])
    runner = AgentRunner(llm, policy, WorkspaceStub(), max_tool_steps=1)
    order = order_for("devops", "release the package", ["deploy_release"])
    inputs = dict(spec=spec, work_order=order, role=role_for("devops"), approvals=[decision] if approved else [], approval_requests=[request])
    if approved:
        _, evidence = runner.run_member_execution(**inputs)
        assert not evidence
        transcript = llm.prompts[0][1]["transcript"]
        assert json.loads(transcript[-1]["content"])["status"] == "authorized"
    else:
        with pytest.raises(ApprovalRequiredError) as caught:
            runner.run_member_execution(**inputs)
        assert caught.value is denial and llm.prompts == []
    assert policy.phases == [Phase.RELEASE] and len(llm.chats) == 1
    assert policy.operations == [{**args, "project_id": "project", "work_order": order, "role": inputs["role"],
                                  "tool_name": "deploy_release", "approvals": inputs["approvals"], "approval_requests": [request]}]


def test_pm_stages_use_role_model_and_label_stale_evidence(spec):
    brief = RequirementBrief(project_id="project", user_request="build a tool", summary="build a tool",
                             acceptance_criteria=spec.acceptance_criteria, selected_members=[assignment("qa")])
    evidence = VerificationEvidence(evidence_id="ev-old", project_id="project", produced_by="qa-1", role_id="qa",
                                    snapshot_hash="old", artifact_version="v1", criteria_ids=["AC1"], passed=True, summary="ok")
    llm = ScriptedLLM([brief, dict(instance_id="qa-1", role_id="qa", round_number=1, design_summary="test flow"), spec,
                       dict(review_id="review", project_id="project", spec_version=2, snapshot_hash="new", verdict="blocked",
                            summary="retest", criteria_statuses=[dict(criterion_id="AC1", status="unverified")]),
                       dict(feedback="again", summary="retest only", affected_roles=[assignment("qa")])])
    runner = AgentRunner(llm, PolicyStub(), WorkspaceStub())
    roles = [role_for("pm"), role_for("qa")]
    runner.run_pm_intake(project_id="project", user_request=brief.user_request, available_roles=roles, workspace_files=["a.py"])
    proposal = runner.run_member_proposal(brief=brief, assignment=assignment("qa"), role=roles[1], round_number=1)
    runner.run_pm_synthesize_spec(brief=brief, proposals=[proposal], version=2)
    report = runner.run_pm_review(brief=brief, spec=spec, work_orders=[], deliverables=[], evidence=[evidence],
                                  current_snapshot="new", diff_findings={})
    runner.run_pm_incremental_analysis(brief=brief, spec=spec, feedback="again", available_roles=roles, workspace_files=[])
    assert [model for _, _, model in llm.prompts] == ["model-pm", "model-qa", "model-pm", "model-pm", "model-pm"]
    assert {"activate_when", "capabilities", "responsibilities"} <= llm.prompts[0][1]["available_roles"][0].keys()
    assert llm.prompts[3][1]["evidence"][0]["stale"] and not evidence.stale
    assert report.snapshot_hash == "new"
