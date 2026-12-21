"""Offline transport fixtures for host usage accounting, session isolation and lifecycle."""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import Mock

import openai
import pytest
from fastapi.testclient import TestClient

from pm_orchestrator import harness_rpc as rpc
from pm_orchestrator import harnesses as h
from pm_orchestrator import models as m
from pm_orchestrator import server, usage
from pm_orchestrator.llm import OpenAICompatibleClient, OpenAIConfig
from pm_orchestrator.orchestrator import create_orchestrator
from pm_orchestrator.state import StateStore


class Reply(m.StrictModel):
    reply: str


def response(text='{"reply":"ok"}', *, model="observed", counters=None):
    return SimpleNamespace(model=model, usage=counters, choices=[SimpleNamespace(message=SimpleNamespace(content=text))])


def custom_client(create):
    sdk = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)), close=lambda: None)
    return OpenAICompatibleClient(OpenAIConfig(api_key="private-api-key", model="requested"), client=sdk)


def history(db):
    return [dict(row) for row in db._rows("SELECT * FROM usage_ledger ORDER BY rowid")]


def test_sdk_counts_real_requests_including_repair_and_format_retry_without_prompt_contents(tmp_path):
    rejected = SimpleNamespace(status_code=400, headers={}, request=SimpleNamespace(headers={}), history=[], next_request=None)
    data = SimpleNamespace(prompt_tokens=160, completion_tokens=40, total_tokens=200,
                           prompt_tokens_details=SimpleNamespace(cached_tokens=128),
                           completion_tokens_details=SimpleNamespace(reasoning_tokens=22))
    create = Mock(side_effect=[
        openai.BadRequestError("unsupported response_format", response=rejected, body=None),
        response("private-invalid-output", counters=data),
        response(counters={"prompt_tokens": 12, "completion_tokens": 2, "prompt_cache_hit_tokens": 0}),
        response("private-tool-result", counters=data),
        response('{"reply":"private text claims 88888 tokens"}', model="private-api-key"),
    ])
    pm = create_orchestrator(tmp_path, llm=custom_client(create), harness_config=m.ProjectHarnessConfig())
    with pm.store as db:
        db.create_project("p", "initial", "snap")
        messages = [{"role": "user", "content": "private-message"}]
        assert pm.runner.discussion("p", "pm", "pm", messages, Reply, [], "one").reply == "ok"
        order = m.WorkOrder(order_id="o-123", attempt_id="attempt-456", phase="execution", project_id="p",
            instance_id="front", role_id="implementer", title="edit", goal="implement", spec_version=4,
            base_snapshot="snap")
        result = pm.runner._runner("p", order).llm.chat_with_tools(messages)
        assert result.usage["cached_input_tokens"] == 128 and result.usage["reasoning_tokens"] == 22
        pm.runner.discussion("p", "ui", "consult:ui", messages, Reply, [], "consult")
        records = history(db)
        assert len(records) == create.call_count == 5
        assert [row["total_tokens"] for row in records] == [None, 200, 14, 200, None]
        assert records[0]["failed"] and records[0]["source"] == "unavailable"
        assert records[2]["prompt_chars"] > records[1]["prompt_chars"]
        assert records[3]["order_id"] == "o-123" and records[3]["attempt_id"] == "attempt-456"
        assert records[3]["spec_version"] == 4 and records[3]["phase"] == "execution"
        assert records[4]["model_source"] == "requested" and records[4]["model"] == "requested"
        assert records[4]["source"] == "unavailable" and records[4]["cached_input_tokens"] is None
        assert "private" not in str(records)
        summary = db.usage_summary("p")
        assert {r["actor"]: r["calls"] for r in summary["groups"]} == {"pm": 3, "consult:ui": 1, "front": 1}
        totals = summary["totals"]
        assert (totals["reported_calls"], totals["total_tokens"], totals["reasoning_tokens"]) == (3, 414, 44)
        assert (totals["cache_calls"], totals["cache_sample_hits"], totals["cache_sample_input"]) == (3, 256, 332)
        assert {row["phase"] for row in db.usage_summary("p", group_by="phase")["groups"]} == {
            "execution", "discussion", "consult"}
        by_attempt = db.usage_summary("p", group_by="attempt")["groups"]
        assert {row["attempt_id"]: row["calls"] for row in by_attempt} == {"": 4, "attempt-456": 1}
        assert "usage" not in db.get_project_detail("p").model_dump()


