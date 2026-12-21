"""Recoverable pauses, split verification and late replies on the real dispatch loop."""

import pytest

from pm_orchestrator import handoff, models as m, recovery
from pm_orchestrator.cli import DemoRunner
from pm_orchestrator.harness_rpc import HarnessInterrupted, HarnessTimeout, StagedRateLimit
from test_handoff_inbox import ANSWER, QUESTION, batch, coordinator, request


def delivery(order, **kwargs):
    return m.Deliverable(order_id=order.order_id, instance_id=order.instance_id, role_id=order.role_id,
        spec_version=order.spec_version, base_snapshot=order.base_snapshot, result_snapshot=order.base_snapshot,
        summary='submitted', criteria_claimed=order.criteria_ids, **kwargs)


def use_runner(pm, execute):
    pm.runner.close()
    pm.runner = DemoRunner('contract', pm.workspace, pm.policy)
    pm.runner.run_member_execution = execute


@pytest.mark.parametrize('failure', ['approve', 'reject', 'timeout', 'interrupted', 'rate_limit'])
@pytest.mark.parametrize('blocking,late', [(True, False), (False, False), (True, True)])
def test_provider_pause_retains_inbox_for_the_authorized_retry(tmp_path, failure, blocking, late):
    pm, spec = batch(tmp_path, ('target', 'source') if late else ('source', 'target'))
    history = []
    first = True
    approval = failure in {'approve', 'reject'}

    def run(*, spec, work_order, role, approvals=None, approval_requests=None, **kwargs):
        nonlocal first
        order = work_order
        history.append((order.instance_id, order.attempt_id, list(order.rework_feedback)))
        if order.instance_id == 'source':
            if ANSWER in str(order.rework_feedback):
                return delivery(order), []
            return delivery(order, help_requests=[request(order.model_dump(), blocking=blocking)]), []
        receipts = []
        if approval:
            # Exercise the real policy decision. No command is launched or sent to an external service.
            operation = 'printenv TEST_ONLY'
            pm.policy.check_operation(project_id='p', work_order=order, role=role, tool_name='run_command',
                operation=operation, target_environment='isolated', artifact_version=order.base_snapshot,
                approvals=approvals, approval_requests=approval_requests)
            receipts.append(m.CommandExecutionRecord(command=operation, exit_code=0))
        elif first:
            first = False
            raise {'timeout': HarnessTimeout('codex', 'idle', True), 'interrupted': HarnessInterrupted('codex'),
                   'rate_limit': StagedRateLimit()}[failure]
        assert QUESTION in str(order.rework_feedback)
        return delivery(order, self_check_commands=receipts, help_replies=[m.HelpReply(
            request_id='ask', work_order_id=source_id, answer=ANSWER)]), []

    use_runner(pm, run)
    with pm.store as store:
        source_id = next(o.order_id for o in pm._active_orders('p') if o.instance_id == 'source')
        pm._advance(store.get_brief('p'), spec)
        original = store.get_project_detail('p')
        item, = original.help_exchanges
        assert item.status == ('routed' if late else 'received') and not item.answer
        assert not any(e.event_type == 'help.unresolved' for e in original.events)
        assert original.view.status == ('waiting_approval' if approval else 'blocked')
        if not approval:
            resume = recovery.resume_orders(original, original.view.current_snapshot)
            assert {o.instance_id for o in resume} == ({'source', 'target'} if blocking else {'target'})
    pm = coordinator(tmp_path)
    use_runner(pm, run)
    with pm.store as store:
        if approval:
            pending, = original.view.pending_approvals
            pm.approve_and_resume('p', pending.approval_id, approved=failure == 'approve', approver='test-owner')
        else:
            recovery.resume(pm, 'p')
        current = store.get_project_detail('p')
        final, = current.help_exchanges
        assert all(g.revoked_at for g in current.grants)
        if failure == 'reject':
            assert final.status == 'blocked' and final.reason and not final.answer
            assert len(history) == 2
            return
        assert final.status == ('resolved' if blocking else 'replied') and final.answer == ANSWER
        assert final.target_attempt_id and final.target_attempt_id != item.target_attempt_id
        assert sum(actor == 'target' for actor, _, _ in history) == 2
        assert sum(ANSWER in str(feedback) for _, _, feedback in history) == int(blocking)
        assert len([e for e in current.events if e.event_type == 'help.replied']) == 1


