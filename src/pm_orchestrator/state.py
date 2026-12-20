"""Transactional SQLite store owned by the project orchestrator."""

from __future__ import annotations

import json
import sqlite3
from collections import Counter, defaultdict
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from threading import RLock
from typing import Any, Self

from pm_orchestrator.interfaces import OrchestratorError, ProjectNotFoundError
from pm_orchestrator.models import (
    ApprovalDecision, ApprovalRequest, ApprovalStatus, ConversationMessage, Deliverable, ExternalOperationRecord,
    ExternalOpStatus, ProjectDetailResponse, ProjectEvent, ProjectSnapshotView, ProjectSummary, Proposal,
    RequirementBrief, ReviewReport, SpecReview, SpecStatus, StrictModel, UnifiedSpec, VerificationEvidence,
    AgentMemory, BaselineRun, ProjectHarnessConfig, SessionAction, Workflow, WorkOrder, utc_now_iso,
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
CREATE TABLE IF NOT EXISTS deliverables (
    project_id TEXT NOT NULL REFERENCES projects, data TEXT NOT NULL,
    order_id TEXT AS (json_extract(data, '$.order_id')), result_snapshot TEXT AS (json_extract(data, '$.result_snapshot')),
    spec_version INTEGER AS (json_extract(data, '$.spec_version')), UNIQUE(project_id, order_id, spec_version, result_snapshot)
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
CREATE TABLE IF NOT EXISTS project_meta (
    project_id TEXT PRIMARY KEY REFERENCES projects, mode TEXT NOT NULL DEFAULT 'live', demo_scenario TEXT,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS harness_defaults (
    workspace TEXT PRIMARY KEY, config TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS messages (
    project_id TEXT NOT NULL REFERENCES projects, seq INTEGER NOT NULL, data TEXT NOT NULL, PRIMARY KEY(project_id, seq)
);
CREATE TABLE IF NOT EXISTS workflows (
    project_id TEXT PRIMARY KEY REFERENCES projects, data TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS agent_memory (
    project_id TEXT NOT NULL REFERENCES projects, data TEXT NOT NULL,
    actor TEXT AS (json_extract(data, '$.actor')), UNIQUE(project_id, actor)
);
"""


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


_PROPOSALS = """
CREATE TABLE IF NOT EXISTS proposals (
    project_id TEXT NOT NULL REFERENCES projects, data TEXT NOT NULL,
    iteration INTEGER AS (COALESCE(json_extract(data, '$.iteration'), 1)),
    round_number INTEGER AS (json_extract(data, '$.round_number')),
    instance_id TEXT AS (json_extract(data, '$.instance_id')),
    UNIQUE(project_id, iteration, round_number, instance_id)
)
"""


class StateStore:
    def __init__(self, db_path: Path | str, *, on_message: Callable[[str], None] | None = None) -> None:
        path = Path(db_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = RLock()
        self._listeners: set[Callable[[ProjectEvent], None]] = set()
        self._on_message = on_message
        self._db = sqlite3.connect(path, isolation_level=None, check_same_thread=False, timeout=30)
        self._db.row_factory = sqlite3.Row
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
                       workspace_path: str | None = None, harness_config: ProjectHarnessConfig | None = None) -> None:
        with self._transaction() as db:
            db.execute('INSERT INTO projects(project_id,user_request,current_snapshot) VALUES(?,?,?)',
                       (project_id, user_request, initial_snapshot))
            now = utc_now_iso()
            db.execute('''INSERT INTO project_meta(project_id,mode,demo_scenario,created_at,updated_at,workspace_path,harness_config)
                          VALUES(?,?,?,?,?,?,?)''', (project_id, mode, demo_scenario, now, now, workspace_path,
                                                     (harness_config or ProjectHarnessConfig()).model_dump_json()))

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
        return ProjectSnapshotView(**dict(rows[0]), current_spec_version=version, work_orders=self.list_work_orders(project_id),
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
                for table in ('workflows', 'agent_memory', 'approval_decisions', 'approval_requests', 'external_operations', 'review_reports',
                              'evidence', 'deliverables', 'work_orders', 'spec_reviews', 'specs', 'proposals',
                              'baseline_runs', 'brief_revisions', 'briefs', 'messages', 'events', 'project_meta', 'projects'):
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
            db.execute('UPDATE project_meta SET session_state=?, updated_at=? WHERE project_id=?',
                       (target, utc_now_iso(), project_id))

    def workflow(self, pid: str) -> Workflow:
        return self._one(Workflow, 'SELECT data FROM workflows WHERE project_id=?', pid) or Workflow()

    def save_workflow(self, pid: str, workflow: Workflow) -> None:
        self._save('workflows', pid, workflow)

    def memory(self, pid: str, actor: str) -> AgentMemory | None:
        return self._one(AgentMemory, 'SELECT data FROM agent_memory WHERE project_id=? AND actor=?', pid, actor)

    def save_memory(self, pid: str, memory: AgentMemory) -> None:
        self._save('agent_memory', pid, memory)

    def list_projects(self, *, include_inactive: bool = False) -> list[ProjectSummary]:
        # Fetch the sidebar in one snapshot. Keep work orders separate so a
        # project with many orders doesn't repeat its metadata in every row.
        with self._transaction(read_only=True) as db:
            rows = db.execute(f"""
                SELECT m.*, p.user_request, p.status, p.current_snapshot, p.code_accepted, p.deployed_to_production,
                    (SELECT COALESCE(MAX(version),0) FROM specs WHERE project_id=p.project_id) AS current_spec_version,
                    (SELECT COUNT(*) FROM approval_requests WHERE project_id=p.project_id
                        AND COALESCE(json_extract(data,'$.status'),'pending')='pending') AS pending_approval_count,
                    json_extract(b.data,'$.selected_members') AS members,
                    json_extract(w.data,'$.mode') AS workflow_mode, json_extract(w.data,'$.consultants') AS consultants,
                    {_STEP_FLAGS}
                FROM projects p JOIN project_meta m USING(project_id)
                LEFT JOIN briefs b USING(project_id) LEFT JOIN workflows w USING(project_id)
                WHERE ? OR m.session_state='active' ORDER BY m.updated_at DESC,p.rowid DESC
            """, (include_inactive,)).fetchall()
            orders = db.execute("""
                SELECT o.project_id, json_extract(o.data,'$.role_id'), COALESCE(json_extract(o.data,'$.status'),'pending')
                FROM work_orders o JOIN project_meta m USING(project_id)
                WHERE ? OR m.session_state='active' ORDER BY o.rowid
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
            summaries.append(ProjectSummary(**data, active_roles=list(dict.fromkeys(roles)), work_order_counts=counts[pid]))
        return summaries

    def get_project_detail(self, project_id: str, *, running: bool = False) -> ProjectDetailResponse:
        with self._transaction(read_only=True):
            approvals = self.list_approval_requests(project_id)
            view = self._view(project_id, approvals)
            events = self.list_events(project_id)
            _, orders = view.current_batch(events)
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
            return ProjectDetailResponse(view=view, mode=meta['mode'], demo_scenario=meta['demo_scenario'],
                workflow=workflow,
                title=meta['title'], session_state=meta['session_state'],
                harness_config=meta['harness_config'],
                workspace_path=meta.get('workspace_path') or '',
                brief=brief, specs=specs, proposals=self.list_proposals(project_id),
                baseline_runs=self.list_baseline_runs(project_id),
                spec_reviews=reviews,
                deliverables=self.list_deliverables(project_id), evidence=self.list_evidence(project_id),
                approval_requests=approvals, approval_decisions=self.list_approval_decisions(project_id),
                external_operations=self.list_external_operations(project_id), events=events,
                current_order_ids=[o.order_id for o in orders],
                messages=self.list_messages(project_id), running=running, current_step=project_step(view, specs),
                awaiting_input=awaiting_input(view, brief, specs[-1] if specs else None))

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

    def save_work_order(self, order: WorkOrder) -> None:
        self._save('work_orders', order.project_id, order)

    def get_work_order(self, order_id: str) -> WorkOrder | None:
        return self._one(WorkOrder, 'SELECT data FROM work_orders WHERE order_id=?', order_id)

    def list_work_orders(self, project_id: str) -> list[WorkOrder]:
        return self._list(WorkOrder, 'SELECT data FROM work_orders WHERE project_id=? ORDER BY rowid', project_id)

    def save_deliverable(self, project_id: str, deliverable: Deliverable) -> None:
        self._save('deliverables', project_id, deliverable)

    def list_deliverables(self, project_id: str, order_id: str | None = None) -> list[Deliverable]:
        return self._list(Deliverable, '''SELECT data FROM deliverables WHERE project_id=? AND (? IS NULL OR order_id=?)
                          ORDER BY rowid''', project_id, order_id, order_id)

    def save_evidence(self, evidence: VerificationEvidence) -> None:
        with self._transaction():
            old = self._one(VerificationEvidence, 'SELECT data FROM evidence WHERE project_id=? AND evidence_id=?',
                            evidence.project_id, evidence.evidence_id)
            if old and old.stale:
                evidence = evidence.model_copy(update={'stale': True})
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

    def append_event(self, event: ProjectEvent, *, mark_deployed: bool = False) -> ProjectEvent:
        with self._transaction() as db:
            seq = db.execute('SELECT COALESCE(MAX(seq),0)+1 FROM events WHERE project_id=?', (event.project_id,)).fetchone()[0]
            saved = event.model_copy(update={'seq': seq})
            db.execute('INSERT INTO events(project_id,seq,data) VALUES(?,?,?)', (event.project_id, seq, saved.model_dump_json()))
            if mark_deployed:
                # Keep the user's deployment flag and terminal event on the same side of a crash.
                db.execute('UPDATE projects SET deployed_to_production=1 WHERE project_id=?', (event.project_id,))
            self._touch(event.project_id)
            listeners = tuple(self._listeners)
        for listener in listeners:
            try:
                listener(saved)
            except Exception:
                continue
        return saved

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

    def read_stream_batch(self, project_id: str, after_seq: int, after_message_seq: int | None):
        # An idle frame must never overtake the last message or event.
        with self._transaction(read_only=True) as db:
            row = db.execute(f'SELECT p.status, {_STEP_FLAGS} FROM projects p WHERE project_id=?',
                             (project_id,)).fetchone()
            if not row:
                raise ProjectNotFoundError(f'Unknown project: {project_id}')
            messages = [] if after_message_seq is None else self._list(ConversationMessage,
                'SELECT data FROM messages WHERE project_id=? AND seq>? ORDER BY seq', project_id, after_message_seq)
            return self.list_events_after(project_id, after_seq), messages, row['status'], _step(*row)

    def save_message(self, message: ConversationMessage) -> ConversationMessage:
        with self._transaction() as db:
            db.execute('''INSERT INTO messages(project_id,seq,data) SELECT ?,COALESCE(MAX(seq),0)+1,?
                FROM messages WHERE project_id=?''', (message.project_id, message.model_dump_json(), message.project_id))
            self._touch(message.project_id)
        if self._on_message:
            try:
                self._on_message(message.project_id)
            except Exception:
                # A broken subscriber cannot invalidate an already committed message.
                pass
        return message

    def list_messages(self, project_id: str) -> list[ConversationMessage]:
        return self._list(ConversationMessage, 'SELECT data FROM messages WHERE project_id=? ORDER BY seq', project_id)
