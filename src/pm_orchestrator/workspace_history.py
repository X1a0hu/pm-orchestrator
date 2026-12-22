"""Web navigation preferences belong to the launch directory, not to each project."""

from __future__ import annotations

import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from pydantic import Field

from pm_orchestrator.models import StrictModel
from pm_orchestrator.project_session import WorkspacePathError, WorkspacePaths
from pm_orchestrator.workspace import _linked


_LIMIT = 10
_MAX_BYTES = 256 * 1024


class WorkspaceSelection(StrictModel):
    default_workspace: str
    workspace: str
    recent_workspaces: list[str] = Field(max_length=_LIMIT)
    # Unlike the path picker, this only tracks workspaces opened in the Web UI.
    workspaces: list[str] = Field(default_factory=list)


def _file(root: Path) -> Path:
    path = root / '.pm-agent' / 'workspaces.json'
    if _linked(path.parent) or _linked(path) or (
            path.exists() and (not path.is_file() or path.stat().st_nlink != 1)):
        raise OSError('工作区偏好必须是本地普通文件')
    return path


def recent_with(target: Path, recent: list[str]) -> list[str]:
    return list(dict.fromkeys([str(target), *recent]))[:_LIMIT]


def save_selection(root: Path, active: Path, recent: list[str], workspaces: list[str]) -> None:
    saved = WorkspaceSelection(default_workspace=str(root), workspace=str(active), recent_workspaces=recent,
                               workspaces=workspaces)
    content = saved.model_dump_json().encode()
    if len(content) > _MAX_BYTES:
        raise ValueError('工作区偏好文件过大')
    path = _file(root)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, delete_on_close=False) as tmp:
        tmp.write(content)
        tmp.flush()
        os.fsync(tmp.fileno())
        tmp.close()
        os.replace(tmp.name, path)


def load_selection(root: Path) -> WorkspaceSelection:
    path = _file(root)
    if not path.exists():
        return WorkspaceSelection(default_workspace=str(root), workspace=str(root), recent_workspaces=[str(root)])
    with path.open('rb') as file:
        content = file.read(_MAX_BYTES + 1)
    if len(content) > _MAX_BYTES:
        raise ValueError('工作区偏好文件过大')
    saved = WorkspaceSelection.model_validate_json(content)
    if saved.default_workspace != str(root):
        raise WorkspacePathError('启动工作区已变化')
    return saved


def resolve_saved(value: str, paths: WorkspacePaths) -> Path:
    # A directory replaced by a link must not silently select its new target.
    path = Path(value)
    if not path.is_absolute() or str(paths.resolve(value, path)) != value:
        raise WorkspacePathError('记录的工作区路径已变化')
    return path


def valid_paths(values: list[str], paths: WorkspacePaths) -> list[Path]:
    valid = []
    for value in dict.fromkeys(values):
        try:
            valid.append(resolve_saved(value, paths))
        except WorkspacePathError:
            continue
    return valid
