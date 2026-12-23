import json
import sys

import pytest
from pydantic import BaseModel

from pm_orchestrator import harnesses as h
from pm_orchestrator.interfaces import OrchestratorError
from pm_orchestrator.workspace import WorkspaceManager


class Reply(BaseModel):
    ok: bool


def test_readonly_report_accepts_one_answer_with_a_fence_but_never_picks_between_two():
    def parse(raw):
        return h._validated_output(raw, h._ExternalExecutionReport, "antigravity", readonly=True)

    good = json.dumps({"summary": "{} [sample]", "criteria_claimed": ["A"], "verification_passed": True})
    bad = json.dumps({"summary": "private", "verification_passed": False})
    assert parse(good).verification_passed
    assert not parse("检查结果\n```json\n" + bad + "\n```").verification_passed
    for output in ["", good + bad, bad + good, good + "\n```json\n" + bad + "\n```",
                   "```json\n" + good + "\n```\n" + bad, "[" + good + "]", good + "{",
                   '{"summary":"private","verification_passed":false,"verification_passed":true}',
                   '{"summary":"private","unknown":{"same":1,"same":2}}']:
        with pytest.raises(h._InvalidOutput) as exc:
            parse(output)
        assert exc.value.diagnostic == "json_invalid" and "private" not in str(exc.value)


CLI = r'''
import json, os, sys, time
from pathlib import Path

binary = Path(sys.argv[0])
case = binary.parent.name
codex = binary.name == "codex"
with (binary.parent / "calls").open("a") as log:
    print(sys.argv[1], file=log)
if sys.argv[1] not in ("app-server", "acp"):
    if case == "preset-fallback":
        assert sys.argv[sys.argv.index("--model") + 1] == "gemini-4-neon-xhigh"
        assert "--effort" not in sys.argv
    if case == "effort-fallback":
        if codex:
            assert 'model_reasoning_effort="high"' in sys.argv and 'service_tier="default"' in sys.argv
        else:
            assert sys.argv[sys.argv.index("--effort")+1] == "high"
    if codex:
        Path(sys.argv[sys.argv.index("-o")+1]).write_text('{"ok":true}')
    else:
        print(json.dumps({"event":"result","result":{"structured_output":{"ok":True}}}))
    sys.exit()
assert Path.cwd().name.startswith("pm-stage-") and not Path(".env").exists()
assert not os.getenv("PM_AUTH_TOKEN")
assert "--stdio" in sys.argv
def read():
    return json.loads(input())
def send(**frame):
    print(json.dumps(frame), flush=True)
def ask(method, result):
    req = read()
    assert req["method"] == method
    send(id=req["id"], result=result)
    return req["params"]

if case in ("unavailable", "preset-fallback") or (case == "effort-fallback" and codex):
    sys.exit(1)
ask("initialize", {"protocolVersion": 1})
if codex:
    assert read()["method"] == "initialized"
    if case == "auth":
        send(id=read()["id"],error={"code":-32001,"message":"do-not-forward"})
        sys.exit()
    mode = "workspaceWrite" if case == "writable" else "readOnly"
    options = ask("thread/start", {"thread":{"id":"t"}, "approvalPolicy":"never","sandbox":{"type":mode}})
    assert options["ephemeral"] and "modelProvider" not in options and options["model"] == "chosen"
    assert options["cwd"] == os.getcwd() and os.environ["CODEX_HOME"].endswith("profile")
    turn = ask("turn/start", {"turn":{"id":"turn"}})
    if case == "effort":
        assert turn["effort"] == "high" and turn["serviceTierForTurn"] == "priority"
    else:
        assert "effort" not in turn and "serviceTierForTurn" not in turn
    assert turn["outputSchema"]["title"] == "Reply" and turn["threadId"] == "t"
    assert len(turn["input"][0]["text"]) > 65536
else:
    assert "--sandbox" in sys.argv
    if case == "auth":
        send(id=read()["id"],error={"code":-32000,"message":"do-not-forward"})
        sys.exit()
    options = [{"id":"effort","options":[{"value":"high"}]}] if case == "effort" else []
    params = ask("session/new", {"sessionId":"s","configOptions":options,"modes":{"availableModes":[{"id":"plan"},{"id":"accept-edits"}]}})
    assert params["cwd"] == os.getcwd() and params["mcpServers"] == []
    mode = ask("session/set_mode", {})["modeId"]
    assert mode == ("accept-edits" if case == "writable" else "plan")
    assert ask("session/set_model", {})["modelId"] == ("gemini-4-neon-xhigh" if case == "preset" else "chosen")
    if case == "effort":
        assert ask("session/set_config_option", {}) == {"sessionId":"s","configId":"effort","value":"high"}
    req = read()
    assert req["method"] == "session/prompt" and "Reply" in req["params"]["prompt"][0]["text"]
if case == "disconnect":
    sys.exit()
if case == "timeout":
    time.sleep(10)
if codex:
    send(method="item/commandExecution/requestApproval", id=84, params={})
    assert read()["result"]["decision"] == "decline"
    for item in [{"type":"commandExecution","command":"do-not-forward"},
                 {"type":"agentMessage","text":'{"ok":true}'}]:
        send(method="item/completed", params={"threadId":"t","item":item})
    send(method="turn/completed", params={"threadId":"t","turn":{"status":"completed","id":"turn"}})
else:
    send(method="session/request_permission", id=84, params={})
    assert read()["result"]["outcome"]["outcome"] == "cancelled"
    # A perfectly parseable example before the tool must never win over
    # the final response streamed after the tool call.
    send(method="session/update",params={"sessionId":"s","update":{"sessionUpdate":"agent_message_chunk",
         "content":{"type":"text","text":'I will check. {"ok":false}'}}})
    send(method="session/update",params={"sessionId":"s","update":{"sessionUpdate":"tool_call","kind":"read"}})
    for kind, value in [("agent_thought_chunk","do-not-forward"),("agent_message_chunk",'{"ok":'),
                        ("agent_message_chunk","true}")]:
        send(method="session/update",params={"sessionId":"s","update":{"sessionUpdate":kind,
             "content":{"type":"text","text":value}}})
    send(id=req["id"],result={"stopReason":"end_turn"})
time.sleep(10)
'''


