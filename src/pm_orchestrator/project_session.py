"""Resolve stored session paths and plan permissions for both CLI and Web."""

from __future__ import annotations

import os
from pathlib import Path

from pm_orchestrator.interfaces import OrchestratorError
from pm_orchestrator.models import Workflow
from pm_orchestrator.workspace import normalize_relative


class WorkspacePathError(OrchestratorError):
    def __init__(self, message: str, *, forbidden: bool = False):
        super().__init__(message)
        self.forbidden = forbidden


class WorkspacePaths:
    def __init__(self, allowed_roots: list[Path | str] | None = None):
        if allowed_roots is None:
            allowed_roots = [p for p in os.getenv('PM_ALLOWED_WORKSPACE_ROOTS', '').split(os.pathsep) if p]
        self.allowed = [Path(p).expanduser().resolve() for p in allowed_roots]

    def resolve(self, value: str, base: Path, create=False, *, allow_missing=False) -> Path:
        if not value.strip() or any(ord(c) < 32 or 127 <= ord(c) <= 159 for c in value):
            raise WorkspacePathError('工作区路径不能为空或包含控制字符')
        try:
            raw = base / Path(value).expanduser()
            target = raw.resolve()
            for path in (raw, target):
                if {'.git', '.pm-agent'}.intersection(path.parts) or path.parts[1:2] in [('proc',), ('sys',), ('dev',)]:
                    raise WorkspacePathError('不能选择系统或内部目录')
            if self.allowed and not any(target.is_relative_to(root) for root in self.allowed):
                raise WorkspacePathError('工作区路径超出允许范围', forbidden=True)
            if not target.exists():
                if create and target.parent.is_dir():
                    target.mkdir(exist_ok=True)
                elif allow_missing:
                    return target
                else:
                    raise WorkspacePathError('目录不存在，请检查父目录或启用自动新建')
            if not target.is_dir():
                raise WorkspacePathError('工作区路径必须是目录')
            state_path = target / '.pm-agent' / 'state.db'
            if state_path.resolve() != state_path:
                raise WorkspacePathError('工作区状态目录或数据库不能是符号链接', forbidden=True)
            return target
        except (OSError, RuntimeError, ValueError) as exc:
            raise WorkspacePathError('无法访问或创建工作区目录') from exc

    @staticmethod
    def demo(root: Path, pid: str) -> Path:
        try:
            if normalize_relative(pid) != pid or '/' in pid or pid in {'.git', '.pm-agent'}:
                raise ValueError
            path = root / '.pm-agent' / 'demos' / pid
            if path.resolve() != path:
                raise ValueError
        except (OrchestratorError, ValueError, OSError, RuntimeError) as exc:
            raise WorkspacePathError('项目编号必须是安全的单个目录名') from exc
        return path

    def project(self, root: Path, pid: str, meta: dict, *, allow_missing=False) -> Path:
        value = meta.get('workspace_path')
        if meta['mode'] == 'demo':
            if value:
                owner = Path(value).parent.parent.parent
                root = self.resolve(str(owner), root, allow_missing=allow_missing)
                if self.demo(root, pid) != Path(value):
                    raise WorkspacePathError('演示工作区路径无效')
            return self.demo(root, pid)
        target = self.resolve(value or str(root), root, allow_missing=allow_missing)
        # Stored bindings are canonical. A replacement symlink must not redirect a resumed job.
        if value and root / value != target:
            raise WorkspacePathError('已绑定的工作区路径已变更', forbidden=True)
        return target


def requires_plan(meta: dict, flow: Workflow) -> bool:
    # Native CLI projects have neither a Web workspace binding nor a conversation.
    return meta['mode'] == 'live' and (bool(meta.get('workspace_path')) or flow != Workflow())


def approval_scope(meta: dict, flow: Workflow) -> list[str] | None:
    if not requires_plan(meta, flow):
        return None
    if flow.mode != 'execute' or not flow.plan or flow.plan.revision != flow.revision:
        raise OrchestratorError('缺少已确认的执行计划，请在 Web 会话中重新规划并确认')
    return flow.plan.write_scope
