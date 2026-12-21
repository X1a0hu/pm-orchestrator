"""Exercise command retries through real grants, sandbox, cross-review selection and PM prompts."""

import json

import pytest

from pm_orchestrator import models as m, recovery
from pm_orchestrator.features import FeatureSettings
from pm_orchestrator.interfaces import LLMChatResponse, OrchestratorError, ToolCallRequest
from pm_orchestrator.orchestrator import create_orchestrator


class RetryTeam:
    def __init__(self, *, qa, check, handoff=False, retry='A', extra_check=None):
        self.qa, self.check, self.handoff, self.retry = qa, check, handoff, retry
        self.extra_check = extra_check
        self.final = None

    def chat_with_tools(self, messages, tools, *, model):
        if len(messages) > 2:
            return LLMChatResponse(model=model)
        order = json.loads(messages[1]['content'])['work_order']
        calls = []
        if order['role_id'] == 'implementer':
            calls.append(('write_file', dict(relative_path=order['write_scope'][0], content='save')))
        if (order['role_id'] == 'qa') == self.qa:
            if order['criteria_ids'][0] == 'A':
                calls.append(('run_command', dict(command=self.check, criteria_ids=['A'])))
                calls.append(('run_command', dict(command=self.check, criteria_ids=[self.retry])))
                if self.extra_check:
                    calls.append(('run_command', dict(command=self.extra_check, criteria_ids=['A'])))
            if 'B' in order['criteria_ids']:
                calls.append(('run_command', dict(command='test -f b.txt', criteria_ids=['B'])))
        return LLMChatResponse(model=model, tool_calls=[ToolCallRequest(str(i), t, a) for i, (t, a) in enumerate(calls)])

    def complete_json(self, messages, schema, *, model):
        data = json.loads(messages[1]['content'])
        if schema is m.ReviewReport:
            self.final = data
            assert model == 'reviewer'
            return schema(review_id='pm', project_id='p', spec_version=1, snapshot_hash=data['current_snapshot'],
                          verdict='accepted', code_accepted=True, summary='checked',
                          criteria_statuses=[dict(criterion_id=cid, status='verified') for cid in ('A', 'B')])
        order = data['work_order']
        requests = []
        if self.handoff and order['instance_id'] == 'dev':
            requests = [dict(request_id='verify-both', work_order_id=order['order_id'], from_instance_id='dev',
                             discovered_dependency='check both', needed_capability='independent_verification',
                             suggested_role_id='qa', blocks_current_order=True)]
        return schema(summary='check', criteria_claimed=order['criteria_ids'], verification_passed=True,
                      help_requests=requests)


def exercise(tmp_path, monkeypatch, team, *, retest_error=None, conflicting_pm=False):
    config = m.ProjectHarnessConfig(default_model='writer', role_bindings={
        role: dict(backend='custom_api', model='reviewer') for role in ('qa', 'pm')})
    if conflicting_pm:
        config.role_bindings = {}
    pm = create_orchestrator(tmp_path, llm=team, harness_config=config,
                             features=FeatureSettings(work_orders_enabled=True, qa_enabled=team.qa))
    invoke = pm.workspace.run_command
    attempts = 0

    def interrupted(command, **kwargs):
        nonlocal attempts
        if command == team.check:
            attempts += 1
            if attempts == 1:
                raise OrchestratorError('transient timeout')
            if attempts == 3 and retest_error is not None:
                raise OrchestratorError(retest_error)
        return invoke(command, **kwargs)

    monkeypatch.setattr(pm.workspace, 'run_command', interrupted)
    with pm.store as store:
        if team.qa:
            (tmp_path / 'b.txt').write_text('save')
        before = pm.workspace.compute_snapshot()
        store.create_project('p', 'edit', before, harness_config=config, workspace_path=str(tmp_path))
        plan = m.DraftPlan(revision=1, token='confirmed', snapshot=before, content='edit', write_scope=['a.txt', 'b.txt'])
        store.save_workflow('p', m.Workflow(mode='execute', revision=1, plan=plan))
        pm._event('p', 'plan.confirmed', revision=1, snapshot=before, scope=plan.write_scope, lightweight=False)
        members = [m.RoleAssignment(instance_id='dev', role_id='implementer', rationale='write',
                     write_scope=['a.txt'], deliverable_owner_for=['A', 'B'] if team.qa else ['A'])]
        if team.qa and not team.handoff:
            members.append(m.RoleAssignment(instance_id='qa', role_id='qa', rationale='check',
                           allowed_tools=['read_file', 'run_command']))
        elif not team.qa:
            members.append(m.RoleAssignment(instance_id='second', role_id='implementer', rationale='edit',
                           write_scope=['b.txt'], deliverable_owner_for=['B']))
        brief = m.RequirementBrief(project_id='p', user_request='edit', summary='edit', selected_members=members,
            acceptance_criteria=[dict(id=cid, description=cid, verifiable_by='qa' if team.qa else 'implementer')
                                 for cid in ('A', 'B')])
        spec = m.UnifiedSpec(project_id='p', version=1, status='locked', summary='edit',
            clauses=[dict(clause_id='c', owner_instance_id='dev', title='edit', details='edit')],
            acceptance_criteria=brief.acceptance_criteria)
        store.save_brief(brief)
        store.save_spec(spec)
        pm._create_orders(brief, spec, members)
        pm._advance(brief, spec)
        return store.get_project_detail('p'), attempts