@pytest.mark.parametrize("backend", ["codex", "antigravity"])
@pytest.mark.parametrize("case", ["normal", "writable", "disconnect", "timeout", "unavailable", "auth",
                                  "effort", "effort-fallback"])
def test_rpc(tmp_path, monkeypatch, backend, case):
    codex = backend == "codex"
    folder = tmp_path / case
    folder.mkdir()
    binary = folder / ("codex" if codex else "agy")
    binary.write_text(f"#!{sys.executable}\n" + CLI)
    binary.chmod(0o700)
    monkeypatch.setenv(f"PM_{backend.upper()}_BIN", str(binary))
    monkeypatch.setenv("PM_AUTH_TOKEN", "do-not-forward")
    monkeypatch.setenv("PM_CODEX_HOME", str(tmp_path / "profile"))
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / ".env").write_text("private")
    events = []
    runner_cls = h.CodexHarnessRunner if codex else h.AntigravityHarnessRunner
    runner = runner_cls(None, WorkspaceManager(workspace), model="chosen",
                        effort="high" if case.startswith("effort") else None,
                        service_tier={"effort": "priority", "effort-fallback": "default"}.get(case) if codex else None,
                        timeout_seconds=.8 if case == "timeout" else 4,
                        event_sink=lambda _, actor, payload: events.append(payload))
    messages = [{"content": "a" * 70000}]
    expected = ["app-server" if codex else "acp"]
    if case in ("disconnect", "timeout", "auth"):
        expected_error = ("请求失败" if codex else "需要登录") if case == "auth" else "未自动重试"
        with pytest.raises(OrchestratorError, match=expected_error):
            runner.complete_json(messages, Reply)
    else:
        with h.StagingWorkspace(runner.workspace) as stage:
            assert runner._invoke(stage.root, messages, Reply, case == "writable").ok
        if case in ("unavailable", "effort-fallback"):
            expected.append("exec" if codex else "--input-format")
            assert events[0]["summary"] == "transport.fallback"
        else:
            assert events[0]["transport"] == ("app_server" if codex else "acp")
            assert events[-1]["summary"] == "turn.completed"
    assert (folder / "calls").read_text().splitlines() == expected
    assert "do-not-forward" not in str(events)


