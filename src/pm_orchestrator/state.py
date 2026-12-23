"""Transactional SQLite store owned by the project orchestrator."""

from __future__ import annotations

import json
import re
import sqlite3
from collections import Counter, defaultdict
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from threading import RLock
from typing import Any, Literal, Self
from uuid import uuid4

from pm_orchestrator import usage
from pm_orchestrator.interfaces import OrchestratorError, ProjectNotFoundError
from pm_orchestrator.memory import excerpt, redact
from pm_orchestrator.models import (
    HistoryWindow, MemoryEntry, MemorySource, QueuedTurn,
    HelpExchange,
    ApprovalDecision, ApprovalRequest, ApprovalStatus, ConversationMessage, Deliverable, ExternalOperationRecord,
    ExternalOpStatus, ProjectDetailResponse, ProjectEvent, ProjectSnapshotView, ProjectSummary, Proposal,
    RequirementBrief, ReviewReport, SpecReview, SpecStatus, StrictModel, UnifiedSpec, VerificationEvidence,
    AgentMemory, BaselineRun, ProjectHarnessConfig, TaskGrant, SessionAction, Workflow, WorkOrder, utc_now_iso,
)


# SQLite indexes the model's JSON fields directly. Status changes and reads therefore
# share one representation, including after reopening the database.
_SCHEMA = """
CREATE TABLE IF NOT EXISTS projects (
    project_id TEXT PRIMARY KEY, user_request TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'created',
    current_snapshot TEXT NOT NULL, code_accepted INTEGER NOT NULL DEFAULT 0,
    deployed_to_production INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS briefs (
    project_id TEXT PRIMARY KEY REFERENCES projects, data TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS brief_revisions (
    project_id TEXT NOT NULL REFERENCES projects, revision INTEGER NOT NULL, data TEXT NOT NULL,
    PRIMARY KEY(project_id, revision)
);
CREATE TABLE IF NOT EXISTS baseline_runs (
    project_id TEXT NOT NULL REFERENCES projects, data TEXT NOT NULL,
    run_id TEXT AS (json_extract(data, '$.run_id')) UNIQUE
);
CREATE TABLE IF NOT EXISTS specs (
    project_id TEXT NOT NULL REFERENCES projects, data TEXT NOT NULL,
    version INTEGER AS (json_extract(data, '$.version')), UNIQUE(project_id, version)
);
CREATE TABLE IF NOT EXISTS spec_reviews (
    project_id TEXT NOT NULL REFERENCES projects, data TEXT NOT NULL,
    spec_version INTEGER AS (json_extract(data, '$.spec_version')),
    round_number INTEGER AS (json_extract(data, '$.round_number')),
    reviewer TEXT AS (json_extract(data, '$.reviewer_instance_id')), UNIQUE(project_id, spec_version, round_number, reviewer)
);
CREATE TABLE IF NOT EXISTS work_orders (
    project_id TEXT NOT NULL REFERENCES projects, data TEXT NOT NULL,
    order_id TEXT AS (json_extract(data, '$.order_id')) UNIQUE
);
CREATE INDEX IF NOT EXISTS work_orders_by_project ON work_orders(project_id);
CREATE TABLE IF NOT EXISTS task_grants (
    project_id TEXT NOT NULL REFERENCES projects, data TEXT NOT NULL,
    attempt_id TEXT AS (json_extract(data, '$.attempt_id')) UNIQUE
);
CREATE TABLE IF NOT EXISTS help_exchanges (
    project_id TEXT NOT NULL REFERENCES projects, data TEXT NOT NULL,
    source_order_id TEXT AS (json_extract(data, '$.request.work_order_id')),
    request_id TEXT AS (json_extract(data, '$.request.request_id')),
    UNIQUE(project_id, source_order_id, request_id)
);
CREATE TABLE IF NOT EXISTS evidence (
    project_id TEXT NOT NULL REFERENCES projects, data TEXT NOT NULL,
    evidence_id TEXT AS (json_extract(data, '$.evidence_id')), snapshot_hash TEXT AS (json_extract(data, '$.snapshot_hash')),
    stale INTEGER AS (json_extract(data, '$.stale')), UNIQUE(project_id, evidence_id)
);
CREATE TABLE IF NOT EXISTS review_reports (
    project_id TEXT NOT NULL REFERENCES projects, data TEXT NOT NULL,
    review_id TEXT AS (json_extract(data, '$.review_id')), UNIQUE(project_id, review_id)
);
CREATE TABLE IF NOT EXISTS approval_requests (
    project_id TEXT NOT NULL REFERENCES projects, data TEXT NOT NULL,
    approval_id TEXT AS (json_extract(data, '$.approval_id')) UNIQUE, UNIQUE(project_id, approval_id)
);
CREATE TABLE IF NOT EXISTS approval_decisions (
    project_id TEXT NOT NULL REFERENCES projects, data TEXT NOT NULL,
    approval_id TEXT AS (json_extract(data, '$.approval_id')), UNIQUE(project_id, approval_id),
    FOREIGN KEY(project_id, approval_id) REFERENCES approval_requests(project_id, approval_id)
);
CREATE TABLE IF NOT EXISTS external_operations (
    project_id TEXT NOT NULL REFERENCES projects, data TEXT NOT NULL,
    op_id TEXT AS (json_extract(data, '$.op_id')) UNIQUE
);
CREATE TABLE IF NOT EXISTS events (
    project_id TEXT NOT NULL REFERENCES projects, seq INTEGER NOT NULL, data TEXT NOT NULL, PRIMARY KEY(project_id, seq)
);
CREATE TABLE IF NOT EXISTS usage_ledger (
    project_id TEXT NOT NULL REFERENCES projects ON DELETE CASCADE,
    actor TEXT NOT NULL, phase TEXT NOT NULL, backend TEXT NOT NULL, model TEXT NOT NULL,
    model_source TEXT NOT NULL, effort TEXT, spec_version INTEGER, order_id TEXT NOT NULL,
    attempt_id TEXT NOT NULL, created_at TEXT NOT NULL, duration_ms INTEGER NOT NULL,
    prompt_chars INTEGER NOT NULL, session_reused INTEGER, failed INTEGER NOT NULL, source TEXT NOT NULL,
    input_tokens INTEGER, output_tokens INTEGER, total_tokens INTEGER,
    cached_input_tokens INTEGER, reasoning_tokens INTEGER
);
CREATE INDEX IF NOT EXISTS usage_by_project ON usage_ledger(project_id);
CREATE TABLE IF NOT EXISTS project_meta (
    project_id TEXT PRIMARY KEY REFERENCES projects, mode TEXT NOT NULL DEFAULT 'live', demo_scenario TEXT,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS harness_defaults (
    workspace TEXT PRIMARY KEY, config TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS workspace_primary_sessions (
    workspace TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects ON DELETE CASCADE,
    created_at TEXT NOT NULL, target TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS messages (
    project_id TEXT NOT NULL REFERENCES projects, seq INTEGER NOT NULL, data TEXT NOT NULL, PRIMARY KEY(project_id, seq)
);
CREATE TABLE IF NOT EXISTS queued_turns (
    project_id TEXT NOT NULL REFERENCES projects, queued_id TEXT NOT NULL, data TEXT,
    PRIMARY KEY(project_id, queued_id)
);
CREATE TABLE IF NOT EXISTS workflows (
    project_id TEXT PRIMARY KEY REFERENCES projects, data TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS agent_memory (
    project_id TEXT NOT NULL REFERENCES projects, data TEXT NOT NULL,
    actor TEXT AS (json_extract(data, '$.actor')), UNIQUE(project_id, actor)
);
CREATE TABLE IF NOT EXISTS memory_entries (
    project_id TEXT NOT NULL REFERENCES projects, data TEXT NOT NULL,
    item_id TEXT AS (json_extract(data, '$.item_id')),
    version INTEGER AS (json_extract(data, '$.version')), UNIQUE(project_id, item_id, version)
);
CREATE TABLE IF NOT EXISTS memory_sources (
    project_id TEXT NOT NULL REFERENCES projects, data TEXT NOT NULL,
    source_id TEXT AS (json_extract(data, '$.source_id')), UNIQUE(project_id, source_id)
);
CREATE TABLE IF NOT EXISTS memory_versions (
    project_id TEXT NOT NULL REFERENCES projects, data TEXT NOT NULL,
    actor TEXT AS (json_extract(data, '$.actor'))
);
CREATE INDEX IF NOT EXISTS memory_by_actor ON memory_versions(project_id, actor);
"""

_LATEST_VERSION = ''' AND NOT EXISTS (
    SELECT 1 FROM memory_entries n WHERE n.project_id=m.project_id AND n.item_id=m.item_id AND n.version>m.version)'''
