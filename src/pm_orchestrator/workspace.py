"""Scoped text-file access, deterministic snapshots and guarded local commands."""

from __future__ import annotations

import fnmatch
import hashlib
import os
import stat
import subprocess
from functools import cache
from pathlib import Path, PurePosixPath, PureWindowsPath
from tempfile import NamedTemporaryFile

from pm_orchestrator.interfaces import OrchestratorError, PolicyEngineProtocol, PolicyViolationError
from pm_orchestrator.models import ApprovalDecision, ApprovalRequest, CommandExecutionRecord, RoleManifest, WorkOrder


_IGNORED = {'.git', '.pm-agent', '.venv', '__pycache__', '.pytest_cache', 'node_modules'}
_PROTECTED = {'.git', '.pm-agent'}
_BASE_ENV = {
    'PATH', 'SYSTEMROOT', 'WINDIR', 'PATHEXT', 'COMSPEC', 'TEMP', 'TMP', 'TMPDIR',
    'HOME', 'USERPROFILE', 'HOMEDRIVE', 'HOMEPATH', 'PYTHONPATH', 'VIRTUAL_ENV',
    'LANG', 'LC_ALL', 'LC_CTYPE', 'TZ', 'OS', 'NUMBER_OF_PROCESSORS',
}


def normalize_relative(value: str, *, pattern: bool = False) -> str:
    """Validate before normalization so a path containing '..' is always rejected."""
    posix = PurePosixPath(value.replace('\\', '/'))
    if pattern and value and not posix.parts:
        return '.'
    if not posix.parts or posix.is_absolute() or PureWindowsPath(value).drive:
        raise PolicyViolationError(f'Expected a workspace-relative path: {value!r}')
    for part in posix.parts:
        if (part == '..' or part.endswith(('.', ' ')) or ':' in part
                or any(ord(c) < 32 for c in part) or PureWindowsPath(part).is_reserved()
                or (not pattern and os.name == 'nt' and any(c in part for c in '*?<>"|'))):
            raise PolicyViolationError(f'Unsafe workspace path: {value!r}')
    return posix.as_posix()


def _path_key(path: str) -> str:
    return os.path.normcase(path).replace('\\', '/')


def _glob_matches(path: str, pattern: str) -> bool:
    parts = _path_key(path).split('/')
    rules = _path_key(pattern).split('/')

    @cache
    def matches(i: int, j: int) -> bool:
        if j == len(rules):
            return i == len(parts)
        if rules[j] == '**':
            return matches(i, j + 1) or (i < len(parts) and matches(i + 1, j))
        return i < len(parts) and fnmatch.fnmatchcase(parts[i], rules[j]) and matches(i + 1, j + 1)

    return matches(0, 0)


def in_scope(path: str, scopes: list[str]) -> bool:
    key = _path_key(normalize_relative(path))
    for scope in scopes:
        rule = _path_key(normalize_relative(scope, pattern=True))
        if rule == '.':
            return True
        if any(char in rule for char in '*?['):
            if _glob_matches(key, rule):
                return True
        elif key == rule or key.startswith(rule + '/'):
            return True
    return False


def foreign_owned(path: str, owners: dict[str, str], instance_id: str | None) -> bool:
    key = _path_key(normalize_relative(path))
    return any(_path_key(normalize_relative(name)) == key and owner != instance_id
               for name, owner in owners.items())


def _linked(path: Path) -> bool:
    return path.is_symlink() or path.is_junction()


def _walk_error(error: OSError) -> None:
    raise OrchestratorError(f'Cannot enumerate workspace: {error}') from error


