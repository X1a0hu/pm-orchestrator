"""Project-scoped memory. Private handoffs are built for one specific recipient."""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Literal
from urllib.parse import quote
from uuid import uuid4

from pydantic import Field

from pm_orchestrator import models as m
from pm_orchestrator.interfaces import OrchestratorError
from pm_orchestrator.workspace import _opaque_path, _sensitive, in_scope


_CREDENTIAL = re.compile(
    r"(?i)(?:bearer\s+|authorization:\s*basic\s+|(?:api[_-]?key|password|token|secret|密钥|密码)[\"']?\s*[:=]\s*)"
    r"(?:\"[^\"\n]*\"|'[^'\n]*'|[\"']?[^\s,;，；\"']+)|(?<![a-z0-9])(?:sk-|ghp_|github_pat_)[a-z0-9_-]{8,}"
    r"|(?<![a-z0-9])pm_[a-z0-9_-]{24,}|(?<![a-z0-9])AIza[a-z0-9_-]{35}"
    r"|https?://[^/\s]+:[^/\s]+@|-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|$)")


def redact(text: str) -> str:
    return _CREDENTIAL.sub("[已隐藏]", text)


def redacted_request(request: m.HelpRequest) -> m.HelpRequest:
    """Match legacy deliveries and new inboxes without forwarding credentials."""
    return request.model_copy(update={"discovered_dependency": redact(request.discovered_dependency),
                                      "needed_capability": redact(request.needed_capability)})


def without_attachments(text: str, documents: list[dict]) -> str:
    for document in documents:
        text = text.replace(document["text"], "[附件原文已省略]")
    return text


def excerpt(text: str, limit: int) -> str:
    """Use both ends, reserving space for conclusions and an explicit truncation marker."""
    text = redact(text)
    if len(text) <= limit:
        return text
    marker = "\n…[中段已省略]…\n"
    budget = max(0, limit - len(marker))
    head = budget * 3 // 5
    return text[:head] + marker[:limit] + text[len(text) - (budget - head):]


def worker_actor(order: m.WorkOrder) -> str:
    # A read-only answer must neither inherit nor supersede the implementer's notebook.
    channel = "answer" if order.answer_for else "worker"
    return f"{channel}:{quote(order.role_id, safe='')}:{quote(order.instance_id, safe='')}"


def _scope_key(order: m.WorkOrder) -> str:
    # Historical summaries can describe file contents. Isolate even the same worker
    # if their read permissions have changed, including unrestricted -> no access.
    scope = None if order.read_scope is None else sorted(set(order.read_scope))
    tools = sorted(set(order.allowed_tools) & {"read_file", "list_files", "search_files", "diff_file", "run_command"})
    permissions = [scope, tools, order.allowed_commands]
    # Preserve the existing key for unrestricted environments after upgrade.
    if order.allowed_environments is not None:
        permissions.append(sorted(set(order.allowed_environments)))
    return hashlib.sha256(json.dumps(permissions).encode()).hexdigest()


def execution_context(store, order: m.WorkOrder, spec: m.UnifiedSpec) -> dict[str, Any]:
    if not hasattr(store, "memory") or spec.project_id != order.project_id or spec.version != order.spec_version:
        return {}
    notes: dict[str, Any] = {}
    pid, actor = order.project_id, worker_actor(order)
    scope_key = _scope_key(order)
    if hasattr(store, "memory_entries"):
        flow = store.workflow(pid)
        decisions = confirmed_decisions(store, pid, flow, order)
        if decisions:
            notes["confirmed_decisions"] = decision_context(decisions)
        notes["contract_refs"] = [c.contract_id for c in spec.contracts if c.contract_id in order.contract_ids]
    records = store.memory_versions(pid, actor) if hasattr(store, "memory_versions") else [store.memory(pid, actor)]
    handoffs = []
    for record in records:
        if not record or record.read_scope_key != scope_key:
            break
        handoffs.append(dict(
            summary=excerpt(record.summary, 600 if handoffs else 2600), source_id=record.source_id,
            spec_version=record.spec_version,
            needs_recheck=record.snapshot != order.base_snapshot or record.spec_version != order.spec_version,
        ))
    if handoffs:
        notes["private_handoffs"] = handoffs
    return notes


