"""Plugin registry for loading and validating RoleManifest YAML definitions."""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path

import yaml

from pm_orchestrator.interfaces import OrchestratorError
from pm_orchestrator.models import RoleManifest

BUILTIN_ROLES_DIR = Path(__file__).resolve().parent / "roles"


class RoleRegistry:
    """Loads built-in and custom YAML role plugins with strict schema validation."""

    def __init__(self, roles: dict[str, RoleManifest] | None = None,
                 disabled_roles: Iterable[str] = ()) -> None:
        self._roles: dict[str, RoleManifest] = dict(roles or {})
        self._disabled: frozenset[str] = frozenset(r for r in disabled_roles if r != "pm")

    @classmethod
    def load_default(cls, extra_dirs: list[Path] | None = None, *,
                     disabled_roles: Iterable[str] = ()) -> "RoleRegistry":
        registry = cls(disabled_roles=disabled_roles)
        registry.load_directory(BUILTIN_ROLES_DIR)
        for directory in extra_dirs or []:
            if directory.exists():
                registry.load_directory(directory)
        return registry

    def load_directory(self, directory: Path) -> None:
        if not directory.is_dir():
            raise OrchestratorError(f"Role directory does not exist: {directory}")
        for yaml_file in sorted(directory.glob("*.yaml")):
            manifest = self.load_manifest_file(yaml_file)
            self._roles[manifest.id] = manifest

    @staticmethod
    def load_manifest_file(path: Path) -> RoleManifest:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise OrchestratorError(f"Invalid role manifest YAML in {path}: expected mapping")
        return RoleManifest.model_validate(raw)

    def register(self, manifest: RoleManifest) -> None:
        self._roles[manifest.id] = manifest

    @property
    def disabled_roles(self) -> frozenset[str]:
        return self._disabled

    def get(self, role_id: str, *, include_disabled: bool = False) -> RoleManifest:
        if not include_disabled and role_id in self._disabled:
            raise OrchestratorError(f"Role '{role_id}' is disabled in RoleRegistry.")
        if role_id not in self._roles:
            raise OrchestratorError(f"Role '{role_id}' is not installed in RoleRegistry.")
        return self._roles[role_id]

    def has(self, role_id: str, *, include_disabled: bool = False) -> bool:
        if not include_disabled and role_id in self._disabled:
            return False
        return role_id in self._roles

    def list_roles(self, include_pm: bool = True, *, include_disabled: bool = False) -> list[RoleManifest]:
        roles = list(self._roles.values())
        if not include_pm:
            roles = [r for r in roles if r.id != "pm"]
        if not include_disabled and self._disabled:
            roles = [r for r in roles if r.id not in self._disabled]
        return sorted(roles, key=lambda r: r.id)
