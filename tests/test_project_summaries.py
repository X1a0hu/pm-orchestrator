"""The sidebar and SSE use the same states as a full detail read."""

from collections import Counter

from fastapi.testclient import TestClient

from pm_orchestrator import models as m, server
from pm_orchestrator.state import StateStore


def test_sidebar_reads_in_batches_and_respects_session_filters(tmp_path):
    with StateStore(tmp_path / 'state.db') as store:
        for i in range(100):
            store.create_project(str(i), 'test', 'snapshot')
        store.change_session('3', 'archive', created_at=store.get_project_meta('3')['created_at'])
        store.change_session('4', 'trash', created_at=store.get_project_meta('4')['created_at'])
        store.update_project_status('2', status='chat')
        store.save_workflow('2', m.Workflow(consultants=['qa', 'docs', 'qa']))
        for include_inactive in (False, True):
            sql = []
            store._db.set_trace_callback(sql.append)
            rows = store.list_projects(include_inactive=include_inactive)
            store._db.set_trace_callback(None)
            assert len(rows) == (100 if include_inactive else 98)
            assert sum(q.strip().upper().startswith('SELECT') for q in sql) <= 2
            assert rows[0].project_id == '2' and rows[0].active_roles == ['qa', 'docs']


def test_summary_and_stream_match_detail_with_history_and_pending_approval(tmp_path):
    with TestClient(server.create_app(tmp_path)) as client:
        for scenario in ('contract', 'devops'):
            client.post('/api/projects', json=dict(project_id=scenario, mode='demo', demo_scenario=scenario,
                                                   sync=True)).raise_for_status()
    with StateStore(tmp_path / '.pm-agent' / 'state.db') as store:
        store.update_project_status('contract', status='blocked')
        summaries = store.list_projects()
        assert len(summaries) == 2
        for summary in summaries:
            pid = summary.project_id
            detail = store.get_project_detail(pid)
            view = detail.view
            assert summary.current_spec_version == view.current_spec_version
            assert summary.pending_approval_count == len(view.pending_approvals) == (1 if pid == 'devops' else 0)
            assert summary.work_order_counts == Counter(o.status for o in view.work_orders)
            roles = [a.role_id for a in detail.brief.selected_members] + [o.role_id for o in view.work_orders]
            assert summary.active_roles == list(dict.fromkeys(roles))
            last = detail.events[-1]
            batch, status, step = store.read_event_batch(pid, last.seq - 1)
            assert batch == [last] and status == view.status
            assert step == summary.current_step == detail.current_step
            assert detail.spec_reviews == {str(s.version): store.list_spec_reviews(pid, s.version) for s in detail.specs}
