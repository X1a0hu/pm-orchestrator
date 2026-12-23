"""Offline, host-side tests of durable memory, traceability and private handoffs."""

import base64
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from pm_orchestrator import conversation as c, memory, models as m, server
from pm_orchestrator.harnesses import RoutingAgentRunner
from pm_orchestrator.interfaces import OrchestratorError
from pm_orchestrator.orchestrator import create_orchestrator
from pm_orchestrator.state import StateStore


@pytest.fixture
def store(tmp_path):
    with StateStore(tmp_path / "project.db") as db:
        for pid in ("p", "other"):
            db.create_project(pid, "build", "s1")
        yield db


def change(store, action="add", item=None, kind="todo", **fields):
    if item:
        fields.update(item_id=item.item_id, version=item.version)
        kind = item.kind
    return memory.edit_memory(store, "p", memory.MemoryEdit(action=action, kind=kind, **fields))


def test_pending_todos_outlive_short_history_and_empty_model_responses(tmp_path):
    prompts = []

    class Client:
        def complete_json(self, messages, schema, **kwargs):
            prompt = json.loads(messages[-1]["content"])
            prompts.append(prompt)
            if prompt["message"] == "remember this request":
                return schema(reply="remembered", follow_up="T123", memory="head" + "m" * 9000 + "TAIL")
            return schema(reply="in progress", follow_up="")

    def create():
        return create_orchestrator(tmp_path, llm=Client(), harness_config=m.ProjectHarnessConfig(default_model="one"))

    pm = create()
    with pm.store as db:
        db.create_project("p", "first", pm.workspace.compute_snapshot())
        c.discuss(pm, "p", c.Turn(text="first"))
        c.discuss(pm, "p", c.Turn(text="remember this request"))
        todo, = db.memory_entries("p")
        assert todo.text == db.workflow("p").follow_up == "T123"
        assert todo.source_id == db.list_messages("p")[2].message_id
        for index in range(23):
            db.save_message(m.ConversationMessage(message_id=f"older-{index}", project_id="p", role="pm",
                            actor="pm", kind="chat", content="other"))
        for index in range(18):
            db.save_message(m.ConversationMessage(message_id=f"notice-{index}", project_id="p", role="system",
                            actor="system", kind="status", content="ignored"))
        flow = db.workflow("p")
        flow.mode = "execute"
        db.save_workflow("p", flow)
    pm = create()
    with pm.store as db:
        c.discuss(pm, "p", c.Turn(text="progress?"), follow_up=True)
        data = prompts[-1]
        assert len(data["memory"]) <= 5000 and data["memory"].startswith("head") and data["memory"].endswith("TAIL")
        assert len(data["recent"]) == 16 and "ignored" not in str(data["recent"])
        assert data["referenced_history"][0]["text"] == "remember this request"
        assert data["project_notes"]["todos"]["items"][0]["item_id"] == todo.item_id
        assert db.workflow("p").follow_up == "T123" and db.memory_entries("p") == [todo]


def test_structured_drafts_deduplicate_and_never_reopen_or_auto_confirm(store):
    reply = c.Reply(reply="ok", todos=[dict(text="add export", owner="dev", target_revision=2)],
                    decisions=["Preserve old wire format"], follow_up="- Add export")
    for _ in range(2):
        memory.record_turn(store, "p", store.workflow("p"), "msg-1", reply)
    assert store.memory_counts("p") == {"open": 1, "proposed": 1}
    todo, = store.memory_entries("p", kind="todo")
    assert (todo.owner, todo.target_revision, todo.source_id) == ("dev", 2, "msg-1")
    change(store, "cancel", todo)
    decision, = store.memory_entries("p", kind="decision")
    change(store, "withdraw", decision)
    memory.record_turn(store, "p", store.workflow("p"), "msg-2", reply)
    assert store.memory_counts("p") == {"cancelled": 1, "withdrawn": 1}
    assert not store.workflow("p").follow_up
    assert len(store.memory_entries("p", history=True)) == 4
    assert not store.memory_entries("other")