def remember_execution(store, order: m.WorkOrder, deliverable: m.Deliverable) -> None:
    if not hasattr(store, "save_memory") or (deliverable.attempt_id and order.attempt_id != deliverable.attempt_id) or any(
        getattr(order, key) != getattr(deliverable, key) for key in ("order_id", "role_id", "instance_id", "spec_version")
    ):
        return
    actor = worker_actor(order)
    files = [path for path in deliverable.changed_files if not _opaque_path(path) and not _sensitive(path)
             and (order.read_scope is None or in_scope(path, order.read_scope))]
    checks = [c for c in deliverable.self_check_commands if c.verification_eligible]
    lines = [f"工单 {order.order_id} · 规格 v{order.spec_version} · {excerpt(deliverable.summary, 1200)}",
             "变更文件：" + excerpt("、".join(files), 400),
             f"自测 {len(checks)} 次，失败 {sum(c.exit_code != 0 for c in checks)} 次，验收以最新证据为准。"]
    if deliverable.unresolved_issues:
        lines.append("待处理：" + excerpt("、".join(deliverable.unresolved_issues), 800))
    store.save_memory(order.project_id, m.AgentMemory(
        actor=actor, session_id=uuid4().hex, snapshot=deliverable.result_snapshot, spec_version=order.spec_version,
        source_id=order.attempt_id or order.order_id, read_scope_key=_scope_key(order), summary=redact("\n".join(lines)),
    ))


class TodoDraft(m.StrictModel):
    text: str = Field(min_length=1, max_length=5000)
    owner: str = Field(default="", max_length=128)
    dependencies: list[str] = Field(default_factory=list, max_length=20)
    target_revision: int | None = Field(default=None, ge=1)


class MemoryEdit(m.StrictModel):
    """User operations only. A model can propose new items, never close or confirm one."""

    action: Literal["add", "update", "start", "complete", "cancel", "reopen", "confirm", "withdraw"]
    kind: Literal["todo", "decision"]
    item_id: str = Field(default="", max_length=80)
    version: int = Field(default=0, ge=0)
    text: str = Field(default="", max_length=5000)
    owner: str = Field(default="", max_length=128)
    dependencies: list[str] = Field(default_factory=list, max_length=20)
    target_revision: int | None = Field(default=None, ge=1)
    applies_to: list[str] = Field(default_factory=list, max_length=30)
    source_id: str = Field(default="", max_length=128)
    evidence: str = Field(default="", max_length=1500)


_TRANSITIONS = {
    "start": ({"open"}, "in_progress"),
    "complete": ({"open", "in_progress"}, "done"),
    "cancel": ({"open", "in_progress"}, "cancelled"),
    "reopen": ({"done", "cancelled"}, "open"),
    "confirm": ({"proposed"}, "confirmed"),
    "withdraw": ({"proposed", "confirmed"}, "withdrawn"),
}


def _validate_dependencies(item: m.MemoryEntry, entries: dict[str, m.MemoryEntry]) -> None:
    seen = set()
    todo = list(item.dependencies)
    while todo:
        key = todo.pop()
        if key == item.item_id:
            raise OrchestratorError("待办不能循环依赖")
        if key in seen:
            continue
        seen.add(key)
        dep = entries.get(key)
        if not dep or dep.kind != "todo" or dep.status == "cancelled":
            raise OrchestratorError("依赖必须是本项目内有效的待办 ID")
        if item.status in {"done", "in_progress"} and dep.status != "done":
            raise OrchestratorError("请先完成依赖的待办")
        todo.extend(dep.dependencies)
    for other in entries.values():
        if item.item_id in other.dependencies and (
            (item.status == "cancelled" and other.status != "cancelled") or
            (item.status != "done" and other.status in {"done", "in_progress"})
        ):
            raise OrchestratorError(f"请先处理依赖此项的待办 {other.item_id}")


def _new_entry(kind: str, text: str, revision: int, source_id: str, *, author: str) -> m.MemoryEntry:
    return m.MemoryEntry(item_id=f"{kind}-{uuid4().hex[:12]}", kind=kind, text=redact(text.strip()),
                         status="open" if kind == "todo" else "proposed", updated_by=author,
                         source_id=source_id, source_revision=revision)