def test_interleaved_calls_share_client_and_keep_member_and_project_distinct(tmp_path):
    sync = Barrier(2, timeout=5)

    def create(**kwargs):
        sync.wait()
        who = kwargs["messages"][-1]["content"]
        return response(model=who, counters={"total_tokens": 17 if who == "qa" else 4})

    pm = create_orchestrator(tmp_path, llm=custom_client(create), harness_config=m.ProjectHarnessConfig())
    with pm.store as db, ThreadPoolExecutor(2) as pool:
        futures = []
        for name in ("qa", "ui"):
            db.create_project(name, "initial", "snap")
            futures.append(pool.submit(pm.runner.discussion, name, name, "consult:" + name,
                                       [{"role": "user", "content": name}], Reply, [], name))
        for task in futures:
            assert task.result().reply == "ok"
        for name in ("qa", "ui"):
            assert db.usage_summary(name)["groups"][0]["actor"] == "consult:" + name
            result, = db.usage_summary(name, group_by="model")["groups"]
            assert result["model"] == name and result["calls"] == 1
            assert result["total_tokens"] == (17 if name == "qa" else 4)
            assert result["input_tokens"] is None and result["session_calls"] == 0


def test_invalid_counters_do_not_become_token_or_cache_claims():
    assert not usage.counters({"total_tokens": False, "completion_tokens": -10, "prompt_tokens": "900",
                               "cached_input_tokens": 1e12, "prompt_cache_hit_tokens": 2**90})
    assert usage.counters({"prompt_tokens": 5, "cached_input_tokens": 6}) == {"input_tokens": 5}
    assert usage.counters({"inputTokens": 0, "outputTokens": 0, "cachedInputTokens": 0}) == {
        "input_tokens": 0, "output_tokens": 0, "cached_input_tokens": 0, "total_tokens": 0}
    assert not usage.label("https://private:token@example.com")
    assert not usage.label("sk-testcredential")


def test_sdk_dump_only_metadata_and_broken_optional_fields_never_replay_requests():
    dump = Mock(side_effect=[{"prompt_tokens": 46, "completion_tokens": 8, "private_extra": 88,
                              "prompt_tokens_details": {"cached_tokens": 20}}, ValueError("private")])
    create = Mock(return_value=response(counters=SimpleNamespace(model_dump=dump)))
    client = custom_client(create)
    records = []
    with usage.api_scope(usage.Scope(lambda _, row: records.append(row), "p", "pm", "discussion", "custom_api")):
        assert client.chat_with_tools([]).usage["cached_input_tokens"] == 20
        assert client.complete_json([], Reply).reply == "ok"
    assert create.call_count == dump.call_count == len(records) == 2
    assert records[0].total_tokens == 54 and records[0].cached_input_tokens == 20
    assert records[1].source == "unavailable" and not records[1].failed
    assert "private" not in str(records)


def test_usage_write_failure_never_replays_call_or_leaks_error_text(tmp_path, caplog):
    create = Mock(return_value=response(counters={"total_tokens": 123}))
    sink = Mock(side_effect=RuntimeError("private bookkeeping exception"))
    runner = h.RoutingAgentRunner(None, h.WorkspaceManager(tmp_path), m.ProjectHarnessConfig(),
                                  llm=custom_client(create), usage_sink=sink)
    result = runner.discussion("p", "pm", "pm", [{"role": "user", "content": "private"}], Reply, [], "session")
    assert result.reply == "ok"
    assert sink.call_count == create.call_count == 1
    assert "用量记录未保存" in caplog.text and "private" not in caplog.text


