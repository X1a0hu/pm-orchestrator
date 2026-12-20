"""The chat cursor is independent of lifecycle events and resumes after disconnects."""
import json
from pathlib import Path
import socket
import threading
import time

import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient

from pm_orchestrator import models as m, server
from pm_orchestrator.harness_rpc import command_activity
from pm_orchestrator.state import StateStore


def message(seq):
    return m.ConversationMessage(message_id=f'msg{seq}', project_id='p', actor='pm', role='pm',
                                 kind='chat', content=f'第 {seq} 条\n**消息**')


def seed(root: Path):
    with StateStore(root / '.pm-agent/state.db') as store:
        store.create_project('p', 'Hello', '')
        for i in (1, 2):
            store.save_message(message(i))
            store.append_event(m.ProjectEvent(project_id='p', actor='pm', event_type='work.started'))


def frames(lines):
    frame = {}
    for line in lines:
        if not line:
            if frame:
                yield frame
                frame = {}
        elif not line.startswith(':'):
            key, _, value = line.partition(': ')
            frame[key] = value


def test_dual_cursor_replay_and_legacy_clients(tmp_path):
    seed(tmp_path)
    url = '/api/projects/p/events/stream?once=true'
    with TestClient(server.create_app(tmp_path, auth_token='test')) as client:
        assert client.get(url + '&after_message_seq=0').status_code == 401
        client.headers['X-PM-Token'] = 'test'
        assert 'project_message' not in client.get(url).text
        response = client.get(url + '&after_message_seq=1&after_seq=1')
        assert 'content-encoding' not in response.headers
        first, second, last = frames(response.text.splitlines())
        assert first['event'] == 'project_message' and first['id'] == '1.2'
        assert json.loads(first['data'])['message']['content'] == message(2).content
        assert json.loads(first['data'])['seq'] == 2
        assert second['event'] == 'project_event' and second['id'] == '2.2'
        assert last['event'] == 'project_state'
        for cursor, expected in [('1.2', ['project_event']), ('2.1', ['project_message']), ('2.2', [])]:
            result = client.get(url + '&after_message_seq=0', headers={'Last-Event-ID': cursor})
            assert [f['event'] for f in frames(result.text.splitlines())] == [*expected, 'project_state']
        assert client.get(url + '&after_message_seq=-1').status_code == 422


def test_message_without_event_wakes_open_feed(tmp_path, monkeypatch):
    seed(tmp_path)
    stores = []
    class Capture(StateStore):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            stores.append(self)
    monkeypatch.setattr(server, 'StateStore', Capture)
    monkeypatch.setattr(server, 'HEARTBEAT_SECONDS', 60)
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        app = uvicorn.Server(uvicorn.Config(server.create_app(tmp_path, auth_token='test'), log_level='error'))
        thread = threading.Thread(target=app.run, kwargs={'sockets': [sock]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 5
            while not app.started and time.monotonic() < deadline:
                time.sleep(.01)
            assert app.started
            url = f'http://127.0.0.1:{sock.getsockname()[1]}/api/projects/p/events/stream?after_seq=2&after_message_seq=2'
            with httpx.stream('GET', url, headers={'X-PM-Token': 'test'}, timeout=3, trust_env=False) as stream:
                incoming = frames(stream.raise_for_status().iter_lines())
                assert next(incoming)['event'] == 'project_state'
                stores[0].save_message(message(3))
                frame = next(incoming)
                assert frame['event'] == 'project_message' and frame['id'] == '2.3'
                assert json.loads(frame['data'])['message']['message_id'] == 'msg3'
        finally:
            app.should_exit = True
            thread.join(6)
            assert not thread.is_alive()


@pytest.mark.parametrize(('item', 'expected'), [
    ({'commandActions': [{'type': 'read', 'path': 'private'}]}, 'read_file'),
    ({'commandActions': [{'type': 'search', 'query': 'private'}]}, 'search_files'),
    ({'command': "/bin/bash -lc '.venv/bin/python -m pytest -q private'"}, 'test_command'),
    ({'command': 'npm run build'}, 'build_command'),
    ({'command': 'echo pytest private'}, 'command_execution'),
    ({'commandActions': [{'type': 'private'}], 'command': None}, 'command_execution'),
])
def test_private_command_classification(item, expected):
    assert command_activity(item) == expected