def test_mixed_legacy_and_structured_todos_survive_stale_workflow_writers(store):
    stale = store.workflow("p")
    draft = c.Reply(reply="initial", todos=[dict(text="publish docs", owner="writer")])
    final = c.Reply(reply="final", todos=[dict(text="fix API", owner="dev")],
                    follow_up="- publish docs\n- Check examples\n- fix API")
    memory.record_turn(store, "p", store.workflow("p"), "msg-1", final, prior=[draft])
    todos = store.memory_entries("p", kind="todo")
    assert {t.text: t.owner for t in todos} == {"publish docs": "writer", "fix API": "dev", "Check examples": ""}
    store.save_workflow("p", stale)
    assert set(store.workflow("p").follow_up.splitlines()) == {t.text for t in todos}
    for item in todos:
        change(store, "complete", item, evidence="docs run")
    memory.record_turn(store, "p", stale, "msg-2", c.Reply(reply="status"))
    assert not store.workflow("p").follow_up and store.memory_counts("p") == {"done": 3}


def test_explicit_changes_version_history_dependency_validation_and_evidence(store):
    one = change(store, text="model design")
    two = change(store, text="implement", dependencies=[one.item_id])
    with pytest.raises(OrchestratorError, match="循环"):
        change(store, "update", one, dependencies=[two.item_id])
    with pytest.raises(OrchestratorError, match="依赖"):
        change(store, "start", two)
    with pytest.raises(OrchestratorError, match="依据"):
        change(store, "complete", one)
    with pytest.raises(OrchestratorError, match="依赖此项"):
        change(store, "cancel", one)
    done = change(store, "complete", one, evidence="review-42")
    assert done.version == 2 and done.evidence == "review-42" and done.status == "done"
    assert store.workflow("p").follow_up == "implement"
    with pytest.raises(OrchestratorError, match="版本"):
        change(store, "update", one, text="stale overwrite")
    running = change(store, "start", two)
    with pytest.raises(OrchestratorError, match="依赖此项"):
        change(store, "reopen", done)
    revised = change(store, "update", running, text="implement v2", owner="dev", target_revision=3)
    assert [e.version for e in store.memory_entries("p", history=True, query=two.item_id)] == [3, 2, 1]
    assert not store.memory_entries("p", query="stale overwrite")
    assert [e.item_id for e in store.memory_entries("p", limit=1)] == [two.item_id]
    assert store.memory_entries("p", limit=1, offset=1) == [done]
    assert change(store, "complete", revised, evidence="evidence-1").status == "done"
    assert store.memory_counts("p") == {"done": 2}
    assert not store.workflow("p").follow_up


def test_concurrent_updates_are_serialized_without_overwrite(store):
    item = change(store, text="old")

    def edit(text):
        try:
            return change(store, "update", item, text=text)
        except OrchestratorError:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        winners = list(filter(None, pool.map(edit, ["new-one", "new-two"])))
    assert len(winners) == 1 and store.memory_entries("p") == winners
    assert len(store.memory_entries("p", history=True)) == 2


def _order(**updates):
    defaults = dict(project_id="p", instance_id="dev", role_id="implementer", order_id="w", attempt_id="a1",
                    title="implement", goal="work", spec_version=1, base_snapshot="s1", read_scope=["src"],
                    allowed_tools=["read_file"], write_scope=["src"])
    return m.WorkOrder(**{**defaults, **updates})


def _spec(pid="p", version=1):
    return m.UnifiedSpec(project_id=pid, version=version, status="locked", summary="build",
        clauses=[dict(clause_id="C", title="constraint", owner_instance_id="dev", details="work")],
        acceptance_criteria=[dict(id="A", description="verify", verifiable_by="qa")])


def _delivery(order):
    return m.Deliverable(order_id=order.order_id, attempt_id=order.attempt_id, role_id=order.role_id,
        instance_id=order.instance_id, spec_version=order.spec_version, base_snapshot=order.base_snapshot,
        result_snapshot="s2", summary="worker only token=hidden_value", changed_files=["src/a", "src/.env", "other/b"],
        unresolved_issues=["remaining work"],
        self_check_commands=[dict(command="secret command", exit_code=1, stdout_excerpt="secret output")])