def edit_memory(store, pid: str, edit: MemoryEdit) -> m.MemoryEntry:
    def change(current, flow):
        entries = {i.item_id: i for i in current}
        action = edit.action
        if action == "add":
            if edit.item_id or edit.version or not edit.text.strip():
                raise OrchestratorError("新增记录需要正文，ID 和版本由系统生成")
            item = _new_entry(edit.kind, edit.text, flow.revision, edit.source_id, author="user")
        else:
            item = entries.get(edit.item_id)
            if not item or item.kind != edit.kind or item.version != edit.version:
                raise OrchestratorError("记录不存在或版本已变更，请刷新后重试")
            item.version += 1
            item.updated_at = m.utc_now_iso()
            item.updated_by = "user"
        fields = edit.model_fields_set - {"action", "kind", "item_id", "version"}
        if action != "add" and item.source_id and not store.memory_sources(pid, source_id=item.source_id, limit=1):
            # Drop an old unavailable link even when an older editor echoes it.
            # A different source must still pass the ordinary project lookup.
            if action == "update" and edit.source_id == item.source_id:
                fields.discard("source_id")
            item.source_id = ""
        if action in {"add", "update"}:
            if item.status in {"cancelled", "done", "withdrawn"}:
                raise OrchestratorError("已关闭的记录不能编辑")
            allowed = {"text", "target_revision", "source_id"}
            allowed |= {"owner", "dependencies"} if item.kind == "todo" else {"applies_to"}
            if not fields or fields - allowed or ("text" in fields and not edit.text.strip()):
                raise OrchestratorError("请核对要修改的字段和正文")
            if "source_id" in fields and edit.source_id and not store.memory_sources(pid, source_id=edit.source_id):
                raise OrchestratorError("来源不属于此项目或不可引用")
            for field in fields:
                value = getattr(edit, field)
                if isinstance(value, str):
                    value = redact(value.strip())
                elif isinstance(value, list):
                    if any(not v.strip() or len(v) > 128 for v in value):
                        raise OrchestratorError("成员和依赖 ID 须为 1 到 128 个字符")
                    value = list(dict.fromkeys(redact(v.strip()) for v in value))
                setattr(item, field, value)
            if item.kind == "decision":
                item.status = "proposed"  # An edit never inherits approval from the old text.
        else:
            states, target = _TRANSITIONS[action]
            if item.status not in states or fields - ({"evidence"} if action == "complete" else set()):
                raise OrchestratorError("当前状态不支持此操作")
            if action == "complete" and not edit.evidence.strip():
                raise OrchestratorError("完成待办需要填写完成依据")
            item.status, item.evidence = target, redact(edit.evidence.strip())
        if item.kind == "todo":
            _validate_dependencies(item, entries)
        return [item]

    return store.change_memory(pid, change)[0]


def _normalized(text: str) -> str:
    return " ".join(text.split()).casefold()


def record_turn(store, pid: str, flow: m.Workflow, source_id: str, result, *, prior=(), documents=()) -> None:
    """Make old follow_up responses additive, including on normal chat turns."""
    if documents:
        source_id = ""

    def change(current, workflow):
        existing = {(i.kind, _normalized(i.text)) for i in current}
        dependencies = {i.item_id for i in current if i.kind == "todo" and i.status != "cancelled"}
        additions = []

        def add(kind, text, draft=None):
            text = redact(without_attachments(text, documents).strip())
            key = (kind, _normalized(text))
            if not text or key in existing:
                return
            existing.add(key)
            item = _new_entry(kind, text, workflow.revision, source_id, author="pm")
            if draft:
                item.owner = redact(without_attachments(draft.owner, documents).strip())
                item.dependencies = list(dict.fromkeys(k for k in draft.dependencies if k in dependencies))
                item.target_revision = draft.target_revision
            additions.append(item)

        # Keep additional legacy notes, but prefer structured ownership and
        # dependencies when the same item appeared in either pass of a turn.
        replies = (result, *prior)
        for answer in replies:
            for draft in answer.todos:
                add("todo", draft.text, draft)
        for answer in replies:
            memo = without_attachments(answer.follow_up, documents).strip()
            if memo and _normalized(memo) != _normalized(workflow.follow_up):
                for line in memo.split("\n", 29):
                    add("todo", re.sub(r"^\s*[-*•]\s+", "", line))
            for decision in answer.decisions:
                add("decision", decision)
        return additions

    store.change_memory(pid, change, workflow=flow)


def confirmed_decisions(store, pid: str, flow: m.Workflow, order: m.WorkOrder | None = None) -> list[m.MemoryEntry]:
    return [i for i in store.memory_entries(pid, kind="decision") if i.status == "confirmed"
            and (not i.target_revision or i.target_revision == flow.revision)
            and (flow.mode != "execute" or flow.decision_refs.get(i.item_id) == i.version)
            and (not order or not i.applies_to or order.role_id in i.applies_to or order.instance_id in i.applies_to)]


def _brief_item(item: m.MemoryEntry, limit: int) -> dict:
    data = item.model_dump(exclude={"updated_by", "updated_at"}, exclude_defaults=True)
    data.update(version=item.version, text=excerpt(item.text, limit))
    return data


