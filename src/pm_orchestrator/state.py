"""Transactional SQLite store owned by the project orchestrator."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from threading import RLock
from typing import Self

from pm_orchestrator.interfaces import OrchestratorError
from pm_orchestrator.models import (
    ApprovalDecision, ApprovalRequest, ApprovalStatus, Deliverable, ExternalOperationRecord,
    ExternalOpStatus, ProjectEvent, ProjectSnapshotView, Proposal, RequirementBrief, ReviewReport,
    SpecReview, StrictModel, UnifiedSpec, VerificationEvidence, WorkOrder, utc_now_iso,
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
CREATE TABLE IF NOT EXISTS proposals (
    project_id TEXT NOT NULL REFERENCES projects, data TEXT NOT NULL,
    round_number INTEGER AS (json_extract(data, '$.round_number')),
    instance_id TEXT AS (json_extract(data, '$.instance_id')), UNIQUE(project_id, round_number, instance_id)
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
"""


class StateStore:
    def __init__(self, db_path: Path | str) -> None:
        path = Path(db_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = RLock()
        self._db = sqlite3.connect(path, isolation_level=None, check_same_thread=False, timeout=30)
        self._db.row_factory = sqlite3.Row
        self._db.execute('PRAGMA journal_mode=WAL')
        self._db.execute('PRAGMA foreign_keys=ON')
        self._db.executescript(_SCHEMA)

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

    def create_project(self, project_id: str, user_request: str, initial_snapshot: str) -> None:
        with self._transaction() as db:
            db.execute('INSERT INTO projects(project_id,user_request,current_snapshot) VALUES(?,?,?)',
                       (project_id, user_request, initial_snapshot))

    def update_project_status(self, project_id: str, *, status: str | None = None, current_snapshot: str | None = None,
                              code_accepted: bool | None = None, deployed_to_production: bool | None = None) -> None:
        with self._transaction() as db:
            result = db.execute('''UPDATE projects SET status=COALESCE(?,status), current_snapshot=COALESCE(?,current_snapshot),
                code_accepted=COALESCE(?,code_accepted), deployed_to_production=COALESCE(?,deployed_to_production)
                WHERE project_id=?''', (status, current_snapshot, code_accepted, deployed_to_production, project_id))
            if not result.rowcount:
                raise OrchestratorError(f'Unknown project: {project_id}')

    def get_project_view(self, project_id: str) -> ProjectSnapshotView:
        with self._transaction(read_only=True) as db:
            row = db.execute('SELECT * FROM projects WHERE project_id=?', (project_id,)).fetchone()
            if row is None:
                raise OrchestratorError(f'Unknown project: {project_id}')
            version = db.execute('SELECT COALESCE(MAX(version),0) FROM specs WHERE project_id=?', (project_id,)).fetchone()[0]
            return ProjectSnapshotView(**dict(row), current_spec_version=version, work_orders=self.list_work_orders(project_id),
                                       pending_approvals=[r for r in self.list_approval_requests(project_id)
                                                          if r.status == ApprovalStatus.PENDING],
                                       latest_review=self.get_latest_review(project_id))

    def save_brief(self, brief: RequirementBrief) -> None:
        self._save('briefs', brief.project_id, brief)

    def get_brief(self, project_id: str) -> RequirementBrief | None:
        return self._one(RequirementBrief, 'SELECT data FROM briefs WHERE project_id=?', project_id)

    def save_proposal(self, project_id: str, proposal: Proposal) -> None:
        self._save('proposals', project_id, proposal)

    def list_proposals(self, project_id: str, round_number: int | None = None) -> list[Proposal]:
        return self._list(Proposal, '''SELECT data FROM proposals WHERE project_id=? AND (? IS NULL OR round_number=?)
                          ORDER BY round_number,rowid''', project_id, round_number, round_number)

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

    def append_event(self, event: ProjectEvent) -> ProjectEvent:
        with self._transaction() as db:
            seq = db.execute('SELECT COALESCE(MAX(seq),0)+1 FROM events WHERE project_id=?', (event.project_id,)).fetchone()[0]
            saved = event.model_copy(update={'seq': seq})
            db.execute('INSERT INTO events(project_id,seq,data) VALUES(?,?,?)', (event.project_id, seq, saved.model_dump_json()))
            return saved

    def list_events(self, project_id: str) -> list[ProjectEvent]:
        return self._list(ProjectEvent, 'SELECT data FROM events WHERE project_id=? ORDER BY seq', project_id)