def test_transport_failure_counts_only_after_submission(tmp_path, monkeypatch):
    pm = create_orchestrator(tmp_path, harness_config=m.ProjectHarnessConfig(default_backend="codex"))
    monkeypatch.setattr(h, "_binary", lambda backend: "offline")
    monkeypatch.setattr(h, "_env", lambda backend: {})
    monkeypatch.setattr(h, "_stream", lambda *a, **kw: pytest.fail("must not replay a submitted task"))

    def fail(backend, binary, env, root, writable, model, prompt, schema, deadline, *args, **kwargs):
        deadline.submitted = submitted
        raise rpc.HarnessTimeout(backend, "idle", submitted)

    monkeypatch.setattr(h, "run_primary", fail)
    with pm.store as db:
        db.create_project("p", "initial", "snap")
        for submitted in (False, True):
            with pytest.raises(rpc.HarnessTimeout):
                pm.runner.discussion("p", "pm", "pm", [{"content": "private"}], Reply, [], "session")
        row, = history(db)
        assert row["failed"] and row["source"] == "unavailable" and row["total_tokens"] is None


def test_codex_reused_session_uses_turn_delta_never_recounts_prefix(tmp_path, monkeypatch):
    turns = iter([("t1", 80), ("t2", 130), ("t3", None), ("t4", 700), ("t5", 730)])

    def call(method, params, event=None):
        if method == "initialize":
            return {}
        if method == "thread/start":
            return {"thread": {"id": "s"}, "model": "runtime", "approvalPolicy": "never", "sandbox": {"type": "readOnly"}}
        assert method == "turn/start"
        tid, total = next(turns)
        if total is not None:
            updates = [(tid, total), ("old", 8888)]
            if tid != "t4":  # A single update with a total, but no predecessor.
                updates.insert(0, (tid, total - 10))
            for turn_id, tokens in updates:
                event("thread/tokenUsage/updated", {"threadId": "s", "turnId": turn_id, "tokenUsage": {
                    "total": {"inputTokens": tokens, "cachedInputTokens": tokens // 2,
                              "outputTokens": tokens // 10, "reasoningOutputTokens": tokens // 10},
                    "last": {"totalTokens": 5}}})
        event("thread/tokenUsage/updated", {"threadId": "other", "turnId": tid, "tokenUsage": {
            "total": {"inputTokens": 9999, "outputTokens": 9999}}})
        event("item/completed", {"threadId": "s", "item": {"type": "agentMessage", "text": '{"reply":"ok"}',
                                                         "usage": {"totalTokens": 9999}}})
        event("turn/completed", {"threadId": "s", "turn": {"id": tid, "status": "completed"}})
        return {"turn": {"id": tid}}

    connection = SimpleNamespace(session=None, root=tmp_path, call=call, send=lambda **kwargs: None)
    monkeypatch.setattr(rpc, "_connection", lambda *args: nullcontext(connection))
    monkeypatch.setattr(h, "_binary", lambda backend: "offline")
    monkeypatch.setattr(h, "_env", lambda backend: {})
    pm = create_orchestrator(tmp_path, harness_config=m.ProjectHarnessConfig(default_backend="codex"))
    with pm.store as db:
        db.create_project("p", "initial", "snap")
        for _ in range(5):
            pm.runner.discussion("p", "pm", "pm", [{"content": "private"}], Reply, [], "session")
        records = history(db)
        assert [r["total_tokens"] for r in records] == [88, 55, None, None, 33]
        assert [r["session_reused"] for r in records] == [False, True, True, True, True]
        assert all(row["model"] == "runtime" and row["model_source"] == "runtime" for row in records)
        assert records[1]["cached_input_tokens"] == 25 and records[1]["reasoning_tokens"] == 5
        assert db.usage_summary("p")["totals"]["reused_calls"] == 4
        assert "private" not in str(records)


def test_acp_uses_only_reported_prompt_usage_not_context_capacity_or_content(tmp_path, monkeypatch):
    results = iter([{}, {"usage": {"inputTokens": 12, "outputTokens": 4, "totalTokens": 16, "cachedReadTokens": 6}}])

    def call(method, params, event):
        event("session/update", {"sessionId": "s", "update": {"sessionUpdate": "usage_update", "used": 5000}})
        event("session/update", {"sessionId": "s", "update": {"sessionUpdate": "agent_message_chunk",
             "content": {"type": "text", "text": '{"reply":"totalTokens 777"}'}}})
        return {"stopReason": "end_turn", **next(results)}

    connection = SimpleNamespace(session="s", root=tmp_path, call=call)
    monkeypatch.setattr(rpc, "_connection", lambda *args: nullcontext(connection))
    monkeypatch.setattr(h, "_binary", lambda backend: "offline")
    monkeypatch.setattr(h, "_env", lambda backend: {})
    pm = create_orchestrator(tmp_path, harness_config=m.ProjectHarnessConfig(default_backend="antigravity"))
    with pm.store as db:
        db.create_project("p", "initial", "snap")
        for _ in range(2):
            pm.runner.discussion("p", "pm", "pm", [{"content": "private"}], Reply, [], "session")
        first, second = history(db)
        assert first["total_tokens"] is None and first["source"] == "unavailable"
        assert second["total_tokens"] == 16 and second["cached_input_tokens"] == 6


@pytest.mark.parametrize("backend", ["codex", "antigravity"])
def test_native_fallback_is_one_call_and_only_reports_final_envelope(tmp_path, monkeypatch, backend):
    def fallback(args, root, backend, prompt, timeout_seconds, on_line, *, deadline):
        deadline.submitted = True
        if backend == "codex":
            Path(args[args.index("-o") + 1]).write_text('{"reply":"offline"}')
            on_line(b'{"type":"turn.completed","usage":{"input_tokens":18,"cached_input_tokens":4,"output_tokens":7}}')
        else:
            on_line(b'{"event":"result","result":{"structured_output":{"reply":"offline"},"usageMetadata":'
                    b'{"promptTokenCount":18,"cachedContentTokenCount":4,"candidatesTokenCount":7}}}')

    monkeypatch.setattr(h, "run_primary", Mock(side_effect=rpc.TransportUnavailable()))
    monkeypatch.setattr(h, "_stream", fallback)
    monkeypatch.setattr(h, "_binary", lambda backend: "offline")
    monkeypatch.setattr(h, "_env", lambda backend: {})
    pm = create_orchestrator(tmp_path, harness_config=m.ProjectHarnessConfig(default_backend=backend))
    with pm.store as db:
        db.create_project("p", "initial", "snap")
        pm.runner.discussion("p", "pm", "pm", [{"content": "private"}], Reply, [], "session")
        row, = history(db)
        assert row["total_tokens"] == 25 and row["cached_input_tokens"] == 4 and row["session_reused"] is None


def test_usage_api_is_authenticated_scoped_paged_and_purged(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "offline")
    create = Mock(side_effect=[response(model="model-1", counters={"prompt_tokens": 12, "completion_tokens": 2}),
                               response(model="model-2", counters={"total_tokens": 18})])
    monkeypatch.setattr(server, "OpenAICompatibleClient", lambda config: custom_client(create))
    url = "/api/projects/p"
    with TestClient(server.create_app(tmp_path, auth_token="test")) as client:
        assert client.post(url + "/usage", json={}).status_code == 401
        client.headers.update({"X-PM-Token": "test"})
        first = client.post("/api/projects", json={"project_id": "p", "mode": "live", "workflow": "chat",
                                                     "user_request": "private-user-message", "sync": True})
        first.raise_for_status()
        session = {"workspace": str(tmp_path), "created_at": first.json()["created_at"]}
        client.post(url + "/turn", json={"text": "private-new-message", "sync": True}).raise_for_status()
    with TestClient(server.create_app(tmp_path)) as client:
        def read(**params):
            return client.post(url + "/usage", json={**session, "group_by": "model", "limit": 1, **params})

        assert read(workspace="other").status_code == read(created_at="old").status_code == 409
        assert read(group_by="invalid").status_code == read(limit=51).status_code == 422
        first, second = read(), read(offset=1)
        assert first.json()["has_more"] and not second.json()["has_more"]
        assert first.json()["totals"]["total_tokens"] == 32
        assert {r.json()["groups"][0]["model"] for r in (first, second)} == {"model-1", "model-2"}
        assert "private" not in first.text and "private" not in second.text
        client.post(url + "/session", json={**session, "action": "trash"}).raise_for_status()
        assert read().status_code == 409
        client.post(url + "/session", json={**session, "action": "purge"}).raise_for_status()
        assert read().status_code == 404
    path = tmp_path / ".pm-agent" / "state.db"
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT COUNT(*) FROM usage_ledger").fetchone()[0] == 0
        db.execute("DROP TABLE usage_ledger")  # Simulate a pre-ledger database.
    with StateStore(path) as store:
        store.create_project("p", "new", "snap")
        assert store.usage_summary("p")["totals"]["calls"] == 0