class WorkspaceManager:
    def __init__(self, root: Path | str) -> None:
        self._root = Path(root).resolve()
        self._root.mkdir(parents=True, exist_ok=True)

    @property
    def root_path(self) -> str:
        return str(self._root)

    def _path(self, relative_path: str) -> Path:
        candidate = self._root
        for part in normalize_relative(relative_path).split('/'):
            candidate = candidate / part
            if _path_key(part) in _PROTECTED or _linked(candidate):
                raise PolicyViolationError(f'Protected workspace path: {relative_path!r}')
        # Resolve short names and filesystem aliases before enforcing lexical scope.
        if candidate.resolve() != candidate:
            raise PolicyViolationError(f'Workspace path resolves through an alias: {relative_path!r}')
        return candidate

    def list_files(self, glob_pattern: str = '**/*') -> list[str]:
        rule = normalize_relative(glob_pattern, pattern=True)
        files = []
        for directory, dirs, names in self._root.walk(on_error=_walk_error):
            # Never traverse a junction. Track the link itself in the diff.
            for name in dirs.copy():
                if _path_key(name) in _IGNORED or _linked(directory / name):
                    dirs.remove(name)
                    if _path_key(name) not in _IGNORED:
                        names.append(name)
            for name in names:
                path = directory / name
                if _path_key(name) in _IGNORED or not (_linked(path) or path.is_file()):
                    continue
                relative = path.relative_to(self._root).as_posix()
                if rule == '**/*' or _glob_matches(relative, rule):
                    files.append(relative)
        return sorted(files)

    def read_file(self, relative_path: str) -> str:
        return self._path(relative_path).read_text(encoding='utf-8')

    def write_file(self, relative_path: str, content: str, *, write_scope: list[str],
                   shared_file_owners: dict[str, str] | None = None, instance_id: str | None = None) -> str:
        name = normalize_relative(relative_path)
        path = self._path(name)
        if any(_path_key(part) in _IGNORED for part in name.split('/')):
            raise PolicyViolationError(f'File is excluded from workspace auditing: {name!r}')
        if not in_scope(name, write_scope) or foreign_owned(name, shared_file_owners or {}, instance_id):
            raise PolicyViolationError(f'{instance_id!r} may not write {name!r}')
        existing = path.stat() if path.exists() else None
        if existing and (not stat.S_ISREG(existing.st_mode) or existing.st_nlink > 1):
            raise PolicyViolationError(f'Expected an unaliased regular file: {name!r}')
        path.parent.mkdir(parents=True, exist_ok=True)
        # Replace in place only after the full UTF-8 write has succeeded.
        with NamedTemporaryFile(dir=path.parent, delete_on_close=False) as temp:
            temp.write(content.encode('utf-8'))
            temp.close()
            if existing:
                os.chmod(temp.name, stat.S_IMODE(existing.st_mode))
            os.replace(temp.name, self._path(name))
        return name

    def capture_file_hashes(self) -> dict[str, str]:
        hashes = {}
        for name in self.list_files():
            path = self._root / name
            if _linked(path):
                target = os.fsencode(os.readlink(path))
                hashes[name] = 'link:' + hashlib.sha256(target).hexdigest()
            else:
                with self._path(name).open('rb') as file:
                    hashes[name] = hashlib.file_digest(file, 'sha256').hexdigest()
        return hashes

    def compute_snapshot(self) -> str:
        digest = hashlib.sha256()
        for name, content_hash in self.capture_file_hashes().items():
            digest.update(name.encode('utf-8', errors='surrogateescape') + b'\0' + content_hash.encode('ascii') + b'\0')
        return digest.hexdigest()

    def diff_since_snapshot(self, base_files: dict[str, str]) -> list[str]:
        base = {normalize_relative(path): value for path, value in base_files.items()}
        current = self.capture_file_hashes()
        return sorted(name for name in base.keys() | current.keys() if base.get(name) != current.get(name))

    def run_command(self, command: str, *, project_id: str, work_order: WorkOrder, role: RoleManifest,
                    policy: PolicyEngineProtocol, target_environment: str = 'isolated', artifact_version: str = '',
                    timeout_seconds: int = 30, approvals: list[ApprovalDecision] | None = None,
                    approval_requests: list[ApprovalRequest] | None = None) -> CommandExecutionRecord:
        policy.check_operation(project_id=project_id, work_order=work_order, role=role, tool_name='run_command',
                               operation=command, target_environment=target_environment,
                               artifact_version=artifact_version or self.compute_snapshot(),
                               approvals=approvals, approval_requests=approval_requests)
        config = getattr(policy, 'config', None)
        prefixes = tuple(p.upper() for p in getattr(config, 'sensitive_env_prefixes', ()))
        # Target labels never grant access to the orchestrator process's credentials.
        clean_env = {k: v for k, v in os.environ.items() if k.upper() in _BASE_ENV
                     and not k.upper().startswith(prefixes)}
        try:
            result = subprocess.run(command, shell=True, cwd=self._root, env=clean_env, capture_output=True,
                                    text=True, errors='replace', timeout=timeout_seconds)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise OrchestratorError(f'Command execution failed: {exc}') from exc
        return CommandExecutionRecord(command=command, exit_code=result.returncode, stdout_excerpt=result.stdout[-8192:],
                                      stderr_excerpt=result.stderr[-8192:], environment=target_environment)