@pytest.mark.parametrize("case", ["preset", "preset-fallback"])
@pytest.mark.parametrize("choice", [None, "max", "xhigh"])
def test_antigravity_variant_uses_a_single_selector_on_both_transports(tmp_path, monkeypatch, case, choice):
    folder = tmp_path / case
    folder.mkdir()
    binary = folder / "agy"
    binary.write_text(f"#!{sys.executable}\n" + CLI)
    binary.chmod(0o700)
    monkeypatch.setenv("PM_ANTIGRAVITY_BIN", str(binary))
    events = []
    runner = h.AntigravityHarnessRunner(None, WorkspaceManager(tmp_path / "test"),
        model="gemini-4-neon-xhigh", effort=choice, timeout_seconds=4,
        event_sink=lambda _, actor, payload: events.append(payload))
    assert runner.complete_json([{"content": "a" * 70000}], Reply).ok
    assert {event["effort"] for event in events} == {"xhigh"}
    expected = ["acp"] if case == "preset" else ["acp", "--input-format"]
    assert (folder / "calls").read_text().splitlines() == expected


@pytest.mark.parametrize("schema", [h._ExternalExecutionReport, h.m.ReviewReport])
@pytest.mark.parametrize("large,valid", [(False, True), (True, True), (False, False)])
def test_readonly_headless_reports_use_the_acp_contract_once(tmp_path, monkeypatch, schema, large, valid):
    runner = h.AntigravityHarnessRunner(None, WorkspaceManager(tmp_path), model="gemini-4-neon-xhigh", effort="max")
    prompt = "核对" * (10800 if large else 1)
    assert len(prompt.encode()) < 65536
    submissions = []

    def unavailable(*args, **kwargs):
        raise h.TransportUnavailable("protocol unavailable")

    def command(args, root, backend, stdin, timeout, receive, **kwargs):
        assert "--json-schema" not in args and "--effort" not in args and "--sandbox" in args
        assert args[args.index("--mode") + 1] == "plan" and "--dangerously-skip-permissions" not in args
        if large:
            assert "-p" not in args and args[args.index("--input-format") + 1] == "stream-json"
            payload = json.loads(stdin)["message"]["content"]
        else:
            assert not stdin
            payload = args[args.index("-p") + 1]
        assert payload == h.antigravity_prompt(prompt, h._export_strict_schema(schema))
        submissions.append(payload)
        result = {"summary": "offline", "verification_passed": False}
        if schema is h.m.ReviewReport:
            result = {"project_id": "fixture", "review_id": "r", "spec_version": 1, "snapshot_hash": "a",
                      "verdict": "blocked", "summary": "offline",
                      "criteria_statuses": [{"criterion_id": "a", "status": "unverified"}]}
        if not valid:
            result.pop("summary")
        receive(json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": json.dumps(result)}}).encode())

    monkeypatch.setattr(h, "_binary", lambda backend: "agy")
    monkeypatch.setattr(h, "run_primary", unavailable)
    monkeypatch.setattr(h, "_stream", command)
    if valid:
        assert runner.complete_json([{"content": prompt}], schema).summary == "offline"
    else:
        with pytest.raises(OrchestratorError, match="无法读取有效"):
            runner.complete_json([{"content": prompt}], schema)
    assert len(submissions) == 1
