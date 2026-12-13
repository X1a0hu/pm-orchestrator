"""Admission limits, priority and adaptive recovery without any external agents."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from threading import Event
from time import monotonic, sleep

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from pm_orchestrator import concurrency as c
from pm_orchestrator.cancellation import Stopped, stop_signal
from pm_orchestrator.interfaces import OrchestratorError
from pm_orchestrator.server import create_app


def wait_for_queue(controller, n):
    end = monotonic() + 3
    while controller.status()["waiting"]["total"] != n:
        assert monotonic() < end
        sleep(.01)


def test_concurrency_validation_and_persistence(tmp_path, monkeypatch):
    controller = c.ConcurrencyController(tmp_path)
    assert controller.settings.model_dump() == dict(global_limit=8, codex=6, antigravity=2, custom_api=4, adaptive=True)
    for invalid in [dict(global_limit=33), dict(codex=0), dict(adaptive=1), dict(antigravity=True),
                    dict(custom_api="2"), dict(unknown=1)]:
        with pytest.raises(ValidationError):
            c.ConcurrencySettings(**invalid)
    controller.update(c.ConcurrencySettings(codex=2))
    assert c.ConcurrencyController(tmp_path).settings.codex == 2
    config = tmp_path / ".pm-agent/concurrency.json"
    assert config.stat().st_mode & 0o777 == 0o600
    monkeypatch.setattr(c.os, "replace", lambda *_: pytest.fail("unexpected write"))
    config.unlink()
    config.symlink_to(tmp_path / "other")
    with pytest.raises(OrchestratorError):
        controller.update(c.ConcurrencySettings())
    assert controller.settings.codex == 2
    with pytest.raises(OrchestratorError):
        c.ConcurrencyController(tmp_path)


def test_api_auth_validation_restart_and_atomic_failure(tmp_path, monkeypatch):
    path = "/api/concurrency"
    token = "test-only-token"
    headers = {"Authorization": f"Bearer {token}"}
    settings = dict(global_limit=12, codex=7, antigravity=3, custom_api=5, adaptive=False)
    with TestClient(create_app(tmp_path, auth_token=token)) as client:
        assert client.get(path).status_code == 401
        assert client.put(path, json=settings).status_code == 401
        client.headers.update(headers)
        assert client.get(path).json()["settings"]["global_limit"] == 8
        assert client.put(path, json=settings | {"codex": 99}).status_code == 422
        response = client.put(path, json=settings)
        assert response.status_code == 200
        assert response.json()["settings"] == settings
        assert response.json()["status"]["effective"]["codex"] == 7
        assert token not in response.text

        def deny_replace(*_):
            raise PermissionError

        with monkeypatch.context() as patch:
            patch.setattr(c.os, "replace", deny_replace)
            assert client.put(path, json=settings | {"codex": 3}).status_code == 500
        assert client.get(path).json()["settings"] == settings
    with TestClient(create_app(tmp_path, auth_token=token)) as client:
        assert client.get(path, headers=headers).json()["settings"] == settings


def test_pm_reservation_and_downward_update_preserve_running_work():
    controller = c.ConcurrencyController()
    controller.update(c.ConcurrencySettings(adaptive=False))
    with ExitStack() as stack:
        for _ in range(5):
            stack.enter_context(controller.slot("codex", pm_backend="codex"))
        assert controller.available("codex", pm_backend="codex") == 0
        assert controller.available("antigravity", pm_backend="codex") == 2
        for _ in range(2):
            stack.enter_context(controller.slot("antigravity", pm_backend="codex"))
        assert controller.available("custom_api") == 0
        stack.enter_context(controller.slot("codex", chat=True))
        assert controller.status()["active"] == dict(total=8, codex=6, antigravity=2, custom_api=0, chat=1)
        controller.update(c.ConcurrencySettings(global_limit=1, adaptive=False))
        assert controller.status()["active"]["total"] == 8 and not controller.available("codex")
    assert controller.available("codex", pm_backend="codex") == 1
    assert controller.status()["reserved_chat"] == 0


def test_queued_chat_precedes_worker_at_minimum_limit():
    controller = c.ConcurrencyController()
    controller.update(c.ConcurrencySettings(global_limit=1, codex=1, adaptive=False))
    admitted = []

    def enter(chat):
        with controller.slot("codex", chat=chat, pm_backend="codex"):
            admitted.append(chat)

    with ThreadPoolExecutor(2) as pool:
        with controller.slot("codex", pm_backend="codex"):
            worker = pool.submit(enter, False)
            wait_for_queue(controller, 1)
            chat = pool.submit(enter, True)
            wait_for_queue(controller, 2)
        chat.result(3)
        worker.result(3)
    assert admitted == [True, False]


def test_waiting_is_cancellable_and_does_not_block_another_engine():
    controller = c.ConcurrencyController()
    controller.update(c.ConcurrencySettings(codex=1, adaptive=False))
    cancel = Event()

    def cancelled():
        token = stop_signal.set(cancel)
        try:
            with controller.slot("codex"):
                pytest.fail("unexpected admission")
        finally:
            stop_signal.reset(token)

    with ThreadPoolExecutor(1) as pool, controller.slot("codex"):
        task = pool.submit(cancelled)
        wait_for_queue(controller, 1)
        with controller.slot("custom_api"):
            assert controller.status()["active"]["total"] == 2
        cancel.set()
        with pytest.raises(Stopped):
            task.result(3)
        assert controller.status()["waiting"]["total"] == 0
    assert controller.status()["active"]["total"] == 0


def test_throttling_is_per_engine_with_gradual_recovery(monkeypatch):
    controller = c.ConcurrencyController()
    now = 10
    monkeypatch.setattr(c, "monotonic", lambda: now)
    controller.rate_limited("codex")
    controller.rate_limited("codex")
    assert controller.status()["effective"] == dict(global_limit=8, codex=3, antigravity=2, custom_api=4)
    now += 60
    assert controller.status()["effective"]["codex"] == 4
    now += 60
    assert controller.status()["effective"]["codex"] == 6
    controller.rate_limited("codex")
    controller.update(c.ConcurrencySettings(adaptive=False))
    controller.rate_limited("codex")
    assert controller.status()["effective"]["codex"] == 6


def test_resource_pressure_holds_only_new_work_and_can_be_disabled(monkeypatch):
    controller = c.ConcurrencyController()
    monkeypatch.setattr(controller._pressure, "sample", lambda _: "cpu")
    with ThreadPoolExecutor(1) as pool:
        def run():
            with controller.slot("codex"):
                return "ok"
        task = pool.submit(run)
        try:
            wait_for_queue(controller, 1)
            with controller.slot("codex", chat=True):
                assert controller.status()["pressure"] == "cpu"
                assert not controller.available("custom_api")
                assert not task.done()
        finally:
            controller.update(c.ConcurrencySettings(adaptive=False))
        assert task.result(3) == "ok"