def test_private_worker_notes_scoped_sanitized_versioned_and_never_serialized(store):
    order = _order()
    memory.remember_execution(store, order, _delivery(order))
    notes = memory.execution_context(store, order, _spec())
    handoff, = notes["private_handoffs"]
    assert handoff["needs_recheck"] and handoff["source_id"] == "a1"
    assert "worker only" in str(notes) and "remaining work" in str(notes) and "src/a" in str(notes)
    assert all(value not in str(notes) for value in ("hidden_value", "secret", ".env", "other/b"))
    order.context_notes = notes
    store.save_work_order(order)
    assert "worker only" not in order.model_dump_json() and not store.get_work_order("w").context_notes
    assert "worker only" not in str(store.memory_headers("p"))
    for updates in (dict(role_id="qa"), dict(instance_id="another"), dict(read_scope=[]),
                    dict(allowed_tools=[]), dict(allowed_environments=[]), dict(project_id="other")):
        target = _order(**updates)
        assert "private_handoffs" not in memory.execution_context(store, target, _spec(target.project_id))
    current = _order(attempt_id="a2", base_snapshot="s2")
    answer = _order(attempt_id="a-help", answer_for="w", order_id="help")
    assert "private_handoffs" not in memory.execution_context(store, answer, _spec())
    memory.remember_execution(store, answer, _delivery(answer))
    assert memory.execution_context(store, answer, _spec())["private_handoffs"][0]["source_id"] == "a-help"
    assert not memory.execution_context(store, current, _spec())["private_handoffs"][0]["needs_recheck"]
    memory.remember_execution(store, current, _delivery(current))
    newer = _order(spec_version=2, base_snapshot="s2")
    results = memory.execution_context(store, newer, _spec(version=2))["private_handoffs"]
    assert [i["source_id"] for i in results] == ["a2", "a1"] and all(i["needs_recheck"] for i in results)
    assert not memory.execution_context(store, newer, _spec(version=1))


def test_decisions_are_recipient_and_revision_scoped_and_cannot_change_an_approved_plan(store):
    plan = m.DraftPlan(revision=1, token="one-use", snapshot="s1", content="build", write_scope=["src"])
    store.save_workflow("p", m.Workflow(mode="plan", revision=1, plan=plan))
    active = change(store, kind="decision", text="keep API", applies_to=["dev"], target_revision=1)
    future = change(store, kind="decision", text="future revision", target_revision=2)
    change(store, "confirm", future)
    change(store, kind="decision", text="proposal")
    active = change(store, "confirm", active)
    change(store, text="deferred work")
    c.confirm_plan(store, "p", plan)
    later = change(store, kind="decision", text="added later")
    change(store, "confirm", later)
    assert store.workflow("p").decision_refs == {active.item_id: 2}
    notes = memory.execution_context(store, _order(), _spec())
    assert "keep API" in str(notes)
    assert all(s not in str(notes) for s in ("future revision", "added later", "proposal", "deferred work", "one-use"))
    assert "keep API" not in str(memory.execution_context(store, _order(instance_id="other"), _spec()))
    updated = change(store, "update", active, text="new text")
    assert updated.status == "proposed" and updated.version == 3
    change(store, "confirm", updated)
    assert "confirmed_decisions" not in memory.execution_context(store, _order(), _spec())
    assert store.workflow("p").plan == plan


def test_explicit_legacy_memo_adds_a_todo_without_erasing_prior_entries(store):
    original = change(store, text="earlier item")
    stale = store.workflow("p")
    store.save_workflow("p", m.Workflow(mode="execute", revision=2, follow_up="new item"))
    memory.record_turn(store, "p", store.workflow("p"), "status", c.Reply(reply="ok", follow_up=""))
    assert store.workflow("p").follow_up == "new item"
    assert {i.text for i in store.memory_entries("p")} == {"new item", "earlier item"}
    change(store, "complete", original, evidence="done")
    store.save_workflow("p", stale)
    assert store.workflow("p").follow_up == "new item"
    assert store.memory_counts("p") == {"done": 1, "open": 1}


