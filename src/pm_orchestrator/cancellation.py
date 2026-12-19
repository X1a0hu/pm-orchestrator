"""Cooperative cancellation shared by one project job and its consultants."""

from contextvars import ContextVar
from threading import Event


class Stopped(Exception):
    pass


class StagedExecutionStopped(Stopped):
    """The isolated worker stopped before promotion or any host-side operations."""


stop_signal: ContextVar[Event | None] = ContextVar("project_stop", default=None)


def checkpoint() -> None:
    signal = stop_signal.get()
    if signal and signal.is_set():
        raise Stopped()