def verification_question(source, target='qa'):
    return request(source.model_dump(), target=target).model_copy(update={'needed_capability': 'independent_verification'})


@pytest.mark.parametrize('security_passed', [True, False])
def test_qa_reply_covers_its_own_items_and_pm_still_requires_security(tmp_path, security_passed):
    pm, spec = batch(tmp_path, ('source',))
    source, = pm._active_orders('p')
    source.criteria_ids.append('security-check')
    pm.store.save_work_order(source)
    spec.acceptance_criteria.append(m.AcceptanceCriterion(id='security-check', description='access', verifiable_by='security'))
    for role in ('qa', 'security'):
        pm._order(spec, m.RoleAssignment(instance_id=role, role_id=role, rationale='verify'), 'check',
                  list(source.criteria_ids), m.Phase.VERIFICATION, [source.order_id], read_only=True)

    def run(*, work_order, **kwargs):
        order = work_order
        if order.instance_id == 'source':
            return delivery(order, help_requests=[verification_question(order)]), []
        cid = 'AC' if order.role_id == 'qa' else 'security-check'
        check = m.VerificationEvidence(project_id='p', evidence_id=cid, role_id=order.role_id,
            produced_by=order.instance_id, snapshot_hash=order.base_snapshot, artifact_version=order.base_snapshot,
            criteria_ids=[cid], passed=cid == 'AC' or security_passed, check_kind='static_inspection', summary='confirmed')
        return delivery(order), [check]

    use_runner(pm, run)
    with pm.store as store:
        pm._advance(store.get_brief('p'), spec)
        detail = store.get_project_detail('p')
        item, = detail.help_exchanges
        assert item.status == 'resolved' and item.evidence_ids == ['AC'] and not detail.answer_orders
        assert detail.view.code_accepted == security_passed
        qa, security = detail.view.latest_review.criteria_statuses
        assert qa.status == 'verified' and security.status == ('verified' if security_passed else 'failed')


def test_late_verification_never_dispatches_an_answer_without_evidence_rights(tmp_path):
    pm, spec = batch(tmp_path, ('source',))
    with pm.store as store:
        source, = pm._active_orders('p')
        qa = pm._order(spec, m.RoleAssignment(instance_id='qa', role_id='qa', rationale='verify',
            write_scope=['tests/**']), 'test', ['AC'], m.Phase.VERIFICATION, [source.order_id])
        source.status = qa.status = m.WorkOrderStatus.AWAITING_REVIEW
        store.save_work_order(source)
        store.save_work_order(qa)
        pm._support(spec, source, 'qa', QUESTION, review=False, blocking=True, request=verification_question(source))
        assert handoff.pending(pm, spec, pm._active_orders('p')) == (set(), None)
        item, = store.list_help_exchanges('p')
        assert item.status == 'blocked' and '重新安排验证' in item.reason
        assert not store.get_project_detail('p').answer_orders and not item.answer_order_id
        assert handoff.unanswered(store, [source, qa]) == ['ask']
    pm.runner.close()


def test_explicit_answer_is_kept_when_provider_also_requests_downstream_verification(tmp_path):
    pm, spec = batch(tmp_path)
    with pm.store as store:
        source, target = pm._active_orders('p')
        pm._support(spec, source, target.instance_id, QUESTION, review=False, blocking=True,
                    request=request(source.model_dump()))
        target.attempt_id = 'current'
        handoff.receive(pm, target)
        reply = m.HelpReply(request_id='ask', work_order_id=source.order_id, answer=ANSWER)
        handoff.complete(pm, spec, target, delivery(target, help_replies=[reply],
                         help_requests=[verification_question(target)]), [])
        item, = store.list_help_exchanges('p')
        assert item.status == 'replied' and item.answer == ANSWER
        assert not store.get_project_detail('p').answer_orders
    pm.runner.close()