def test_legacy_memo_imported_once_and_all_memory_deleted_by_purge(tmp_path):
    path = tmp_path / "legacy.db"
    with StateStore(path) as db:
        db.create_project("p", "build", "s1")
    # Insert the pre-migration shape directly. The current save API imports on write.
    with sqlite3.connect(path) as legacy:
        legacy.execute("INSERT INTO workflows(project_id, data) VALUES('p', ?)",
                       (json.dumps({"follow_up": "legacy one\nlegacy two", "revision": 4}),))
    legacy.close()
    with StateStore(path) as db:
        todo, = db.memory_entries("p")
        assert todo.updated_by == "legacy" and todo.source_revision == 4 and "legacy two" in todo.text
        change(db, "complete", todo, evidence="resolved")
        db.save_memory("p", m.AgentMemory(actor="pm", session_id="old", summary="old"))
        db.save_memory_source("p", m.MemorySource(source_id="id", actor="qa", text="answer"))
    with StateStore(path) as db:
        assert db.memory_counts("p") == {"done": 1}
        created = db.get_project_meta("p")["created_at"]
        db.change_session("p", "trash", created_at=created)
        db.change_session("p", "purge", created_at=created)
        db.create_project("p", "replacement", "s1")
        assert not db.memory_entries("p", history=True)
        assert not db.memory_versions("p", "pm") and not db.memory_headers("p")
        assert not db.memory_sources("p") and not db.workflow("p").follow_up


def test_advisor_tail_and_project_scoped_recall_without_private_notes(tmp_path, monkeypatch):
    pm = create_orchestrator(tmp_path, harness_config=m.ProjectHarnessConfig(default_model="offline"))
    calls = []
    with pm.store as db:
        db.create_project("p", "question", "s1")
        db.create_project("other", "question", "s1")
        db.save_memory_source("other", m.MemorySource(source_id="foreign", actor="qa", text="foreign answer"))
        db.save_message(m.ConversationMessage(message_id="approval", project_id="p", actor="pm", role="pm",
                                              kind="approval_request", content="approval payload"))

        def reply(pid, role, actor, messages, schema, images, session):
            prompt = json.loads(messages[-1]["content"])
            calls.append((actor, prompt))
            if role == "ui":
                assert "pm private" not in str(prompt)
                return schema(reply="START" + "x" * 9000 + "MIDDLE" + "x" * 9000 + "token=hidden_value END",
                              memory="advisor private")
            assert "advisor private" not in str(prompt)
            if "advice" not in prompt:
                return schema(reply="check", consult=["ui"], memory="pm private")
            if "recalled" not in prompt:
                assert prompt["advice"]["ui"].endswith("END") and "MIDDLE" not in prompt["advice"]["ui"]
                return schema(reply="", recall=[dict(source_id=prompt["advice_refs"]["ui"], start=8990)])
            assert "MIDDLE" in str(prompt["recalled"])
            return schema(reply="finished")

        monkeypatch.setattr(pm.runner, "discussion", reply)
        c.discuss(pm, "p", c.Turn(text="question"))
        assert [actor for actor, _ in calls] == ["pm", "consult:ui", "pm", "pm"]
        assert "hidden_value" not in str(calls)
        assert not db.memory_sources("p", source_id="approval") and not db.memory_sources("p", source_id="foreign")
        with pytest.raises(OrchestratorError, match="来源"):
            change(db, text="invalid ref", source_id="foreign")
        found, = db.memory_sources("p", query="MIDDLE")
        assert found.message_id and "hidden_value" not in found.text and found.actor == "consult:ui"
        assert "MIDDLE" in memory.recall(db, "p", [memory.Recall(query="middle")])[0]["text"]
        assert all(s not in str(db.memory_sources("p")) for s in ("private", "approval payload", "foreign"))


def test_credentials_are_redacted_before_source_matching_offset_and_excerpt(store):
    # Include both ordinary messages and raw advice saved by an older client.
    for index, text in enumerate(("VISIBLE-704 first", "token=VISIBLE-704", "VISIBLE-704 last",
                                  "before token=UltraSecret98765 after")):
        store.save_message(m.ConversationMessage(message_id=f"turn-{index}", project_id="p", actor="user", role="user",
                          kind="chat", content=text, created_at=f"2026-01-01T00:00:0{index}Z"))
    store.save_memory_source("p", m.MemorySource(source_id="legacy-advice", actor="qa", text="password='UltraSecret98765'",
                                                created_at="2026-01-01T00:00:04Z"))
    for guess in ("UltraSecret98765", "ultrasecret", "98765", "wrong-guess", "token="):
        assert store.memory_sources("p", query=guess) == []
        assert store.memory_sources("p", source_id="turn-3", query=guess) == []
        assert memory.recall(store, "p", [memory.Recall(query=guess)]) == []
    assert [i.source_id for i in store.memory_sources("p", query="已隐藏")] == ["legacy-advice", "turn-3", "turn-1"]
    assert [i.source_id for i in store.memory_sources("p", query="visible-704", limit=1, offset=1)] == ["turn-0"]
    page, = memory.recall(store, "p", [memory.Recall(query="visible-704", offset=1)])
    assert page["source_id"] == "turn-0"
    assert not memory.recall(store, "p", [memory.Recall(query="visible-704", offset=2)])
    source, = store.memory_sources("p", source_id="turn-3")
    assert source.text == "before [已隐藏] after"
    tail, = memory.recall(store, "p", [memory.Recall(source_id=source.source_id, start=source.text.index("after"))])
    assert tail["text"] == "after" and tail["next_start"] is None
    assert "UltraSecret98765" in store.list_messages("p")[-1].content


