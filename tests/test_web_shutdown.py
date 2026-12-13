"""An idle project dashboard must not keep the Web process alive on shutdown."""

import socket
import threading
import time

import httpx
import uvicorn

from pm_orchestrator.cli import main
from pm_orchestrator.state import StateStore


def test_serve_stops_with_an_open_event_stream(tmp_path, monkeypatch):
    monkeypatch.delenv("PM_AUTH_TOKEN", raising=False)
    with StateStore(tmp_path / ".pm-agent" / "state.db") as store:
        store.create_project("idle", "Offline check", "", mode="demo", workspace_path=str(tmp_path))

    def run(app, **options):
        config = uvicorn.Config(app, **options, log_config=None)
        assert config.timeout_graceful_shutdown == 5
        # Exercise real HTTP shutdown without making the test spend five seconds draining.
        config.timeout_graceful_shutdown = 0.2
        server = uvicorn.Server(config)
        with socket.socket() as sock:
            sock.bind((config.host, config.port))
            url = f"http://127.0.0.1:{sock.getsockname()[1]}/api/projects/idle/events/stream"
            thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
            thread.start()
            try:
                deadline = time.monotonic() + 5
                while not server.started and time.monotonic() < deadline:
                    time.sleep(0.01)
                assert server.started
                with httpx.stream("GET", url, trust_env=False) as stream:
                    stream.raise_for_status()
                    assert next(stream.iter_lines()) == "event: project_state"
                    server.should_exit = True
                    thread.join(3)
                    assert not thread.is_alive()
            finally:
                server.should_exit = True
                thread.join(3)

    monkeypatch.setattr(uvicorn, "run", run)
    assert main(["serve", "--port", "0", "--workspace", str(tmp_path)]) == 0
