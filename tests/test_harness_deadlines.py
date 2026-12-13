from contextlib import nullcontext
from types import SimpleNamespace

import pytest
from pydantic import BaseModel

from pm_orchestrator import harness_rpc as rpc, harnesses as h, models as m


class Reply(BaseModel):
    ok: bool


@pytest.fixture
def clock(monkeypatch):
    clock = SimpleNamespace(now=0)
    clock.monotonic = lambda: clock.now
    monkeypatch.setattr(rpc, "time", clock)
    monkeypatch.setattr(h, "time", clock)
    monkeypatch.setattr(h, "_binary", lambda backend: "/fake/agent")
    monkeypatch.setattr(h, "_env", lambda backend: {})
    return clock


@pytest.mark.parametrize("runner_cls", [h.CodexHarnessRunner, h.AntigravityHarnessRunner])
@pytest.mark.parametrize("case", ["active", "idle", "total"])
def test_primary_renews_only_on_matching_activity(tmp_path, monkeypatch, clock, runner_cls, case):
    events = []
    runner = runner_cls(None, h.WorkspaceManager(tmp_path), event_sink=lambda *args: events.append(args[-1]))

    def call(method, params, event):
        # Output from a different session must not mask a stalled turn.
        session = "other" if case == "idle" else "current"
        for clock.now in range(200, 1801 if case == "total" else 401, 200):
            if method == "turn/start":
                event("item/agentMessage/delta", {"threadId": session, "delta": "private output"})
            else:
                event("session/update", {"sessionId": session, "update": {"sessionUpdate": "agent_thought_chunk",
                      "content": {"type": "text", "text": "private output"}}})
        if method == "turn/start":
            event("item/completed", {"threadId": "current", "item": {"type": "agentMessage", "text": '{"ok":true}'}})
            event("turn/completed", {"threadId": "current", "turn": {"id": "t", "status": "completed"}})
            return {"turn": {"id": "t"}}
        event("session/update", {"sessionId": "current", "update": {"sessionUpdate": "agent_message_chunk",
              "content": {"type": "text", "text": '{"ok":true}'}}})
        return {"stopReason": "end_turn"}

    connection = SimpleNamespace(session="current", root=tmp_path, call=call)
    monkeypatch.setattr(rpc, "_connection", lambda *args: nullcontext(connection))
    monkeypatch.setattr(h, "_stream", lambda *args, **kwargs: pytest.fail("must not replay a submitted task"))
    if case == "active":
        assert runner.complete_json([{"content": "prompt"}], Reply).ok
        assert events[-1]["summary"] == "turn.completed"
        assert events[-1]["elapsed_seconds"] == 400
        assert any(e["summary"] == "turn.progress" for e in events)
    else:
        with pytest.raises(rpc.HarnessTimeout) as exc:
            runner.complete_json([{"content": "prompt"}], Reply)
        assert exc.value.kind == case and exc.value.submitted
        assert events[-1]["summary"] == "turn.timeout"
        assert events[-1]["timeout_kind"] == case
    assert "private output" not in str(events)


@pytest.mark.parametrize("runner_cls", [h.CodexHarnessRunner, h.AntigravityHarnessRunner])
@pytest.mark.parametrize("case", ["active", "idle", "total"])
def test_fallback_uses_same_budget_even_without_event_sink(tmp_path, monkeypatch, clock, runner_cls, case):
    runner = runner_cls(None, h.WorkspaceManager(tmp_path))

    def primary(*args, **kwargs):
        clock.now = 15
        raise rpc.TransportUnavailable()

    def stream(args, root, backend, prompt, timeout, receive, *, deadline):
        assert deadline.remaining() == 285
        deadline.submitted = True
        for clock.now in range(200, 1801 if case == "total" else 401, 200):
            if case == "idle":
                receive(b"noise")
                receive(b'{"event":"init"}')
            elif backend == "codex":
                receive(b'{"type":"item.completed","item":{"type":"command_execution"}}')
            else:
                receive(b'{"event":"step_update","step_update":{"tool_name":"read_file"}}')
            deadline.remaining()
        if backend == "codex":
            h.Path(args[args.index("-o") + 1]).write_text('{"ok":true}')
        else:
            receive(b'{"event":"result","result":{"structured_output":{"ok":true}}}')

    monkeypatch.setattr(h, "run_primary", primary)
    monkeypatch.setattr(h, "_stream", stream)
    if case == "active":
        assert runner.complete_json([{"content": "prompt"}], Reply).ok
    else:
        with pytest.raises(rpc.HarnessTimeout) as exc:
            runner.complete_json([{"content": "prompt"}], Reply)
        assert exc.value.kind == case and exc.value.submitted


def test_codex_effort_caps_inherited_settings_only(tmp_path, monkeypatch):
    calls = []

    def catalog(gateway):
        calls.append(gateway)
        return {"options": {"chosen": {"efforts": ["medium", "high", "ultra"]}}}

    monkeypatch.setattr(h, "codex_catalog", catalog)
    config = m.ProjectHarnessConfig(default_backend="codex", default_model="chosen", default_effort="ultra",
        default_service_tier="priority", role_bindings={"special": {"backend": "codex", "effort": "ultra"},
        "qa": {"backend": "codex", "effort": "xhigh"}, "ui": {"backend": "antigravity", "effort": "max"}})
    runner = h.RoutingAgentRunner(None, h.WorkspaceManager(tmp_path), config)

    def binding(role, instance="worker"):
        return runner._runner("p", SimpleNamespace(role_id=role, instance_id=instance))

    assert binding("pm").effort == binding("architect").effort == "ultra"
    assert binding("implementer").effort == "high"
    assert binding("docs").effort == "medium"
    assert binding("docs").service_tier == "priority"
    assert binding("docs", "special").effort == "ultra"
    assert binding("qa").effort == "xhigh"
    assert binding("ui").effort == "max"
    assert calls == [{"models": ["chosen"]}]
    assert config.default_effort == "ultra"


@pytest.mark.parametrize("global_effort, supported, expected", [
    ("xhigh", ["low", "xhigh"], "low"), ("ultra", ["ultra"], "ultra"),
    ("low", ["medium", "high"], "low"), (None, ["medium", "high"], None),
])
def test_codex_effort_respects_available_levels(tmp_path, monkeypatch, global_effort, supported, expected):
    monkeypatch.setattr(h, "codex_catalog", lambda _: {"options": {"chosen": {"efforts": supported}}})
    config = m.ProjectHarnessConfig(default_backend="codex", default_model="chosen", default_effort=global_effort)
    runner = h.RoutingAgentRunner(None, h.WorkspaceManager(tmp_path), config)
    assert runner._runner("p", SimpleNamespace(role_id="docs", instance_id="worker")).effort == expected