_LATEST_NOTES = 'SELECT data FROM memory_entries m WHERE project_id=?' + _LATEST_VERSION

_ATTACHED_TURN = '''(COALESCE(json_array_length(data,'$.metadata.attachments'),0)>0
                      OR COALESCE(json_extract(data,'$.metadata.from_attachments'),0))'''
_PUBLIC_MESSAGES = f'''json_extract(data,'$.role') IN ('pm','user') AND json_extract(data,'$.kind') IN
    ('request','answer','question','chat','plan','iteration')
    AND NOT {_ATTACHED_TURN}'''

# Apply the same allowlist to hits, titles and neighbouring messages. Legacy
# rows can be malformed. Never truncate a credential before redacting it.
_SEARCHABLE_MESSAGE = f"""length(CAST(data AS BLOB)) <= 262144 AND json_valid(data)
    AND {_PUBLIC_MESSAGES} AND json_type(data,'$.content')='text'
    AND json_extract(data,'$.project_id')=messages.project_id
    AND COALESCE(json_type(data,'$.metadata'),'object')='object'
    AND COALESCE(json_type(data,'$.metadata.attachments'),'array')='array'
    AND COALESCE(json_type(data,'$.metadata.from_attachments'),'false')='false'"""
_SEARCH_ROWS = 1000
_SEARCH_CHARS = 512 * 1024

# Only these routine events can be skipped inside an idle chat snapshot.
# A new, unknown or malformed event always forces the full event read.
_OUTSIDE_CHAT = '''COALESCE(CASE WHEN json_valid(data) THEN json_extract(data,'$.event_type') END,'') NOT IN (
    'conversation.started', 'conversation.indexed', 'conversation.read', 'conversation.synthesizing',
    'conversation.completed', 'harness.activity', 'queue.changed')'''


def _public_note(item: MemoryEntry) -> MemoryEntry:
    """Hide old credentials without rewriting the immutable revision log."""
    item.text, item.owner, item.evidence = redact(item.text), redact(item.owner), redact(item.evidence)
    item.applies_to = [redact(value) for value in item.applies_to]
    return item


# List and SSE readers only need two flags for blocked projects. Keep the
# same step calculation as the detail view without decoding specs or reports.
_STEP_FLAGS = """
    CASE WHEN p.status='blocked' THEN EXISTS (
        SELECT 1 FROM specs WHERE project_id=p.project_id AND json_extract(data,'$.status')='locked'
    ) END AS has_locked_spec,
    CASE WHEN p.status='blocked' THEN EXISTS (
        SELECT 1 FROM review_reports WHERE project_id=p.project_id
    ) END AS has_review
"""


def _step(status: str, has_locked_spec: bool, has_review: bool) -> int:
    if status == 'blocked':
        if not has_locked_spec:
            return 3
        return 5 if has_review else 4
    return {'created': 1, 'clarifying': 2, 'planning': 3, 'waiting_user': 3, 'execution': 4,
            'waiting_approval': 4, 'reconciling_operation': 4, 'completed': 5}.get(status, 1)


def project_step(view: ProjectSnapshotView, specs: list[UnifiedSpec]) -> int:
    return _step(view.status, any(s.status == SpecStatus.LOCKED for s in specs), bool(view.latest_review))


def awaiting_input(view: ProjectSnapshotView, brief: RequirementBrief | None, spec: UnifiedSpec | None) -> dict | None:
    if view.status == 'clarifying':
        return {'type': 'clarification', 'questions': brief.open_questions if brief else []}
    if view.status == 'waiting_user':
        return {'type': 'spec_decision', 'questions': spec.user_decisions_needed if spec else [],
                'blocked_reason': spec.blocked_reason if spec else ''}
    if view.status == 'waiting_approval':
        return {'type': 'approval', 'approval_ids': [r.approval_id for r in view.pending_approvals]}
    return None


_DELIVERABLES = """
CREATE TABLE IF NOT EXISTS deliverables (
    project_id TEXT NOT NULL REFERENCES projects, data TEXT NOT NULL,
    order_id TEXT AS (json_extract(data, '$.order_id')), result_snapshot TEXT AS (json_extract(data, '$.result_snapshot')),
    spec_version INTEGER AS (json_extract(data, '$.spec_version')),
    attempt_key TEXT AS (COALESCE('attempt:' || NULLIF(json_extract(data, '$.attempt_id'), ''),
                                  'legacy:' || json_extract(data, '$.result_snapshot'))),
    UNIQUE(project_id, order_id, spec_version, attempt_key)
)
"""


_PROPOSALS = """
CREATE TABLE IF NOT EXISTS proposals (
    project_id TEXT NOT NULL REFERENCES projects, data TEXT NOT NULL,
    iteration INTEGER AS (COALESCE(json_extract(data, '$.iteration'), 1)),
    round_number INTEGER AS (json_extract(data, '$.round_number')),
    instance_id TEXT AS (json_extract(data, '$.instance_id')),
    UNIQUE(project_id, iteration, round_number, instance_id)
)
"""


class QueueChangedError(OrchestratorError):
    """A queued turn was paused, cancelled or delivered before it could start."""