def test_legacy_note_credentials_are_neither_searchable_nor_recalled(store):
    legacy = m.MemoryEntry(item_id="decision-legacy", kind="decision", status="proposed", updated_by="legacy",
        text="use password=hidden-text", owner="token=hidden-owner", evidence="api_key=hidden-proof",
        applies_to=["secret=hidden-role"])
    store.change_memory("p", lambda notes, flow: [legacy])
    for guess in ("hidden-text", "hidden-owner", "hidden-proof", "hidden-role"):
        assert not store.memory_entries("p", query=guess, history=True)
        assert not memory.recall(store, "p", [memory.Recall(collection="decision", query=guess)])
    visible, = store.memory_entries("p", query="已隐藏")
    assert visible.text == "use [已隐藏]" and visible.owner == visible.evidence == "[已隐藏]"
    assert visible.applies_to == ["[已隐藏]"]
    assert "hidden-" not in str(memory.planning_context(store, "p"))
    assert "hidden-" not in str(memory.recall(store, "p", [memory.Recall(source_id=visible.item_id)]))
    assert "hidden-" not in str(change(store, "confirm", visible))


def test_api_and_pm_recall_do_not_reveal_matching_credential_guesses(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "offline")
    monkeypatch.delenv("PM_AUTH_TOKEN", raising=False)
    prompts = []

    def reply(self, pid, role, actor, messages, schema, images, session):
        prompt = json.loads(messages[-1]["content"])
        prompts.append(prompt)
        if prompt["message"] == "recall ordinary" and "recalled" not in prompt:
            return schema(reply="", recall=[dict(query="UltraSecret98765"), dict(query="wrong-guess")])
        return schema(reply="processed")

    monkeypatch.setattr(RoutingAgentRunner, "discussion", reply)
    with TestClient(server.create_app(tmp_path)) as client:
        client.post("/api/projects", json=dict(mode="live", project_id="p", user_request="first token=UltraSecret98765",
                    workflow="chat", sync=True)).raise_for_status()
        client.post("/api/projects/p/turn", json=dict(text="second password=UltraSecret98765", mode="chat", sync=True)
                    ).raise_for_status()
        project, = client.get("/api/projects").json()["projects"]
        session = dict(workspace=str(tmp_path), created_at=project["created_at"], view="sources", limit=1)

        def search(query, offset=0, source_id=""):
            response = client.post("/api/projects/p/memory/search", json=dict(session, query=query,
                                   offset=offset, source_id=source_id))
            response.raise_for_status()
            return response.json()

        empty = {"rows": [], "has_more": False}
        assert search("UltraSecret98765") == search("wrong-guess") == empty
        page1, page2 = search("[已隐藏]"), search("[已隐藏]", 1)
        assert page1["has_more"] and not page2["has_more"]
        assert page1["rows"][0]["text"] == "second [已隐藏]"
        assert page2["rows"][0]["text"] == "first [已隐藏]"
        assert search("UltraSecret98765", source_id=page1["rows"][0]["source_id"]) == empty
        assert search("[已隐藏]", 2) == empty
        client.post("/api/projects/p/turn", json=dict(text="recall ordinary", mode="chat", sync=True)).raise_for_status()
        assert prompts[-1]["recalled"] == []
        assert "UltraSecret98765" not in str(prompts)