@pytest.mark.parametrize('result,retest_error', [(0, None), (1, None), (125, 'transient timeout'), (125, '')])
def test_new_pm_reads_original_candidate_retest_without_new_execution_grants(tmp_path, monkeypatch, result, retest_error):
    command = 'test -f a.txt' + (' && test ! -f b.txt' if result == 1 else '')
    team = RetryTeam(qa=False, check=command, extra_check='test -s a.txt' if result == 125 else None)
    before, attempts = exercise(tmp_path, monkeypatch, team, conflicting_pm=True, retest_error=retest_error)
    snapshot = before.view.current_snapshot
    assert attempts == 3 and not before.view.code_accepted and team.final is None
    assert recovery.pending_model_review(before, snapshot) == []
    if result == 125:
        retest, = (e.payload for e in before.events if e.event_type == 'work.retested')
        grant, = (g for g in before.grants if g.attempt_id == retest['attempt_id'])
        assert grant.allowed_commands == [command, team.extra_check]
        assert grant.revoked_at and grant.reason == 'blocked'
        interrupted, = retest['commands']
        assert interrupted['command'] == command
        assert interrupted['stderr_excerpt'] == retest['error'] == (retest_error or 'OrchestratorError')
    binding = m.ProjectHarnessConfig(default_model='writer', role_bindings={
        'pm': dict(backend='custom_api', model='reviewer')})
    pm = create_orchestrator(tmp_path, llm=team, harness_config=binding,
                             features=FeatureSettings(work_orders_enabled=True))

    def forbidden(*args, **kwargs):
        pytest.fail('read-only model reassignment cannot run commands, invoke developers or write')

    monkeypatch.setattr(team, 'chat_with_tools', forbidden)
    monkeypatch.setattr(pm.workspace, 'run_command', forbidden)
    monkeypatch.setattr(pm.workspace, 'write_file', forbidden)
    with pm.store as store:
        store.set_project_meta('p', harness_config=binding)
        recovery.resume(pm, 'p')
        after = store.get_project_detail('p')
        assert after.grants == before.grants and after.deliverables == before.deliverables
        assert after.view.current_snapshot == snapshot and after.view.code_accepted == (result == 0)
        assert [s.status for s in after.view.latest_review.criteria_statuses] == [
            'verified' if not result else 'failed', 'verified']
        event, = (e for e in after.events if e.event_type == 'work.retested')
        prior, = (d for d in team.final['deliverables'] if d['instance_id'] == 'dev')
        receipt, = prior['self_check_commands']
        assert receipt['attempt_id'] == event.payload['attempt_id'] and receipt['exit_code'] == result
        assert receipt['snapshot_hash'] == prior['result_snapshot'] == snapshot


def test_read_only_pm_retry_rejects_mismatched_retest_receipts_and_leases(tmp_path, monkeypatch):
    team = RetryTeam(qa=False, check='test -f a.txt')
    before, _ = exercise(tmp_path, monkeypatch, team, conflicting_pm=True)
    pm = create_orchestrator(tmp_path, llm=team, harness_config=before.harness_config,
                             features=FeatureSettings(work_orders_enabled=True))
    monkeypatch.setattr(pm.workspace, 'run_command', lambda *a, **kw: pytest.fail('must not rerun'))
    orders, snapshot = before.view.work_orders, before.view.current_snapshot
    original = before.deliverables
    saved, = (e for e in before.events if e.event_type == 'work.retested')
    with pm.store as store:
        def projected(event):
            return pm._candidate_self_checks(orders, original, snapshot, saved_events=[event])

        assert projected(saved)[0].result_snapshot == snapshot != original[0].result_snapshot
        for field, value in [('command', 'echo ok'), ('criteria_ids', ['B']), ('attempt_id', 'other'),
                             ('snapshot_hash', 'stale'), ('sandboxed', False), ('environment', 'prod'),
                             ('verification_eligible', False), ('exit_code', '0')]:
            event = saved.model_copy(deep=True)
            event.payload['commands'][0][field] = value
            assert projected(event) == original
        for field in ('source_attempt', 'order_id', 'attempt_id', 'snapshot'):
            event = saved.model_copy(deep=True)
            event.payload[field] = 'other'
            assert projected(event) == original
        for change in (dict(revoked_at=''), dict(write_scope=['a.txt']), dict(allowed_tools=['read_file']),
                       dict(allowed_commands=['other']), dict(issued_snapshot='stale')):
            grants = [g.model_copy(update=change) if g.attempt_id == saved.payload['attempt_id'] else g
                      for g in before.grants]
            monkeypatch.setattr(store, 'list_grants', lambda pid: grants)
            assert projected(saved) == original