class StateStore:
    def __init__(self, db_path: Path | str, *, on_message: Callable[[str], None] | None = None) -> None:
        path = Path(db_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = RLock()
        self._listeners: set[Callable[[ProjectEvent], None]] = set()
        self._on_message = on_message
        self._db = sqlite3.connect(path, isolation_level=None, check_same_thread=False, timeout=30)
        self._db.row_factory = sqlite3.Row
        # Filtering must use the same visible text as retrieval. Redacting only
        # the returned rows still lets a caller identify hidden values by hits.
        self._db.create_function('memory_redact', 1, redact, deterministic=True)
        self._db.execute('PRAGMA journal_mode=WAL')
        self._db.execute('PRAGMA foreign_keys=ON')
        self._db.executescript(_SCHEMA)
        with self._transaction() as db:
            meta_columns = {row['name'] for row in db.execute('PRAGMA table_info(project_meta)')}
            if 'workspace_path' not in meta_columns:
                db.execute('ALTER TABLE project_meta ADD COLUMN workspace_path TEXT')
            if 'harness_config' not in meta_columns:
                db.execute('ALTER TABLE project_meta ADD COLUMN harness_config TEXT')
            if 'title' not in meta_columns:
                db.execute("ALTER TABLE project_meta ADD COLUMN title TEXT NOT NULL DEFAULT ''")
            if 'session_state' not in meta_columns:
                db.execute("""ALTER TABLE project_meta ADD COLUMN session_state TEXT NOT NULL DEFAULT 'active'
                              CHECK(session_state IN ('active','archived','trashed'))""")
            # table_info omits generated columns.
            # A read-only retry can submit new information without changing any files.
            columns = {row['name'] for row in db.execute('PRAGMA table_xinfo(deliverables)')}
            legacy = bool(columns) and 'attempt_key' not in columns
            if legacy:
                db.execute('ALTER TABLE deliverables RENAME TO legacy_deliverables')
            db.execute(_DELIVERABLES)
            if legacy:
                db.execute('''INSERT INTO deliverables(project_id,data)
                              SELECT project_id,data FROM legacy_deliverables ORDER BY rowid''')
                db.execute('DROP TABLE legacy_deliverables')
            columns = {row['name'] for row in db.execute('PRAGMA table_xinfo(proposals)')}
            legacy = bool(columns) and 'iteration' not in columns
            if legacy:
                db.execute('ALTER TABLE proposals RENAME TO legacy_proposals')
            db.execute(_PROPOSALS)
            if legacy:
                db.execute('''INSERT INTO proposals(project_id,data)
                              SELECT project_id,data FROM legacy_proposals ORDER BY rowid''')
                db.execute('DROP TABLE legacy_proposals')
            db.execute('INSERT OR IGNORE INTO brief_revisions SELECT project_id,1,data FROM briefs')
            # Legacy rows may lack an ID, duplicate an ID or contain non-JSON
            # data. Building these lookup indexes must not block opening them.
            db.execute('''CREATE INDEX IF NOT EXISTS messages_by_reference ON messages(
                           project_id, json_extract(data,'$.message_id')) WHERE json_valid(data)''')
            db.execute(f'''CREATE INDEX IF NOT EXISTS attached_turns ON messages(
                           project_id, json_extract(data,'$.message_id')) WHERE json_valid(data) AND {_ATTACHED_TURN}''')
            db.execute(f'''CREATE INDEX IF NOT EXISTS public_messages_by_time ON messages(
                           project_id, json_extract(data,'$.created_at') DESC, json_extract(data,'$.message_id'))
                           WHERE json_valid(data) AND {_PUBLIC_MESSAGES}''')
            db.execute('''CREATE INDEX IF NOT EXISTS memory_sources_by_time ON memory_sources(
                           project_id, json_extract(data,'$.created_at') DESC, source_id)''')
            db.execute(f'CREATE INDEX IF NOT EXISTS events_outside_chat ON events(project_id) WHERE {_OUTSIDE_CHAT}')
            for pid, data in db.execute('''SELECT project_id,data FROM workflows w
                    WHERE length(trim(json_extract(data,'$.follow_up'))) > 0
                    AND NOT EXISTS (SELECT 1 FROM memory_entries e WHERE e.project_id=w.project_id
                                    AND json_extract(e.data,'$.kind')='todo')'''):
                flow = Workflow.model_validate_json(data)
                legacy = MemoryEntry(item_id='todo-legacy', kind='todo', status='open', updated_by='legacy',
                                     source_revision=flow.revision, text=redact(flow.follow_up))
                db.execute('INSERT INTO memory_entries(project_id,data) VALUES (?,?)', (pid, legacy.model_dump_json()))
        # Older projects have no metadata. Recover their timeline from the durable event log.
        now = utc_now_iso()
        self._db.execute('''INSERT INTO project_meta(project_id,created_at,updated_at)
            SELECT p.project_id, COALESCE(MIN(json_extract(e.data,'$.created_at')),?),
                   COALESCE(MAX(json_extract(e.data,'$.created_at')),?) FROM projects p
            LEFT JOIN events e USING(project_id) WHERE NOT EXISTS
            (SELECT 1 FROM project_meta m WHERE m.project_id=p.project_id) GROUP BY p.project_id''',
            (now, now))

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        with self._lock:
            self._db.close()

    @contextmanager
    def _transaction(self, *, read_only: bool = False) -> Iterator[sqlite3.Connection]:
        with self._lock:
            try:
                with self._db:
                    self._db.execute('BEGIN' if read_only else 'BEGIN IMMEDIATE')
                    yield self._db
            except sqlite3.Error as exc:
                raise OrchestratorError(str(exc)) from exc

    def _rows(self, sql: str, *params: object) -> list[sqlite3.Row]:
        with self._lock:
            return self._db.execute(sql, params).fetchall()

    def _list[M: StrictModel](self, model: type[M], query: str, *params: object) -> list[M]:
        return [model.model_validate_json(row['data']) for row in self._rows(query, *params)]

    def _one[M: StrictModel](self, model: type[M], query: str, *params: object) -> M | None:
        rows = self._list(model, query, *params)
        return rows[0] if rows else None

    def _upsert(self, table: str, project_id: str, model: StrictModel) -> None:
        # Only internal table names are interpolated. A global identifier cannot be moved to a different project.
        cursor = self._db.execute(
            f'INSERT INTO {table}(project_id, data) VALUES (?, ?) ON CONFLICT DO UPDATE SET data=excluded.data '
            f'WHERE {table}.project_id=excluded.project_id', (project_id, model.model_dump_json()))
        if cursor.rowcount != 1:
            raise OrchestratorError(f'Identifier already belongs to another project in {table}')

    def _save(self, table: str, project_id: str, model: StrictModel) -> None:
        with self._transaction():
            self._upsert(table, project_id, model)

    def create_project(self, project_id: str, user_request: str, initial_snapshot: str, *,
                       mode: str = 'live', demo_scenario: str | None = None,
                       workspace_path: str | None = None, harness_config: ProjectHarnessConfig | None = None,
                       primary_workspace: str | None = None) -> None:
        with self._transaction() as db:
            if primary_workspace is not None:
                if mode != 'live' or not primary_workspace or workspace_path != primary_workspace:
                    raise OrchestratorError('只能在当前工作区直接建立主会话')
                if self.primary_project_id(primary_workspace):
                    raise OrchestratorError('已有主会话，请刷新后继续对话。本条消息尚未发送。')
            db.execute('INSERT INTO projects(project_id,user_request,current_snapshot) VALUES(?,?,?)',
                       (project_id, user_request, initial_snapshot))
            now = utc_now_iso()
            db.execute('''INSERT INTO project_meta(project_id,mode,demo_scenario,created_at,updated_at,workspace_path,harness_config)
                          VALUES(?,?,?,?,?,?,?)''', (project_id, mode, demo_scenario, now, now, workspace_path,
                                                     (harness_config or ProjectHarnessConfig()).model_dump_json()))
            if primary_workspace is not None:
                self._bind_primary(primary_workspace, project_id, now, primary_workspace)

    def primary_session(self, workspace: str) -> tuple[str, str] | None:
        """The shortcut never follows an archived, rebound or recreated project."""
        rows = self._rows('''SELECT s.project_id,s.created_at FROM workspace_primary_sessions s
            JOIN project_meta m ON m.project_id=s.project_id AND m.created_at=s.created_at
            WHERE s.workspace=? AND m.mode='live' AND m.session_state='active' AND m.workspace_path=s.target''', workspace)
        return (rows[0][0], rows[0][1]) if rows else None

    def primary_project_id(self, workspace: str) -> str | None:
        session = self.primary_session(workspace)
        return session[0] if session else None

    def _bind_primary(self, workspace: str, pid: str, created_at: str, target: str) -> None:
        self._db.execute('''INSERT OR REPLACE INTO workspace_primary_sessions(workspace,project_id,created_at,target)
                            VALUES (?,?,?,?)''', (workspace, pid, created_at, target))

    def set_primary_session(self, workspace: str, pid: str, *, created_at: str, target: str, primary: bool) -> None:
        with self._transaction() as db:
            meta = self.get_project_meta(pid)
            if (not workspace or not target or meta['workspace_path'] != target or meta['created_at'] != created_at
                    or meta['session_state'] != 'active' or meta['mode'] != 'live'):
                raise OrchestratorError('请在当前工作区选择有效的真实对话')
            if primary:
                self._bind_primary(workspace, pid, created_at, target)
            elif not db.execute('''DELETE FROM workspace_primary_sessions
                    WHERE workspace=? AND project_id=? AND created_at=?''', (workspace, pid, created_at)).rowcount:
                raise OrchestratorError('主会话已变化，请刷新后重试')

    def set_project_meta(self, project_id: str, *, mode: str | None = None, demo_scenario: str | None = None,
                       workspace_path: str | None = None, harness_config: ProjectHarnessConfig | None = None) -> None:
        with self._transaction() as db:
            if mode is not None and mode not in ('demo', 'live'):
                raise OrchestratorError('未知项目模式')
            result = db.execute('''UPDATE project_meta SET mode=COALESCE(?,mode),
                demo_scenario=CASE WHEN ?='live' THEN NULL ELSE COALESCE(?,demo_scenario) END,
                workspace_path=COALESCE(?,workspace_path), harness_config=COALESCE(?,harness_config), updated_at=?
                WHERE project_id=?''', (mode, mode, demo_scenario, workspace_path,
                                        harness_config.model_dump_json() if harness_config else None, utc_now_iso(), project_id))
            if not result.rowcount:
                raise ProjectNotFoundError(f'Unknown project: {project_id}')

    def harness_defaults(self, workspace: str) -> ProjectHarnessConfig | None:
        rows = self._rows('SELECT config FROM harness_defaults WHERE workspace=?', workspace)
        return ProjectHarnessConfig.model_validate_json(rows[0]['config']) if rows else None

    def save_harness_defaults(self, workspace: str, config: ProjectHarnessConfig | None) -> None:
        with self._transaction() as db:
            if config is None:
                db.execute('DELETE FROM harness_defaults WHERE workspace=?', (workspace,))
            else:
                db.execute('INSERT OR REPLACE INTO harness_defaults(workspace,config) VALUES(?,?)',
                           (workspace, config.model_dump_json()))

    def get_project_meta(self, project_id: str) -> dict[str, Any]:
        rows = self._rows('SELECT * FROM project_meta WHERE project_id=?', project_id)
        if not rows:
            raise ProjectNotFoundError(f'Unknown project: {project_id}')
        return self._meta(rows[0])

    @staticmethod
    def _meta(row: sqlite3.Row) -> dict[str, Any]:
        return dict(row) | {'harness_config': ProjectHarnessConfig.model_validate_json(row['harness_config'] or '{}')}

    def _touch(self, project_id: str) -> None:
        self._db.execute('UPDATE project_meta SET updated_at=? WHERE project_id=?', (utc_now_iso(), project_id))

    def update_project_status(self, project_id: str, *, status: str | None = None, current_snapshot: str | None = None,
                              code_accepted: bool | None = None, deployed_to_production: bool | None = None) -> None:
        with self._transaction() as db:
            result = db.execute('''UPDATE projects SET status=COALESCE(?,status), current_snapshot=COALESCE(?,current_snapshot),
                code_accepted=COALESCE(?,code_accepted), deployed_to_production=COALESCE(?,deployed_to_production)
                WHERE project_id=?''', (status, current_snapshot, code_accepted, deployed_to_production, project_id))
            if not result.rowcount:
                raise ProjectNotFoundError(f'Unknown project: {project_id}')
            self._touch(project_id)

    def get_project_view(self, project_id: str) -> ProjectSnapshotView:
        with self._transaction(read_only=True):
            return self._view(project_id)

    def _view(self, project_id: str, approvals: list[ApprovalRequest] | None = None) -> ProjectSnapshotView:
        rows = self._rows('SELECT * FROM projects WHERE project_id=?', project_id)
        if not rows:
            raise ProjectNotFoundError(f'Unknown project: {project_id}')
        version = self._rows('SELECT COALESCE(MAX(version),0) FROM specs WHERE project_id=?', project_id)[0][0]
        if approvals is None:
            approvals = self.list_approval_requests(project_id)
        # Read-only reply tasks belong to the inbox, never to the implementation/review graph.
        return ProjectSnapshotView(**dict(rows[0]), current_spec_version=version,
                                   work_orders=[o for o in self.list_work_orders(project_id) if not o.answer_for],
                                   pending_approvals=[r for r in approvals if r.status == ApprovalStatus.PENDING],
                                   latest_review=self.get_latest_review(project_id))

    def change_session(self, project_id: str, action: SessionAction, *, created_at: str, title: str = '') -> None:
        with self._transaction() as db:
            meta = self.get_project_meta(project_id)
            state = meta['session_state']
            if meta['created_at'] != created_at:
                raise OrchestratorError('会话已变更，请刷新后重试')
            if action == 'rename' and state != 'trashed':
                if not 1 <= len(title.strip()) <= 120:
                    raise OrchestratorError('会话名称须为 1 到 120 个字符')
                db.execute('UPDATE project_meta SET title=? WHERE project_id=?', (title.strip(), project_id))
                return
            if action == 'purge' and state == 'trashed':
                # Older databases have non-cascading foreign keys. Remove decisions before requests.
                for table in ('memory_entries', 'memory_sources', 'memory_versions', 'task_grants', 'workflows',
                              'agent_memory', 'approval_decisions', 'approval_requests', 'external_operations', 'review_reports',
                              'evidence', 'deliverables', 'help_exchanges', 'work_orders', 'spec_reviews', 'specs', 'proposals',
                              'baseline_runs', 'brief_revisions', 'briefs', 'queued_turns', 'messages', 'events', 'project_meta', 'projects'):
                    db.execute(f'DELETE FROM {table} WHERE project_id=?', (project_id,))
                return
            target = {
                ('active', 'archive'): 'archived',
                ('active', 'trash'): 'trashed',
                ('archived', 'trash'): 'trashed',
                ('archived', 'restore'): 'active',
                ('trashed', 'restore'): 'active',
            }.get((state, action))
            if not target:
                raise OrchestratorError('当前会话状态不支持此操作，请刷新后重试')
            if target != 'active':
                db.execute('DELETE FROM workspace_primary_sessions WHERE project_id=?', (project_id,))
            db.execute('UPDATE project_meta SET session_state=?, updated_at=? WHERE project_id=?',
                       (target, utc_now_iso(), project_id))

    def workflow(self, pid: str) -> Workflow:
        flow = self._one(Workflow, 'SELECT data FROM workflows WHERE project_id=?', pid) or Workflow()
        flow._loaded_follow_up = flow.follow_up
        return flow

    def _write_workflow(self, pid: str, workflow: Workflow, *, todos_changed=False) -> None:
        if todos_changed:
            active = [i.text for i in self.memory_entries(pid, kind='todo') if i.status in {'open', 'in_progress'}]
            memo = excerpt('\n'.join(active), 5000)
        else:
            # A discussion or plan confirmation may hold an old display string.
            # Only explicit legacy writes can add work, never remove or reopen it.
            memo = self.workflow(pid).follow_up
            proposed = redact(workflow.follow_up.strip())
            if (proposed and workflow.follow_up != workflow._loaded_follow_up and proposed != memo
                    and not self._rows("""SELECT 1 FROM memory_entries WHERE project_id=? AND
                        json_extract(data,'$.kind')='todo' AND json_extract(data,'$.text')=? LIMIT 1""", pid, proposed)):
                item = MemoryEntry(item_id='todo-' + uuid4().hex[:12], kind='todo', status='open', updated_by='legacy',
                                   source_revision=workflow.revision, text=proposed)
                self._db.execute('INSERT INTO memory_entries(project_id,data) VALUES (?,?)', (pid, item.model_dump_json()))
                memo = excerpt(proposed, 5000)
        workflow.follow_up = workflow._loaded_follow_up = memo
        self._upsert('workflows', pid, workflow)

    def save_workflow(self, pid: str, workflow: Workflow) -> None:
        with self._transaction():
            self._write_workflow(pid, workflow)

    @contextmanager
    def confirming_plan(self, pid: str) -> Iterator[Workflow]:
        """Freeze the draft, its decision references and the old queue at one checkpoint."""
        with self._transaction() as db:
            meta = self.get_project_meta(pid)
            if meta['session_state'] != 'active' or meta['mode'] != 'live':
                raise OrchestratorError('会话已变化，无法确认计划')
            flow = self.workflow(pid)
            yield flow
            self._write_workflow(pid, flow)
            db.execute("UPDATE projects SET status='planning', code_accepted=0, deployed_to_production=0 "
                       "WHERE project_id=?", (pid,))
            event = self._pause_turns(db, pid)
            if not event:
                self._touch(pid)
        if event:
            self._notify_event(event)

    def memory(self, pid: str, actor: str) -> AgentMemory | None:
        return self._one(AgentMemory, 'SELECT data FROM agent_memory WHERE project_id=? AND actor=?', pid, actor)

    def save_memory(self, pid: str, memory: AgentMemory) -> None:
        with self._transaction() as db:
            self._upsert('agent_memory', pid, memory)
            db.execute('INSERT INTO memory_versions(project_id,data) VALUES (?,?)', (pid, memory.model_dump_json()))

    def memory_versions(self, pid: str, actor: str, limit: int = 3) -> list[AgentMemory]:
        return self._list(AgentMemory, '''SELECT data FROM memory_versions WHERE project_id=? AND actor=?
                          ORDER BY rowid DESC LIMIT ?''', pid, actor, limit)

    def forget_memory(self, pid: str, actor: str, updated_at: str | None) -> None:
        with self._transaction() as db:
            row = db.execute('''DELETE FROM agent_memory WHERE project_id=? AND actor=?
                              AND json_extract(data,'$.updated_at') IS ?''', (pid, actor, updated_at))
            if not row.rowcount:
                raise OrchestratorError('此项记忆已变更，请刷新后重试')
            db.execute('DELETE FROM memory_versions WHERE project_id=? AND actor=?', (pid, actor))
            self._touch(pid)

    def save_usage(self, pid: str, record: usage.UsageRecord) -> None:
        with self._transaction() as db:
            db.execute(usage.INSERT, record.model_dump(mode='json') | {'project_id': pid})

    def usage_summary(self, pid: str, *, group_by: usage.GroupBy = 'actor', offset: int = 0, limit: int = 10) -> dict:
        with self._transaction(read_only=True) as db:
            return usage.summarize(db, pid, group_by, offset, limit)

    def memory_headers(self, pid: str) -> list[dict]:
        # Never expose summaries, bindings or session ids to the workbench or other agents.
        rows = self._rows('''SELECT m.actor, json_extract(m.data,'$.updated_at') AS updated_at,
            json_extract(m.data,'$.spec_version') AS spec_version, json_extract(m.data,'$.snapshot') AS snapshot,
            (SELECT COUNT(*) FROM memory_versions v WHERE m.project_id=v.project_id AND m.actor=v.actor) AS versions
            FROM agent_memory m WHERE project_id=? ORDER BY actor''', pid)
        return [dict(row) for row in rows]

    def memory_entries(self, pid: str, *, history: bool = False, kind: str = '', query: str = '',
                       limit: int = -1, offset: int = 0) -> list[MemoryEntry]:
        # Older entries pointed at non-public attached turns. Hide those links in
        # all views and in recall without rewriting the immutable revision log.
        versions = '' if history else _LATEST_VERSION
        priority = "" if history else "json_extract(data,'$.status') IN ('done','cancelled','withdrawn'),"
        rows = self._list(MemoryEntry, f'''WITH notes AS (
            SELECT m.rowid AS seq, CASE WHEN EXISTS (
                SELECT 1 FROM messages WHERE project_id=m.project_id AND json_valid(data) AND {_ATTACHED_TURN}
                  AND json_extract(data,'$.message_id')=json_extract(m.data,'$.source_id')
            ) THEN json_set(m.data,'$.source_id','') ELSE m.data END AS data
            FROM memory_entries m WHERE project_id=? {versions} AND (?='' OR json_extract(data,'$.kind')=?)
        ) SELECT data FROM notes WHERE ?='' OR EXISTS (
            SELECT 1 FROM (
                SELECT value FROM json_each(notes.data) WHERE key IN ('item_id','text','owner','evidence','source_id')
                UNION ALL SELECT value FROM json_each(notes.data,'$.dependencies')
                UNION ALL SELECT value FROM json_each(notes.data,'$.applies_to')
            ) WHERE instr(lower(memory_redact(value)),lower(?))
        ) ORDER BY {priority} seq DESC LIMIT ? OFFSET ?''', pid, kind, kind, query, query, limit, offset)
        return [_public_note(row) for row in rows]

    def memory_counts(self, pid: str) -> dict[str, int]:
        return dict(self._rows("SELECT json_extract(data,'$.status'),COUNT(*) FROM (" + _LATEST_NOTES
                               + ') GROUP BY 1', pid))

    def change_memory(self, pid: str, change: Callable[[list[MemoryEntry], Workflow], list[MemoryEntry]],
                      *, workflow: Workflow | None = None) -> list[MemoryEntry]:
        """Append immutable versions and refresh the legacy display string atomically."""
        with self._transaction() as db:
            flow = workflow or self.workflow(pid)
            # Preserve the stored id for validation when an older client echoes it.
            updates = change([_public_note(row) for row in self._list(MemoryEntry, _LATEST_NOTES, pid)], flow)
            for item in updates:
                db.execute('INSERT INTO memory_entries(project_id,data) VALUES (?,?)', (pid, item.model_dump_json()))
            if updates or workflow is not None:
                self._write_workflow(pid, flow, todos_changed=any(item.kind == 'todo' for item in updates))
                self._touch(pid)
            return updates

    def save_memory_source(self, pid: str, source: MemorySource) -> None:
        self._save('memory_sources', pid, source)

    def memory_history(self, pid: str, source_ids: list[str]) -> list[ConversationMessage]:
        # Apply the public filter before the window. Include the first row to
        # distinguish an attachment-only conversation from a brand new one.
        return self._list(ConversationMessage, f'''SELECT data FROM (
                SELECT seq,data FROM (SELECT seq,data FROM messages WHERE project_id=? AND json_valid(data) AND {_PUBLIC_MESSAGES}
                    ORDER BY seq DESC LIMIT 16)
                UNION SELECT seq,data FROM messages WHERE project_id=? AND seq=1 AND json_valid(data)
                UNION SELECT seq,data FROM messages WHERE project_id=? AND json_valid(data) AND
                    json_extract(data,'$.message_id') IN (SELECT value FROM json_each(?))
            ) ORDER BY seq''', pid, pid, pid, json.dumps(source_ids))

    def memory_sources(self, pid: str, *, query: str = '', source_id: str = '', limit: int = 10,
                       offset: int = 0) -> list[MemorySource]:
        # Recover exchanged text only. Exclude file excerpts, attachments, approvals and system messages.
        # SQLite otherwise prefers scanning the full time index for ORDER BY
        # even for an exact reference. Source IDs need not be unique in old logs.
        advice_filter = 'AND source_id=?' if source_id else ''
        message_filter = "AND json_extract(data,'$.message_id')=?" if source_id else ''
        message_index = 'INDEXED BY messages_by_reference' if source_id else ''
        scope = (pid, source_id, query, query) if source_id else (pid, query, query)
        rows = self._rows(f'''
            SELECT source_id, json_extract(data,'$.actor') AS actor, memory_redact(json_extract(data,'$.text')) AS text,
                   json_extract(data,'$.created_at') AS created_at, json_extract(data,'$.message_id') AS message_id
              FROM memory_sources WHERE project_id=? {advice_filter}
               AND (?='' OR instr(lower(memory_redact(json_extract(data,'$.text'))),lower(?)))
            UNION ALL
            SELECT json_extract(data,'$.message_id'), json_extract(data,'$.actor'), memory_redact(json_extract(data,'$.content')),
                   json_extract(data,'$.created_at'), '' FROM messages {message_index} WHERE project_id=?
              AND json_valid(data) {message_filter} AND {_PUBLIC_MESSAGES}
              AND (?='' OR instr(lower(memory_redact(json_extract(data,'$.content'))),lower(?)))
              ORDER BY created_at DESC,source_id LIMIT ? OFFSET ?''',
            *scope, *scope, limit, offset)
        return [MemorySource(**row) for row in rows]

    def search_messages(self, query: str, *, before: int | None = None, limit: int = 12,
                        target: str | None = None) -> dict:
        """Search one bounded window of the active database in insertion order."""
        pattern = re.compile(re.escape(query), re.IGNORECASE)
        hits = []
        remaining = _SEARCH_CHARS
        cursor = None
        with self._transaction(read_only=True) as db:
            # Keep hidden rows in the scan budget too. An archive with millions
            # of messages must not turn one page into an unbounded table scan.
            rows = db.execute(f'''SELECT messages.rowid, messages.project_id, seq, m.created_at, m.title,
                    CASE WHEN m.project_id IS NOT NULL AND {_SEARCHABLE_MESSAGE}
                         THEN json_extract(data,'$.role','$.content','$.created_at') END AS visible
                FROM messages LEFT JOIN project_meta m ON m.project_id=messages.project_id
                 AND m.session_state='active' AND m.mode='live' AND (? IS NULL OR m.workspace_path=?)
                WHERE messages.rowid<? ORDER BY messages.rowid DESC LIMIT ?''',
                (target, target, before or 2**63 - 1, _SEARCH_ROWS + 1))
            for index, row in enumerate(rows):
                if index == _SEARCH_ROWS or remaining <= 0 or len(hits) >= limit:
                    return {'hits': hits, 'next_before': cursor}
                cursor = row['rowid']
                if not row['visible']:
                    continue
                role, body, sent_at = json.loads(row['visible'])
                remaining -= len(body)
                text = redact(body)
                if not (match := pattern.search(text)):
                    continue
                pid, seq = row['project_id'], row['seq']
                nearby = {r['seq']: r for r in db.execute(f'''
                    SELECT seq, json_extract(data,'$.role') AS role, json_extract(data,'$.content') AS content
                    FROM messages WHERE project_id=? AND seq IN (1,?,?) AND {_SEARCHABLE_MESSAGE}''',
                    (pid, seq - 1, seq + 1))}
                # user_request can repeat an excluded attachment turn. Only
                # fall back to the first message if it passed the same filter.
                title = row['title'] or (nearby[1]['content'] if 1 in nearby else '')
                start, end = match.span()
                hit = {
                    'project_id': pid, 'created_at': row['created_at'], 'seq': seq,
                    'title': ' '.join(redact(title).split())[:120], 'role': role,
                    'sent_at': redact(sent_at)[:80] if isinstance(sent_at, str) else '',
                    'before': ('…' if start > 320 else '') + text[max(0, start - 320):start],
                    'match': match.group(), 'after': text[end:end + 320] + ('…' if end + 320 < len(text) else ''),
                }
                for name, position in (('previous', seq - 1), ('next', seq + 1)):
                    if other := nearby.get(position):
                        hit[name] = {'role': other['role'], 'text': excerpt(other['content'], 240)}
                hits.append(hit)
        return {'hits': hits, 'next_before': None}

    def list_projects(self, *, include_inactive: bool = False, workspace: str = '') -> list[ProjectSummary]:
        # Fetch the sidebar in one snapshot. Keep work orders separate so a
        # project with many orders doesn't repeat its metadata in every row.
        with self._transaction(read_only=True) as db:
            primary = self.primary_project_id(workspace) if workspace else None
            rows = db.execute(f"""
                SELECT m.*, p.user_request, p.status, p.current_snapshot, p.code_accepted, p.deployed_to_production,
                    (SELECT COALESCE(MAX(version),0) FROM specs WHERE project_id=p.project_id) AS current_spec_version,
                    (SELECT COUNT(*) FROM approval_requests WHERE project_id=p.project_id
                        AND COALESCE(json_extract(data,'$.status'),'pending')='pending') AS pending_approval_count,
                    json_extract(b.data,'$.selected_members') AS members,
                    json_extract(w.data,'$.mode') AS workflow_mode, json_extract(w.data,'$.consultants') AS consultants,
                    COALESCE(json_extract(w.data,'$.mode')='plan' AND json_type(w.data,'$.plan')='object', 0) AS has_plan,
                    {_STEP_FLAGS}
                FROM projects p JOIN project_meta m USING(project_id)
                LEFT JOIN briefs b USING(project_id) LEFT JOIN workflows w USING(project_id)
                WHERE ? OR m.session_state='active' ORDER BY m.updated_at DESC,p.rowid DESC
            """, (include_inactive,)).fetchall()
            orders = db.execute("""
                SELECT o.project_id, json_extract(o.data,'$.role_id'), COALESCE(json_extract(o.data,'$.status'),'pending')
                FROM work_orders o JOIN project_meta m USING(project_id)
                WHERE (? OR m.session_state='active') AND COALESCE(json_extract(o.data,'$.answer_for'),'')=''
                ORDER BY o.rowid
            """, (include_inactive,)).fetchall()

        counts, order_roles = defaultdict(Counter), defaultdict(list)
        for pid, role, status in orders:
            counts[pid][status] += 1
            order_roles[pid].append(role)
        summaries = []
        for row in rows:
            data = self._meta(row)
            pid = data['project_id']
            data['workspace_path'] = data['workspace_path'] or ''
            data['current_step'] = _step(data['status'], data.pop('has_locked_spec'), data.pop('has_review'))
            members, consultants = data.pop('members'), data.pop('consultants')
            if data.pop('workflow_mode') != 'execute' and data['status'] in {'chat', 'plan'}:
                roles = json.loads(consultants or '[]')
            else:
                roles = [member['role_id'] for member in json.loads(members or '[]')]
                roles.extend(order_roles[pid])
            summaries.append(ProjectSummary(**data, is_primary=pid == primary,
                                            active_roles=list(dict.fromkeys(roles)), work_order_counts=counts[pid]))
        return summaries

    def _history_page(self, pid: str, kind: Literal['messages', 'events'], limit: int, before_seq: int = 2**63 - 1):
        """Read only one indexed page. Both sequences start at 1 and are append-only."""
        table, model = ('messages', ConversationMessage) if kind == 'messages' else ('events', ProjectEvent)
        rows = self._rows(f'''SELECT seq,data FROM {table} WHERE project_id=? AND seq<?
                             ORDER BY seq DESC LIMIT ?''', pid, before_seq, limit)
        return (rows[-1]['seq'] - 1 if rows else 0), [model.model_validate_json(row['data']) for row in reversed(rows)]

    def read_history(self, pid: str, created_at: str, kind: Literal['messages', 'events'], before_seq: int, limit: int,
                     *, mode: str, workspace_path: str | None):
        with self._transaction(read_only=True):
            meta = self.get_project_meta(pid)
            # Recheck the binding resolved by the HTTP layer in the same snapshot as the page.
            if (meta['created_at'] != created_at or meta['session_state'] != 'active'
                    or meta['mode'] != mode or meta['workspace_path'] != workspace_path):
                raise OrchestratorError('历史记录所属会话已变化，请刷新')
            return self._history_page(pid, kind, limit, before_seq)

    def get_project_detail(self, project_id: str, *, running: bool = False,
                           history_limit: int | None = None) -> ProjectDetailResponse:
        with self._transaction(read_only=True):
            approvals = self.list_approval_requests(project_id)
            view = self._view(project_id, approvals)
            brief, specs = self.get_brief(project_id), self.list_specs(project_id)
            reviews = {str(s.version): [] for s in specs}
            for review in self._list(SpecReview, '''SELECT data FROM spec_reviews WHERE project_id=?
                                    ORDER BY spec_version,round_number,rowid''', project_id):
                if str(review.spec_version) in reviews:
                    reviews[str(review.spec_version)].append(review)
            meta = self.get_project_meta(project_id)
            workflow = self.workflow(project_id)
            if meta['mode'] == 'demo' or view.status in {'waiting_approval', 'reconciling_operation'}:
                workflow.mode = 'execute'
            history = None
            if history_limit is None:
                messages = self.list_messages(project_id)
            else:
                history = HistoryWindow(limit=history_limit)
                history.message_offset, messages = self._history_page(project_id, 'messages', history.limit)
            # The partial index and both windows share this transaction's snapshot.
            # Retain the complete log for every execution, milestone and approval.
            if (history and not running and view.status in {'created', 'chat'} and workflow.mode == 'chat'
                    and not (approvals or specs or view.work_orders or view.latest_review or view.code_accepted)
                    and not self._rows(f'SELECT 1 FROM events WHERE project_id=? AND {_OUTSIDE_CHAT} LIMIT 1', project_id)):
                history.event_offset, events = self._history_page(project_id, 'events', history.limit)
            else:
                events = self.list_events(project_id)
            batch, orders = view.current_batch(events)
            detail = ProjectDetailResponse(view=view, mode=meta['mode'], demo_scenario=meta['demo_scenario'],
                created_at=meta['created_at'], pending_turns=self.pending_turns(project_id),
                memory_counts=self.memory_counts(project_id),
                workflow=workflow,
                title=meta['title'], session_state=meta['session_state'],
                harness_config=meta['harness_config'],
                workspace_path=meta.get('workspace_path') or '',
                brief=brief, specs=specs, proposals=self.list_proposals(project_id),
                baseline_runs=self.list_baseline_runs(project_id),
                spec_reviews=reviews,
                grants=self.list_grants(project_id),
                help_exchanges=self.list_help_exchanges(project_id),
                answer_orders=self._list(WorkOrder, '''SELECT data FROM work_orders WHERE project_id=?
                                         AND json_extract(data,'$.answer_for')!='' ORDER BY rowid''', project_id),
                deliverables=self.list_deliverables(project_id), evidence=self.list_evidence(project_id),
                approval_requests=approvals, approval_decisions=self.list_approval_decisions(project_id),
                external_operations=self.list_external_operations(project_id), events=events,
                current_order_ids=[o.order_id for o in orders],
                history=history, messages=messages, running=running, current_step=project_step(view, specs),
                awaiting_input=awaiting_input(view, brief, specs[-1] if specs else None))
            # Two generations of interrupted read-only QA could each leave an empty review.
            # Bind the earlier event to its stored decision, too, without expanding the API.
            if (batch and view.latest_review and view.latest_review.verdict == 'changes_requested'
                    and any(o.role_id == 'qa' and o.status == 'blocked' for o in orders)
                    and sum(e.event_type == 'project.reviewed' and e.seq > batch.seq for e in events) == 2):
                detail._previous_verification_review = self._one(ReviewReport,
                    'SELECT data FROM review_reports WHERE project_id=? ORDER BY rowid DESC LIMIT 1 OFFSET 1', project_id)
            return detail

    def save_brief(self, brief: RequirementBrief) -> None:
        with self._transaction() as db:
            if self.get_brief(brief.project_id) != brief:
                self._upsert('briefs', brief.project_id, brief)
                db.execute('''INSERT INTO brief_revisions(project_id,revision,data)
                              SELECT ?,COALESCE(MAX(revision),0)+1,? FROM brief_revisions WHERE project_id=?''',
                           (brief.project_id, brief.model_dump_json(), brief.project_id))

    def list_brief_revisions(self, project_id: str) -> list[RequirementBrief]:
        return self._list(RequirementBrief, 'SELECT data FROM brief_revisions WHERE project_id=? ORDER BY revision',
                          project_id)

    def save_baseline_run(self, run: BaselineRun) -> None:
        self._save('baseline_runs', run.project_id, run)

    def list_baseline_runs(self, project_id: str) -> list[BaselineRun]:
        return self._list(BaselineRun, 'SELECT data FROM baseline_runs WHERE project_id=? ORDER BY rowid', project_id)

    def get_brief(self, project_id: str) -> RequirementBrief | None:
        return self._one(RequirementBrief, 'SELECT data FROM briefs WHERE project_id=?', project_id)

    def save_proposal(self, project_id: str, proposal: Proposal) -> None:
        self._save('proposals', project_id, proposal)

    def list_proposals(self, project_id: str, round_number: int | None = None) -> list[Proposal]:
        return self._list(Proposal, '''SELECT data FROM proposals WHERE project_id=? AND (? IS NULL OR round_number=?)
                          ORDER BY iteration,round_number,rowid''', project_id, round_number, round_number)

    def save_spec(self, spec: UnifiedSpec) -> None:
        with self._transaction():
            latest = self.get_latest_spec(spec.project_id)
            if latest and spec.version < latest.version:
                previous = self._one(UnifiedSpec, 'SELECT data FROM specs WHERE project_id=? AND version=?',
                                     spec.project_id, spec.version)
                if previous != spec:
                    raise OrchestratorError(f'Cannot revise historical spec version {spec.version}')
                return
            self._upsert('specs', spec.project_id, spec)

    def get_latest_spec(self, project_id: str) -> UnifiedSpec | None:
        return self._one(UnifiedSpec, 'SELECT data FROM specs WHERE project_id=? ORDER BY version DESC LIMIT 1', project_id)

    def list_specs(self, project_id: str) -> list[UnifiedSpec]:
        return self._list(UnifiedSpec, 'SELECT data FROM specs WHERE project_id=? ORDER BY version', project_id)

    def save_spec_review(self, project_id: str, review: SpecReview) -> None:
        self._save('spec_reviews', project_id, review)

    def list_spec_reviews(self, project_id: str, spec_version: int) -> list[SpecReview]:
        return self._list(SpecReview, 'SELECT data FROM spec_reviews WHERE project_id=? AND spec_version=? ORDER BY round_number,rowid',
                          project_id, spec_version)

    def save_grant(self, grant: TaskGrant) -> None:
        with self._transaction() as db:
            old = self._one(TaskGrant, 'SELECT data FROM task_grants WHERE attempt_id=?', grant.attempt_id)
            if old:
                immutable = set(TaskGrant.model_fields) - {'base_snapshot', 'revoked_at', 'reason'}
                if (any(getattr(old, k) != getattr(grant, k) for k in immutable)
                        or old.revoked_at and old != grant or not grant.revoked_at and old != grant):
                    raise OrchestratorError('已签发的任务授权不能改写或重新启用')
            elif not grant.revoked_at:
                # A crashed process cannot leave a live grant. A subsequent attempt
                # definitively supersedes that in-memory lease, including in the UI.
                db.execute("""UPDATE task_grants SET data=json_set(data, '$.revoked_at', ?, '$.reason', 'superseded')
                    WHERE project_id=? AND json_extract(data,'$.order_id')=?
                    AND COALESCE(json_extract(data,'$.revoked_at'),'')=''""",
                    (grant.issued_at, grant.project_id, grant.order_id))
            self._upsert('task_grants', grant.project_id, grant)

    def list_grants(self, project_id: str) -> list[TaskGrant]:
        return self._list(TaskGrant, 'SELECT data FROM task_grants WHERE project_id=? ORDER BY rowid', project_id)

    def save_work_order(self, order: WorkOrder) -> None:
        self._save('work_orders', order.project_id, order)

    def save_help_exchange(self, exchange: HelpExchange, *orders: WorkOrder) -> None:
        """Commit receipt and related dependency changes at the same checkpoint."""
        exchange.updated_at = utc_now_iso()
        with self._transaction():
            self._upsert('help_exchanges', exchange.project_id, exchange)
            for order in orders:
                if order.project_id != exchange.project_id or order.spec_version != exchange.spec_version:
                    raise OrchestratorError('支援交接不属于当前项目和规格')
                self._upsert('work_orders', order.project_id, order)

    def list_help_exchanges(self, project_id: str) -> list[HelpExchange]:
        return self._list(HelpExchange, 'SELECT data FROM help_exchanges WHERE project_id=? ORDER BY rowid', project_id)

    def get_work_order(self, order_id: str) -> WorkOrder | None:
        return self._one(WorkOrder, 'SELECT data FROM work_orders WHERE order_id=?', order_id)

    def list_work_orders(self, project_id: str) -> list[WorkOrder]:
        return self._list(WorkOrder, 'SELECT data FROM work_orders WHERE project_id=? ORDER BY rowid', project_id)

    def save_deliverable(self, project_id: str, deliverable: Deliverable) -> None:
        with self._transaction():
            if deliverable.attempt_id:
                saved = self._one(Deliverable, '''SELECT data FROM deliverables WHERE project_id=? AND order_id=?
                                 AND spec_version=? AND attempt_key=?''', project_id, deliverable.order_id,
                                 deliverable.spec_version, 'attempt:' + deliverable.attempt_id)
                if saved:
                    if saved != deliverable:
                        raise OrchestratorError('该执行轮次已有交付记录，不允许覆盖')
                    return
            self._upsert('deliverables', project_id, deliverable)

    def list_deliverables(self, project_id: str, order_id: str | None = None) -> list[Deliverable]:
        return self._list(Deliverable, '''SELECT data FROM deliverables WHERE project_id=? AND (? IS NULL OR order_id=?)
                          ORDER BY rowid''', project_id, order_id, order_id)

    def save_evidence(self, evidence: VerificationEvidence) -> None:
        with self._transaction():
            old = self._one(VerificationEvidence, 'SELECT data FROM evidence WHERE project_id=? AND evidence_id=?',
                            evidence.project_id, evidence.evidence_id)
            if old:
                ignored = {'stale', 'created_at'}
                if old.model_dump(exclude=ignored) != evidence.model_dump(exclude=ignored):
                    raise OrchestratorError('证据 ID 已绑定其他记录，不能改写来源、执行轮次或结果')
                if old.stale or not evidence.stale:
                    return
                evidence = old.model_copy(update={'stale': True})
            self._upsert('evidence', evidence.project_id, evidence)

    def list_evidence(self, project_id: str, *, only_fresh: bool = False,
                      snapshot_hash: str | None = None) -> list[VerificationEvidence]:
        return self._list(VerificationEvidence, '''SELECT data FROM evidence WHERE project_id=? AND (?=0 OR stale=0)
                          AND (? IS NULL OR snapshot_hash=?) ORDER BY rowid''', project_id, only_fresh, snapshot_hash, snapshot_hash)

    def invalidate_evidence_for_snapshot(self, project_id: str, new_snapshot_hash: str,
                                         affected_criteria_ids: list[str] | None = None) -> int:
        criteria = None if affected_criteria_ids is None else json.dumps(affected_criteria_ids)
        with self._transaction() as db:
            return db.execute('''UPDATE evidence SET data=json_set(data,'$.stale',json('true'))
                WHERE project_id=? AND snapshot_hash<>? AND stale=0 AND (? IS NULL OR EXISTS (
                    SELECT 1 FROM json_each(evidence.data,'$.criteria_ids') e JOIN json_each(?) c ON e.value=c.value
                ))''', (project_id, new_snapshot_hash, criteria, criteria)).rowcount

    def save_review_report(self, report: ReviewReport) -> None:
        self._save('review_reports', report.project_id, report)

    def get_latest_review(self, project_id: str) -> ReviewReport | None:
        return self._one(ReviewReport, 'SELECT data FROM review_reports WHERE project_id=? ORDER BY rowid DESC LIMIT 1', project_id)

    def save_approval_request(self, request: ApprovalRequest) -> None:
        with self._transaction():
            old = self._one(ApprovalRequest, 'SELECT data FROM approval_requests WHERE approval_id=?', request.approval_id)
            if old:
                if old.model_dump(exclude={'status'}) != request.model_dump(exclude={'status'}):
                    raise OrchestratorError('Approval request binding is immutable')
                if old.status != ApprovalStatus.PENDING:
                    return
            self._upsert('approval_requests', request.project_id, request)

    def list_approval_requests(self, project_id: str) -> list[ApprovalRequest]:
        return self._list(ApprovalRequest, 'SELECT data FROM approval_requests WHERE project_id=? ORDER BY rowid', project_id)

    def save_approval_decision(self, project_id: str, decision: ApprovalDecision) -> None:
        with self._transaction():
            request = self._one(ApprovalRequest, 'SELECT data FROM approval_requests WHERE project_id=? AND approval_id=?',
                                project_id, decision.approval_id)
            if not request or request.operation != decision.operation or request.artifact_version != decision.artifact_version:
                raise OrchestratorError('Decision does not match the stored request')
            old = self._one(ApprovalDecision, 'SELECT data FROM approval_decisions WHERE project_id=? AND approval_id=?',
                            project_id, decision.approval_id)
            if old == decision:
                return
            if old or request.status != ApprovalStatus.PENDING:
                raise OrchestratorError('Approval request is already closed')
            self._upsert('approval_decisions', project_id, decision)
            status = ApprovalStatus.APPROVED if decision.approved else ApprovalStatus.REJECTED
            self._upsert('approval_requests', project_id, request.model_copy(update={'status': status}))

    def list_approval_decisions(self, project_id: str) -> list[ApprovalDecision]:
        return self._list(ApprovalDecision, 'SELECT data FROM approval_decisions WHERE project_id=? ORDER BY rowid', project_id)

    def save_external_operation(self, record: ExternalOperationRecord) -> None:
        self._save('external_operations', record.project_id, record)

    def update_external_operation_status(self, op_id: str, status: ExternalOpStatus, external_ref: str = '') -> None:
        with self._transaction():
            old = self._one(ExternalOperationRecord, 'SELECT data FROM external_operations WHERE op_id=?', op_id)
            if old is None:
                raise OrchestratorError(f'Unknown external operation: {op_id}')
            updated = old.model_copy(update={'status': status, 'external_ref': external_ref or old.external_ref,
                                             'updated_at': utc_now_iso()})
            self._upsert('external_operations', old.project_id, updated)

    def list_external_operations(self, project_id: str) -> list[ExternalOperationRecord]:
        return self._list(ExternalOperationRecord, 'SELECT data FROM external_operations WHERE project_id=? ORDER BY rowid', project_id)

    def _insert_event(self, db: sqlite3.Connection, event: ProjectEvent) -> ProjectEvent:
        seq = db.execute('SELECT COALESCE(MAX(seq),0)+1 FROM events WHERE project_id=?', (event.project_id,)).fetchone()[0]
        saved = event.model_copy(update={'seq': seq})
        db.execute('INSERT INTO events(project_id,seq,data) VALUES(?,?,?)', (event.project_id, seq, saved.model_dump_json()))
        self._touch(event.project_id)
        return saved

    def append_event(self, event: ProjectEvent, *, mark_deployed: bool = False) -> ProjectEvent:
        with self._transaction() as db:
            saved = self._insert_event(db, event)
            if mark_deployed:
                # Keep the user's deployment flag and terminal event on the same side of a crash.
                db.execute('UPDATE projects SET deployed_to_production=1 WHERE project_id=?', (event.project_id,))
        self._notify_event(saved)
        return saved

    def _notify_event(self, saved: ProjectEvent) -> None:
        with self._lock:
            listeners = tuple(self._listeners)
        for listener in listeners:
            try:
                listener(saved)
            except Exception:
                continue

    def add_event_listener(self, callback: Callable[[ProjectEvent], None]) -> None:
        with self._lock:
            self._listeners.add(callback)

    def remove_event_listener(self, callback: Callable[[ProjectEvent], None]) -> None:
        with self._lock:
            self._listeners.discard(callback)

    def list_events(self, project_id: str) -> list[ProjectEvent]:
        return self.list_events_after(project_id)

    def list_events_after(self, project_id: str, after_seq: int = 0) -> list[ProjectEvent]:
        return self._list(ProjectEvent, 'SELECT data FROM events WHERE project_id=? AND seq>? ORDER BY seq', project_id, after_seq)

    def read_event_batch(self, project_id: str, after_seq: int) -> tuple[list[ProjectEvent], str, int]:
        events, _, status, step = self.read_stream_batch(project_id, after_seq, None)
        return events, status, step

    def read_stream_batch(self, project_id: str, after_seq: int, after_message_seq: int | None,
                          *, created_at: str | None = None):
        # An idle frame must never overtake the last message or event.
        with self._transaction(read_only=True) as db:
            if created_at is not None:
                meta = self.get_project_meta(project_id)
                if meta['created_at'] != created_at or meta['session_state'] != 'active':
                    raise ProjectNotFoundError(f'Inactive project: {project_id}')
            row = db.execute(f'SELECT p.status, {_STEP_FLAGS} FROM projects p WHERE project_id=?',
                             (project_id,)).fetchone()
            if not row:
                raise ProjectNotFoundError(f'Unknown project: {project_id}')
            messages = [] if after_message_seq is None else self._list(ConversationMessage,
                'SELECT data FROM messages WHERE project_id=? AND seq>? ORDER BY seq', project_id, after_message_seq)
            return self.list_events_after(project_id, after_seq), messages, row['status'], _step(*row)

    def pending_turns(self, pid: str) -> list[QueuedTurn]:
        return self._list(QueuedTurn, 'SELECT data FROM queued_turns WHERE project_id=? AND data IS NOT NULL ORDER BY rowid', pid)

    def _queue_event(self, db: sqlite3.Connection, pid: str, action: str, queued_id: str = '') -> ProjectEvent:
        payload = {'action': action}
        if queued_id:
            payload['queued_id'] = queued_id
        return self._insert_event(db, ProjectEvent(project_id=pid, actor='system', event_type='queue.changed', payload=payload))

    def _check_queue_session(self, pid: str, created_at: str) -> None:
        meta = self.get_project_meta(pid)
        if meta['created_at'] != created_at or meta['session_state'] != 'active' or meta['mode'] != 'live':
            raise OrchestratorError('排队消息所属会话已变化')

    def _hold_queued_turn(self, db: sqlite3.Connection, pid: str, item: QueuedTurn) -> bool:
        # Check both on enqueue and on acknowledgement in the write transaction.
        if item.mode == 'chat' or self.workflow(pid).mode != 'execute':
            return False
        if item.mode == 'plan':
            return True
        status = db.execute('SELECT status FROM projects WHERE project_id=?', (pid,)).fetchone()[0]
        return status != 'completed'

    def queue_turn(self, pid: str, created_at: str, queued_id: str, item: QueuedTurn | None) -> None:
        with self._transaction() as db:
            self._check_queue_session(pid, created_at)
            if item is None:
                if not db.execute('UPDATE queued_turns SET data=NULL WHERE project_id=? AND queued_id=? AND data IS NOT NULL',
                                  (pid, queued_id)).rowcount:
                    return
            else:
                if queued_id != item.queued_id:
                    raise OrchestratorError('消息编号不匹配')
                prior = db.execute('SELECT data FROM queued_turns WHERE project_id=? AND queued_id=?', (pid, queued_id)).fetchone()
                if prior:
                    if prior['data']:
                        original = QueuedTurn.model_validate_json(prior['data'])
                        if original.model_copy(update={'paused': item.paused}) != item:
                            raise OrchestratorError('消息编号已被不同内容使用')
                    return  # An acknowledgement may have been lost after acceptance or cancellation.
                if len(self.pending_turns(pid)) >= 100:
                    raise OrchestratorError('已有 100 条排队消息，请先处理现有队列')
                # An add submitted on a planning tab can reach us after confirmation.
                # Only fresh read-only chat can flow automatically during execution.
                if self._hold_queued_turn(db, pid, item):
                    item = item.model_copy(update={'paused': True})
                db.execute('INSERT INTO queued_turns VALUES(?,?,?)', (pid, queued_id, item.model_dump_json()))
            event = self._queue_event(db, pid, 'add' if item else 'cancel', queued_id)
        self._notify_event(event)

    def _pause_turns(self, db: sqlite3.Connection, pid: str) -> ProjectEvent | None:
        changed = db.execute("UPDATE queued_turns SET data=json_set(data,'$.paused',json('true')) "
                             "WHERE project_id=? AND data IS NOT NULL AND NOT COALESCE(json_extract(data,'$.paused'),0)",
                             (pid,))
        return self._queue_event(db, pid, 'pause') if changed.rowcount else None

    def pause_queue(self, pid: str, *, created_at: str | None = None, queued_id: str | None = None) -> None:
        with self._transaction() as db:
            if created_at is not None:
                self._check_queue_session(pid, created_at)
            if queued_id is not None:
                # Retrying a pause must never affect messages added after that head was handled.
                queue = self.pending_turns(pid)
                if not queue or queue[0].queued_id != queued_id or queue[0].paused:
                    return
            event = self._pause_turns(db, pid)
        if event:
            self._notify_event(event)

    def save_message(self, message: ConversationMessage) -> ConversationMessage:
        with self._transaction() as db:
            if queued_id := message.metadata.get('queued_id'):
                # Check ordering and acknowledge in the transaction that commits the user message.
                queue = self.pending_turns(message.project_id)
                if (message.role != 'user' or not queue or queue[0].queued_id != queued_id
                        or queue[0].text != message.content or queue[0].mode != message.metadata.get('mode')
                        or queue[0].consultants != message.metadata.get('consultants')):
                    raise QueueChangedError('排队消息已处理、已取消或次序已变化')
                if message.metadata.get('queue_automatic') and (
                        queue[0].paused or self._hold_queued_turn(db, message.project_id, queue[0])):
                    raise QueueChangedError('排队消息已暂停，请手动继续')
                db.execute('UPDATE queued_turns SET data=NULL WHERE project_id=? AND queued_id=?',
                           (message.project_id, queued_id))
            db.execute('''INSERT INTO messages(project_id,seq,data) SELECT ?,COALESCE(MAX(seq),0)+1,?
                FROM messages WHERE project_id=?''', (message.project_id, message.model_dump_json(), message.project_id))
            if queued_id:
                event = self._queue_event(db, message.project_id, 'sent', queued_id)
            else:
                self._touch(message.project_id)
        if queued_id:
            self._notify_event(event)
        if self._on_message:
            try:
                self._on_message(message.project_id)
            except Exception:
                # A broken subscriber cannot invalidate an already committed message.
                pass
        return message

    def list_messages(self, project_id: str) -> list[ConversationMessage]:
        return self._list(ConversationMessage, 'SELECT data FROM messages WHERE project_id=? ORDER BY seq', project_id)