def test_memory_http_is_session_bound_and_private_reset_is_explicit(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "offline")
    monkeypatch.delenv("PM_AUTH_TOKEN", raising=False)
    calls = []

    def reply(self, pid, role, actor, messages, schema, images, session):
        calls.append(json.loads(messages[-1]["content"]))
        return schema(reply="ok", memory="private notes", follow_up="later", decisions=["keep endpoint"])

    monkeypatch.setattr(RoutingAgentRunner, "discussion", reply)
    with TestClient(server.create_app(tmp_path)) as client:
        created = client.post("/api/projects", json=dict(mode="live", project_id="p", user_request="hi",
                              workflow="chat", sync=True)).json()
        assert created["memory_counts"] == {"open": 1, "proposed": 1}
        project, = client.get("/api/projects").json()["projects"]
        url = "/api/projects/p/memory"
        ids = dict(workspace=str(tmp_path), created_at=project["created_at"])
        for mismatch in ({"workspace": "/another"}, {"created_at": "stale"}):
            assert client.post(url + "/search", json={**ids, **mismatch, "view": "todo"}).status_code == 409
        response = client.post(url + "/search", json={**ids, "view": "members"})
        assert "private notes" not in response.text and "session_id" not in response.text
        member, = response.json()["rows"]
        todo, = client.post(url + "/search", json={**ids, "view": "todo"}).json()["rows"]
        edit = dict(action="complete", kind="todo", item_id=todo["item_id"], version=1, evidence="test 3")
        assert client.post(url, json={**ids, "edit": edit}).json()["status"] == "done"
        assert client.post(url, json={**ids, "edit": edit}).status_code == 409
        result = client.post(url + "/search", json={**ids, "view": "history", "limit": 1}).json()
        assert result["has_more"] and result["rows"][0]["evidence"] == "test 3"
        assert client.post(url + "/forget", json={**ids, "actor": "pm", "updated_at": "stale"}).status_code == 409
        assert client.post(url + "/forget", json={**ids, "actor": "pm", "updated_at": member["updated_at"]}).status_code == 204
        assert not client.post(url + "/search", json={**ids, "view": "members"}).json()["rows"]
        client.post("/api/projects/p/turn", json=dict(text="how?", mode="chat", sync=True)).raise_for_status()
        assert not calls[-1]["memory"]
        assert client.get("/api/projects/p").json()["memory_counts"] == {"done": 1, "proposed": 1}


def test_budget_preserves_relevant_and_recallable_items(store):
    first = change(store, text="T123 old " + "x" * 3800 + " remember the end")
    for index in range(48):
        change(store, text=f"later item {index} " + "y" * 350)
    planning = memory.planning_context(store, "p", "please explain T123")
    assert planning["todos"]["items"][0]["item_id"] == first.item_id
    assert "remember the end" in str(planning) and planning["todos"]["omitted"] > 0
    ref = planning["todos"]["omitted_ids"][0]
    page, = memory.recall(store, "p", [memory.Recall(source_id=ref)])
    assert page["item_id"] == ref and page["next_start"] is None
    first_page, = memory.recall(store, "p", [memory.Recall(collection="todo", query="T123")])
    last_page, = memory.recall(store, "p", [memory.Recall(source_id=first.item_id, start=first_page["next_start"])])
    assert first_page["text"] + last_page["text"] == first.text
    assert len(store.workflow("p").follow_up) <= 5000 and len(store.memory_entries("p")) == 49
    change(store, "cancel", first)
    planning = memory.planning_context(store, "p", "T123")
    assert planning["closed"]["items"][0]["item_id"] == first.item_id
    assert first.item_id not in str(planning["todos"])


