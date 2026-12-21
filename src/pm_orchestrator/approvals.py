"""Authenticate decision makers independently of model or browser-supplied labels."""

import getpass
import hashlib
import hmac
import os
import stat
from pathlib import Path

from pydantic import Field, TypeAdapter

from pm_orchestrator.interfaces import PolicyViolationError
from pm_orchestrator.models import ApprovalRequest, StrictModel
from pm_orchestrator.workspace import _linked


class Approver(StrictModel):
    name: str = Field(min_length=1, max_length=96)
    token_sha256: str = Field(pattern=r'^[a-f0-9]{64}$')
    workspaces: list[str] = Field(min_length=1)
    projects: list[str] = Field(min_length=1)
    environments: list[str] = Field(min_length=1)


def configured() -> bool:
    return bool(os.getenv('PM_APPROVERS_FILE', '').strip())


def cli_actor() -> str:
    if os.name == 'posix':
        import pwd
        return pwd.getpwuid(os.geteuid()).pw_name
    return getpass.getuser()


def _read_principals(path: Path, workspace: Path) -> list[Approver]:
    """Read one bounded, administrator-controlled file and validate the opened object."""
    if (not path.is_absolute() or path.resolve() != path or _linked(path) or path.is_relative_to(workspace)):
        raise ValueError
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
    with os.fdopen(os.open(path, flags), 'rb') as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 1_000_000
                or os.name == 'posix' and (info.st_uid not in {0, os.geteuid()} or info.st_mode & 0o022)):
            raise ValueError
        raw = stream.read(1_000_001)
        if len(raw) > 1_000_000:
            raise ValueError
    return TypeAdapter(list[Approver]).validate_json(raw)


def authorize(request: ApprovalRequest, workspace: str, *, token: str = '', local_actor: str) -> str:
    """Reload the host-owned allow list for each decision to honor revocations."""
    if not configured() and not request.requires_principal:
        return local_actor
    invalid = PolicyViolationError('个人审批令牌无效，或审批人无权处理当前工作区、项目或环境')
    if not token.strip():
        raise invalid
    try:
        path = Path(os.getenv('PM_APPROVERS_FILE', '')).expanduser()
        root = Path(workspace).resolve()
        people = _read_principals(path, root)
        if (len({p.name.strip() for p in people}) != len(people)
                or len({p.token_sha256 for p in people}) != len(people) or any(not p.name.strip() for p in people)):
            raise ValueError
    except (OSError, RuntimeError, ValueError):
        raise PolicyViolationError('个人审批配置无效或不可用，操作已拒绝') from None
    digest = hashlib.sha256(token.strip().encode()).hexdigest()
    for person in people:
        if not hmac.compare_digest(person.token_sha256, digest):
            continue
        for value, scope in ((str(root), person.workspaces), (request.project_id, person.projects),
                             (request.target_environment.strip().lower(), person.environments)):
            if '*' not in scope and value not in scope:
                raise invalid
        return person.name.strip()
    raise invalid
