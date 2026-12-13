"""Admission control shared by all workspaces in one server process."""

from __future__ import annotations

import os
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Condition
from time import monotonic
from typing import Annotated

from pydantic import ConfigDict, Field, ValidationError

from pm_orchestrator.cancellation import checkpoint
from pm_orchestrator.interfaces import OrchestratorError
from pm_orchestrator.models import HarnessBackend, StrictModel
from pm_orchestrator.workspace import _linked


Limit = Annotated[int, Field(ge=1, le=32)]


class ConcurrencySettings(StrictModel):
    model_config = ConfigDict(frozen=True, strict=True)
    global_limit: Limit = 8
    codex: Limit = 6
    antigravity: Limit = 2
    custom_api: Limit = 4
    adaptive: bool = True


@dataclass(eq=False)
class _Request:
    backend: str
    chat: bool
    pm_backend: str | None


def _counts(requests):
    return dict(total=len(requests), chat=sum(r.chat for r in requests),
                **{b.value: sum(r.backend == b for r in requests) for b in HarnessBackend})


class _Pressure:
    """Sample Linux counters on demand, without a background monitoring thread."""

    def __init__(self):
        self.next_probe = 0.
        self.previous = None
        self.hot = False
        self.reason = None

    def sample(self, now):
        if now < self.next_probe:
            return self.reason
        self.next_probe = now + 2
        try:
            with Path("/proc/stat").open() as stream:
                ticks = list(map(int, stream.readline().split()[1:9]))
            total, idle = sum(ticks), ticks[3] + ticks[4]
            mem = {name: int(value) for name, value, *_ in
                   (line.split() for line in Path("/proc/meminfo").read_text().splitlines())
                   if name in {"MemTotal:", "MemAvailable:"}}
            low = mem["MemAvailable:"] < mem["MemTotal:"] * 0.05
        except (OSError, ValueError, KeyError, IndexError):
            self.reason = None
            return None
        busy = False
        if self.previous:
            duration = total - self.previous[0]
            busy = duration > 0 and idle - self.previous[1] < duration * 0.05
        # Require two high CPU samples to ignore short bursts, but react to low RAM immediately.
        self.reason = "memory" if low else "cpu" if busy and self.hot else None
        self.previous, self.hot = (total, idle), busy
        return self.reason


class ConcurrencyController:
    def __init__(self, root: Path | None = None):
        self._path = Path(root) / ".pm-agent" / "concurrency.json" if root is not None else None
        self._condition = Condition()
        self._waiting: list[_Request] = []
        self._active: set[_Request] = set()
        self._recovery: dict[str, tuple[int, float]] = {}
        self._pressure = _Pressure()
        self._settings = ConcurrencySettings()
        if self._path:
            self._validate_path()
            if self._path.exists():
                try:
                    self._settings = ConcurrencySettings.model_validate_json(self._path.read_bytes())
                except (OSError, ValidationError) as exc:
                    raise OrchestratorError("无效的并发设置") from exc

    def _validate_path(self):
        path = self._path
        if _linked(path.parent) or _linked(path) or (
                path.exists() and (not path.is_file() or path.stat().st_nlink != 1)):
            raise OrchestratorError("并发设置必须是本地普通文件")

    @property
    def settings(self) -> ConcurrencySettings:
        with self._condition:
            return self._settings

    def update(self, settings: ConcurrencySettings) -> None:
        settings = ConcurrencySettings.model_validate(settings)
        with self._condition:
            if self._path:
                self._validate_path()
                self._path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                with NamedTemporaryFile(dir=self._path.parent, delete_on_close=False) as tmp:
                    tmp.write(settings.model_dump_json().encode())
                    tmp.flush()
                    os.fsync(tmp.fileno())
                    tmp.close()
                    os.replace(tmp.name, self._path)
            self._settings = settings
            if not settings.adaptive:
                self._recovery.clear()
            self._condition.notify_all()

    def _limit(self, backend: str, now: float) -> int:
        configured = getattr(self._settings, backend)
        if backend not in self._recovery:
            return configured
        reduced, last_cut = self._recovery[backend]
        until = last_cut + 60
        if now >= until:
            reduced += 1 + int((now - until) // 30)
        if reduced >= configured:
            del self._recovery[backend]
            return configured
        return reduced

    def rate_limited(self, backend: str) -> None:
        backend = HarnessBackend(backend).value
        with self._condition:
            if self._settings.adaptive:
                now = monotonic()
                current = self._limit(backend, now)
                # Treat a burst of simultaneous 429s as one congestion signal.
                if backend in self._recovery and now - self._recovery[backend][1] < 5:
                    return
                self._recovery[backend] = (max(1, current // 2), now)
                self._condition.notify_all()

    def _capacity(self, request: _Request, now: float) -> int:
        if not request.chat and self._settings.adaptive and self._pressure.sample(now):
            return 0
        total = self._settings.global_limit
        limit = self._limit(request.backend, now)
        same = [r for r in self._active if r.backend == request.backend]
        # A running chat occupies its reservation. A limit of one stays usable
        # for work, with chat first in the queue when that slot is released.
        if not request.chat:
            if total > 1 and not any(r.chat for r in self._active):
                total -= 1
            if limit > 1 and request.backend == request.pm_backend and not any(r.chat for r in same):
                limit -= 1
        return max(0, min(total - len(self._active), limit - len(same)))

    def available(self, backend: str, *, pm_backend: str | None = None) -> int:
        """Advisory headroom for staging. Only slot() actually reserves it."""
        request = _Request(HarnessBackend(backend).value, False, pm_backend)
        with self._condition:
            return self._capacity(request, monotonic())

    @contextmanager
    def slot(self, backend: str, *, chat: bool = False, pm_backend: str | None = None):
        request = _Request(HarnessBackend(backend).value, chat, pm_backend)
        with self._condition:
            self._waiting.append(request)
            try:
                while True:
                    checkpoint()
                    now = monotonic()
                    # FIFO within each lane. A saturated engine must not stall unrelated backends.
                    first = next((r for lane in (True, False) for r in self._waiting
                                  if r.chat == lane and self._capacity(r, now)), None)
                    if first is request:
                        self._active.add(request)
                        break
                    self._condition.wait(timeout=.25)
            finally:
                self._waiting.remove(request)
                self._condition.notify_all()
        try:
            yield
        finally:
            with self._condition:
                self._active.remove(request)
                self._condition.notify_all()

    def status(self) -> dict:
        with self._condition:
            now = monotonic()
            return dict(settings=self._settings.model_dump(), active=_counts(self._active), waiting=_counts(self._waiting),
                        effective=dict(global_limit=self._settings.global_limit,
                                       **{b.value: self._limit(b.value, now) for b in HarnessBackend}),
                        pressure=self._pressure.sample(now) if self._settings.adaptive else None,
                        reserved_chat=int(self._settings.global_limit > 1))