def test_credential_redaction_and_attachment_exclusion_before_archiving(store):
    assert memory.redact("pm_orchestrator") == "pm_orchestrator"
    google_key = "AIza" + "aB_-9" * 7
    assert memory.redact(f"顾问 {google_key} 已接入") == "顾问 [已隐藏] 已接入"
    assert memory.redact("AIza 示例") == "AIza 示例"
    sensitive = 'password="two words"\nAuthorization: Basic abc123\n---' \
                '\n-----BEGIN PRIVATE KEY-----\nraw-value\n-----END PRIVATE KEY-----'
    entry = change(store, text=sensitive)
    assert all(text not in entry.text for text in ("two words", "abc123", "raw-value"))
    reply = c.Reply(reply="ok", follow_up="verbatim\nattachment", decisions=["allow verbatim\nattachment"],
                    todos=[dict(text="handle attachment", owner="verbatim\nattachment")])
    memory.record_turn(store, "p", store.workflow("p"), "msg-2", reply,
                       documents=[{"text": "verbatim\nattachment"}])
    assert "verbatim" not in str(store.memory_entries("p"))
    for index, metadata in enumerate(({"attachments": ["data.txt"]}, {"from_attachments": True})):
        store.save_message(m.ConversationMessage(message_id=f"M-{index}", project_id="p", role="user",
                           actor="user", kind="request", content="sensitive attached turn", metadata=metadata))
    assert not store.memory_sources("p")
    assert "sensitive attached turn" not in str(memory.recent_context(store.list_messages("p"), {}))


@pytest.mark.parametrize(("mime", "data"), [("text/plain", b"private document"), ("image/png", b"\x89PNG\r\n\x1a\n")])
def test_attached_turn_keeps_editable_todos_and_decisions_without_source_links(tmp_path, monkeypatch, mime, data):
    monkeypatch.setenv("OPENAI_API_KEY", "offline")
    monkeypatch.delenv("PM_AUTH_TOKEN", raising=False)

    def reply(self, pid, role, actor, messages, schema, images, session):
        return schema(reply="sensitive response", decisions=["keep labels"], todos=[dict(text="review labels")])

    monkeypatch.setattr(RoutingAgentRunner, "discussion", reply)
    attachment = dict(name="brief", mime=mime, data=base64.b64encode(data).decode())
    with TestClient(server.create_app(tmp_path)) as client:
        created = client.post("/api/projects", json=dict(mode="live", project_id="p", workflow="chat", sync=True,
                              user_request="sensitive request", attachments=[attachment]))
        created.raise_for_status()
        ids = dict(workspace=str(tmp_path), created_at=created.json()["created_at"])
        url = "/api/projects/p/memory"
        assert not client.post(url + "/search", json={**ids, "view": "sources"}).json()["rows"]
        for kind in ("todo", "decision"):
            item, = client.post(url + "/search", json={**ids, "view": kind}).json()["rows"]
            assert not item["source_id"]
            fields = dict(action="update", kind=kind, item_id=item["item_id"], version=1, text="revised")
            result = client.post(url, json={**ids, "edit": fields})
            result.raise_for_status()
            assert not result.json()["source_id"]
        history = client.post(url + "/search", json={**ids, "view": "history"}).json()["rows"]
        assert len(history) == 4 and all(not item["source_id"] for item in history)
        assert "private document" not in str(history) and "sensitive" not in str(history)


def test_old_attachment_sources_hidden_and_repairable_on_edit_after_restart(tmp_path):
    path = tmp_path / "old.db"
    with StateStore(path) as db:
        db.create_project("p", "start", "s1")
        db.create_project("other", "start", "s1")
        for actor, metadata in [("user", {"attachments": ["note.txt"]}), ("pm", {"from_attachments": True})]:
            db.save_message(m.ConversationMessage(message_id="legacy-" + actor, project_id="p", role=actor, actor=actor,
                            kind="chat", content="sensitive", metadata=metadata))
        # Simulate notes created by the earlier implementation with non-public source ids.
        memory.record_turn(db, "p", db.workflow("p"), "legacy-user", c.Reply(reply="ok", follow_up="task"))
        memory.record_turn(db, "p", db.workflow("p"), "legacy-pm", c.Reply(reply="ok", decisions=["rule"]))
        db.save_message(m.ConversationMessage(message_id="legacy-user", project_id="other", role="user", actor="user",
                        kind="chat", content="normal conversation"))
        memory.record_turn(db, "other", db.workflow("other"), "legacy-user", c.Reply(reply="ok", follow_up="other"))
    with StateStore(path) as db:
        assert db.memory_entries("other")[0].source_id == "legacy-user"
        assert not db.memory_sources("p") and not db.memory_entries("p", history=True, query="legacy-user")
        todo, = db.memory_entries("p", kind="todo")
        decision, = db.memory_entries("p", kind="decision")
        assert not todo.source_id and not decision.source_id
        with pytest.raises(OrchestratorError, match="来源"):
            change(db, "update", todo, text="different", source_id="legacy-pm")
        with pytest.raises(OrchestratorError, match="来源"):
            change(db, text="new", source_id="legacy-user")
        assert change(db, "update", todo, text="new task", source_id="legacy-user").version == 2
        assert change(db, "update", decision, text="new rule").version == 2
        history = db.memory_entries("p", history=True)
        assert len(history) == 4 and not any(i.source_id for i in history)
        assert not memory.recall(db, "p", [memory.Recall(source_id="legacy-pm")])