def test_blocking_verification_request_survives_model_conflict_and_restart(tmp_path, monkeypatch):
    team = RetryTeam(qa=True, check='grep -qx save a.txt', handoff=True)
    before, attempts = exercise(tmp_path, monkeypatch, team, conflicting_pm=True)
    assert attempts == 0 and not before.view.code_accepted
    dev, qa = before.view.work_orders
    assert recovery.pending_model_review(before, before.view.current_snapshot) == [qa]
    first, = before.help_exchanges
    binding = m.ProjectHarnessConfig(default_model='writer', role_bindings={
        'qa': dict(backend='custom_api', model='reviewer')})
    pm = create_orchestrator(tmp_path, llm=team, harness_config=binding,
                             features=FeatureSettings(work_orders_enabled=True, qa_enabled=True))
    with pm.store as store:
        store.set_project_meta('p', harness_config=binding)
        recovery.resume(pm, 'p')
        after = store.get_project_detail('p')
        resolved, = after.help_exchanges
        assert resolved.status == 'resolved' and after.view.code_accepted
        assert first.status == 'received' and resolved.request == first.request
        assert first.source_attempt_id == resolved.source_attempt_id == dev.attempt_id
        assert first.target_attempt_id == qa.attempt_id != resolved.target_attempt_id
        assert resolved.evidence_ids and len(after.deliverables) == 2 and not after.answer_orders
        assert all(g.revoked_at for g in after.grants)


@pytest.mark.parametrize('handoff,retry', [(False, 'A'), (True, 'A'), (False, 'B')])
def test_qa_retry_keeps_the_failed_receipt_but_counts_only_matching_success(tmp_path, monkeypatch, handoff, retry):
    team = RetryTeam(qa=True, check='grep -qx save a.txt', handoff=handoff, retry=retry)
    detail, attempts = exercise(tmp_path, monkeypatch, team)
    qa, = (d for d in detail.deliverables if d.role_id == 'qa')
    first, second, _ = qa.self_check_commands
    assert attempts == 2 and first.exit_code == 125 and not first.sandboxed
    assert first.criteria_ids == ['A'] and first.snapshot_hash == second.snapshot_hash == detail.view.current_snapshot
    assert second.sandboxed and second.exit_code == 0 and first.attempt_id == second.attempt_id == qa.attempt_id
    assert detail.view.code_accepted == (retry == 'A')
    a, b = detail.view.latest_review.criteria_statuses
    assert a.status == ('verified' if retry == 'A' else 'failed') and b.status == 'verified'
    assert team.final['evidence'] and team.final['evidence'][0]['commands'][0]['exit_code'] == 125
    if handoff:
        exchange, = detail.help_exchanges
        assert exchange.request.request_id == 'verify-both' and exchange.status == 'resolved'
        grant, = (g for g in detail.grants if g.attempt_id == qa.attempt_id)
        assert grant.allowed_environments == ['isolated'] and not grant.write_scope and grant.revoked_at
        assert 'run_command' in grant.allowed_tools and 'write_file' not in grant.allowed_tools


@pytest.mark.parametrize('result', [0, 1, 125])
def test_pm_receives_the_final_candidate_retest_before_signoff(tmp_path, monkeypatch, result):
    command = 'test -f a.txt' + (' && test ! -f b.txt' if result == 1 else '')
    team = RetryTeam(qa=False, check=command)
    detail, attempts = exercise(tmp_path, monkeypatch, team, retest_error='transient timeout' if result == 125 else None)
    assert attempts == 3
    first, = (d for d in detail.deliverables if d.instance_id == 'dev')
    assert [c.exit_code for c in first.self_check_commands] == [125, 0]
    assert first.result_snapshot != detail.view.current_snapshot
    projected, = (d for d in team.final['deliverables'] if d['instance_id'] == 'dev')
    receipt, = projected['self_check_commands']
    assert receipt['exit_code'] == result
    assert receipt['snapshot_hash'] == projected['result_snapshot'] == detail.view.current_snapshot
    event, = (e for e in detail.events if e.event_type == 'work.retested')
    assert receipt['attempt_id'] == event.payload['attempt_id'] != first.attempt_id
    assert event.payload['source_attempt'] == first.attempt_id and all(g.revoked_at for g in detail.grants)
    assert detail.view.code_accepted == (result == 0)
    assert detail.view.latest_review.criteria_statuses[0].status == ('verified' if not result else 'failed')
