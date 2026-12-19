"""Reversible feature toggles for optional roles and work-order execution."""

from __future__ import annotations

import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Lock

from pydantic import ConfigDict, ValidationError

from pm_orchestrator.interfaces import OrchestratorError
from pm_orchestrator.models import ProjectEvent, StrictModel
from pm_orchestrator.workspace import _linked


_TRUTHY = {"1", "true", "yes", "on"}
_FALSY = {"0", "false", "no", "off"}


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    lowered = raw.strip().lower()
    if lowered in _TRUTHY:
        return True
    if lowered in _FALSY:
        return False
    return default


class FeatureSettings(StrictModel):
    """Runtime toggles for soft-disabled roles and the work-order workflow."""

    model_config = ConfigDict(frozen=True, strict=True)
    devops_enabled: bool = False
    qa_enabled: bool = False
    security_enabled: bool = False
    docs_enabled: bool = False
    work_orders_enabled: bool = False

    @classmethod
    def full(cls) -> "FeatureSettings":
        return cls(
            devops_enabled=True,
            qa_enabled=True,
            security_enabled=True,
            docs_enabled=True,
            work_orders_enabled=True,
        )

    @classmethod
    def from_env(cls) -> "FeatureSettings":
        preset = os.getenv("PM_FEATURES_PRESET", "").strip().lower()
        base = cls.full() if preset == "full" else cls()
        return cls(
            devops_enabled=_env_bool("PM_ENABLE_DEVOPS", base.devops_enabled),
            qa_enabled=_env_bool("PM_ENABLE_QA", base.qa_enabled),
            security_enabled=_env_bool("PM_ENABLE_SECURITY", base.security_enabled),
            docs_enabled=_env_bool("PM_ENABLE_DOCS", base.docs_enabled),
            work_orders_enabled=_env_bool("PM_ENABLE_WORK_ORDERS", base.work_orders_enabled),
        )

    @property
    def disabled_roles(self) -> frozenset[str]:
        disabled = set()
        if not self.devops_enabled:
            disabled.add("devops")
        if not self.qa_enabled:
            disabled.add("qa")
        if not self.security_enabled:
            disabled.add("security")
        if not self.docs_enabled:
            disabled.add("docs")
        return frozenset(disabled)

    @property
    def lightweight_execution(self) -> bool:
        return not self.work_orders_enabled

    def matches_execution_mode(self, events: list[ProjectEvent]) -> bool:
        """A confirmed batch must retain its original acceptance and rework rules."""
        confirmed = next((e for e in reversed(events) if e.event_type == "plan.confirmed"), None)
        # Confirmations predating lightweight mode always used full work orders.
        return confirmed is None or confirmed.payload.get("lightweight", False) is self.lightweight_execution


class FeatureController:
    """Persists feature settings in <root>/.pm-agent/features.json."""

    def __init__(self, root: Path | None = None, initial: FeatureSettings | None = None):
        self._path = Path(root) / ".pm-agent" / "features.json" if root is not None else None
        self._lock = Lock()
        self._settings = initial if initial is not None else FeatureSettings.from_env()
        if self._path and initial is None:
            self._validate_path()
            if self._path.exists():
                try:
                    self._settings = FeatureSettings.model_validate_json(self._path.read_bytes())
                except (OSError, ValidationError) as exc:
                    raise OrchestratorError("无效的模块开关配置") from exc

    def _validate_path(self) -> None:
        path = self._path
        if _linked(path.parent) or _linked(path) or (
                path.exists() and (not path.is_file() or path.stat().st_nlink != 1)):
            raise OrchestratorError("模块开关配置必须是本地普通文件")

    @property
    def settings(self) -> FeatureSettings:
        with self._lock:
            return self._settings

    def update(self, settings: FeatureSettings) -> FeatureSettings:
        settings = FeatureSettings.model_validate(settings)
        with self._lock:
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
            return self._settings