def test_search_matches_values_only_and_applies_before_pagination(store):
    store.save_memory_source("p", m.MemorySource(source_id="msg-reference", actor="ui", text="message"))
    one = change(store, text="Add Export", owner="UI-Lead", source_id="msg-reference")
    two = change(store, text="second", dependencies=[one.item_id])
    three = change(store, kind="decision", text="keep format", applies_to=["ReleaseBot"])
    done = change(store, "complete", one, evidence="ticket-Q456")
    for query in ("owner", "item_id", "source_id", "dependencies", "applies_to", "evidence", "version",
                  "status", "open", "updated_at", "[]", '\"'):
        assert not store.memory_entries("p", query=query, history=True)
    assert store.memory_entries("p", query="UI-lead") == [done]
    assert store.memory_entries("p", query="export") == [done]
    assert store.memory_entries("p", query="msg-reference") == [done]
    assert store.memory_entries("p", query="Q456") == [done]
    assert store.memory_entries("p", query="releasebot") == [three]
    assert store.memory_entries("p", query=one.item_id, limit=1) == [two]
    assert store.memory_entries("p", query=one.item_id, limit=1, offset=1) == [done]
    assert store.memory_entries("p", query="export", history=True) == [done, one]
    assert not memory.recall(store, "p", [memory.Recall(collection="todo", query="owner")])
    actual_match = change(store, text="appoint an owner")
    assert store.memory_entries("p", query="owner") == [actual_match]


def test_confirmed_team_memory_reaches_workers_but_scoped_notes_stay_out_of_common_brief(tmp_path):
    from pm_orchestrator.cli import DemoRunner

    seen = {}

    class Team(DemoRunner):
        harness_config = m.ProjectHarnessConfig(default_model="test")

        def discussion(self, pid, role, actor, messages, schema, images, session):
            prompt = json.loads(messages[-1]["content"])
            if role == "ui":
                assert "only backend" not in str(prompt)
                return schema(reply="advice", memory="private consultant")
            if "advice" not in prompt:
                return schema(reply="check", consult=["ui"], todos=[dict(text="future todo")], memory="private PM")
            return schema(reply="ok", plan="implement contract", write_scope=["backend", "frontend"])

        def run_pm_intake(self, **kwargs):
            seen["intake"] = kwargs["user_request"]
            return super().run_pm_intake(**kwargs)

        def run_member_execution(self, **kwargs):
            order = kwargs["work_order"]
            seen[order.instance_id] = order.context_notes
            return super().run_member_execution(**kwargs)

    pm = create_orchestrator(tmp_path, harness_config=Team.harness_config)
    pm.runner.close()
    pm.runner = Team("contract", pm.workspace, pm.policy)
    with pm.store as db:
        db.create_project("p", "task", pm.workspace.compute_snapshot())
        for text, scope in (("public rule", []), ("only backend", ["backend"])):
            change(db, "confirm", change(db, kind="decision", text=text, applies_to=scope))
        c.discuss(pm, "p", c.Turn(text="plan", mode="plan"))
        assert db.workflow("p").follow_up == "future todo"
        plan = db.workflow("p").plan
        c.confirm_plan(db, "p", plan)
        c.execute(pm, "p", plan)
        assert set(seen) == {"backend", "frontend", "qa", "intake"}
        assert "items" in seen["backend"]["contract_refs"]
        for actor, context in seen.items():
            assert "public rule" in str(context)
            assert ("only backend" in str(context)) == (actor == "backend")
            assert all(s not in str(context) for s in ("private PM", "private consultant", "future todo"))
        for order in db.list_work_orders("p"):
            saved = db.memory("p", memory.worker_actor(order))
            assert saved and saved.source_id == order.attempt_id and saved.spec_version == order.spec_version
        assert "private consultant" not in db.get_project_detail("p").model_dump_json()