def _pack(entries: list[m.MemoryEntry], budget: int) -> dict:
    items = []
    for entry in entries:
        item = _brief_item(entry, min(1200, max(160, budget // max(len(entries) - len(items), 1) - 180)))
        size = len(json.dumps(item, ensure_ascii=False))
        if size > budget:
            break
        budget -= size
        items.append(item)
    return dict(items=items, omitted=len(entries) - len(items),
                omitted_ids=[i.item_id for i in entries[len(items):len(items) + 20]])


def decision_context(entries: list[m.MemoryEntry]) -> dict:
    return _pack(entries, 6500)


def planning_context(store, pid: str, query: str = "", *, consultant: str = "") -> dict:
    entries = store.memory_entries(pid)
    todos = [i for i in entries if i.status in {"open", "in_progress"}]
    decisions = [i for i in entries if i.status in {"confirmed", "proposed"}]
    if consultant:
        todos = [i for i in todos if i.owner in {"", consultant}]
        decisions = [i for i in decisions if i.status == "confirmed" and
                     (not i.applies_to or consultant in i.applies_to)]
    # Pull explicitly requested items forward even after a long project history.
    terms = set(re.findall(r"[a-z0-9_-]{3,}|[\u3400-\u9fff]{2,}", query.casefold())[:24])

    def score(item: m.MemoryEntry) -> int:
        text = (item.item_id + " " + item.text).casefold()
        return sum(1 for term in terms if term in text)

    todos.sort(key=score, reverse=True)
    decisions.sort(key=lambda item: (item.status != "confirmed", -score(item)))
    context = dict(todos=_pack(todos, 4600), decisions=_pack(decisions, 5200))
    if not consultant:
        closed = [i for i in entries if i.status in {"cancelled", "withdrawn", "done"}]
        closed.sort(key=score, reverse=True)
        context["closed"] = _pack(closed, 1800)
    return context


class Recall(m.StrictModel):
    collection: Literal["sources", "todo", "decision"] = "sources"
    source_id: str = Field(default="", max_length=128)
    query: str = Field(default="", max_length=128)
    offset: int = Field(default=0, ge=0, le=1000000)
    start: int = Field(default=0, ge=0, le=8_000_000)


def recall(store, pid: str, requests: list[Recall]) -> list[dict]:
    """Paged, project-local access to public history. No raw events or private notebooks."""
    pages = []
    for request in requests[:3]:
        query = request.query.strip()
        if request.collection != "sources" or request.source_id.startswith(("todo-", "decision-")):
            kind = request.collection if request.collection != "sources" else ""
            entries = store.memory_entries(pid, kind=kind, query=request.source_id or query,
                                           limit=2 if not request.source_id else -1, offset=request.offset)
            for entry in entries:
                if request.source_id and entry.item_id != request.source_id:
                    continue
                start = request.start
                end = start + (2000 if request.source_id or len(entries) == 1 else 1000)
                data = _brief_item(entry, 0)
                data.update(text=entry.text[start:end], start=start,
                            next_start=end if end < len(entry.text) else None)
                pages.append(data)
            continue
        matches = store.memory_sources(pid, source_id=request.source_id, query=query, limit=2, offset=request.offset)
        for source in matches:
            start = request.start
            if query and not start:
                start = max(0, source.text.lower().find(query.lower()) - 300)
            end = start + (2000 if len(matches) == 1 else 1000)
            pages.append(dict(source_id=source.source_id, actor=source.actor, text=source.text[start:end],
                              start=start, next_start=end if end < len(source.text) else None))
    return pages


def source_ids(planning: dict) -> list[str]:
    return [item["source_id"] for bucket in planning.values() for item in bucket["items"] if item.get("source_id")]


def recent_context(history: list[m.ConversationMessage], planning: dict) -> tuple[list[dict], list[dict]]:
    recent, sources = [], []
    refs = set(source_ids(planning))
    budget = 14000
    for message in reversed(history):
        if (message.role not in {"pm", "user"} or message.kind not in {
            "request", "answer", "question", "chat", "plan", "iteration"
        } or message.metadata.get("attachments") or message.metadata.get("from_attachments")):
            continue
        data = dict(role=message.role, source_id=message.message_id)
        if len(recent) < 16 and budget > 200:
            text = excerpt(message.content, min(1800, budget))
            recent.append(dict(data, text=text))
            budget -= len(text)
        elif message.message_id in refs and len(sources) < 6:
            sources.append(dict(data, text=excerpt(message.content, 400)))
    return recent[::-1], sources[::-1]
