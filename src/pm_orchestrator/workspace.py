"""Scoped text-file access, deterministic snapshots and guarded local commands."""

from __future__ import annotations

import difflib
import fnmatch
import hashlib
import json
import os
import re
import selectors
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import time
from contextlib import suppress
from functools import cache, wraps
from threading import RLock
from typing import TYPE_CHECKING, Any

import re2
from pathspec import GitIgnoreSpec
from pathlib import Path, PurePosixPath, PureWindowsPath
from tempfile import NamedTemporaryFile, TemporaryDirectory, TemporaryFile

from pm_orchestrator.interfaces import (
    CandidateChangedError, CommandExecutionError, OrchestratorError, PolicyEngineProtocol, PolicyViolationError,
)
from pm_orchestrator.cancellation import checkpoint
from pm_orchestrator.models import (
    ApprovalDecision, ApprovalRequest, ChangeSet, CommandExecutionRecord, FilePatch, Phase,
    RepositoryContext, RoleManifest, WorkOrder,
)

if TYPE_CHECKING:
    from pm_orchestrator.baseline_recheck import BaselineCopy


_IGNORED = {'.git', '.pm-agent', '.venv', '__pycache__', '.pytest_cache', 'node_modules'}
_PROTECTED = {'.git', '.pm-agent'}
_INVALID_TEXT = re.compile(r'[\x00-\x1f\ud800-\udfff]')
# Only literal pytest invocations can be resolved without changing shell semantics.
_PYTEST_COMMAND = re.compile(r'(?:python3?[ \t]+-m[ \t]+)?pytest(?:[ \t]+[\w./:@%+,=-]+)*')
_BASE_ENV = {
    'PATH', 'SYSTEMROOT', 'WINDIR', 'PATHEXT', 'COMSPEC', 'TEMP', 'TMP', 'TMPDIR',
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
                or _INVALID_TEXT.search(part) or PureWindowsPath(part).is_reserved()
                or (not pattern and os.name == 'nt' and any(c in part for c in '*?<>"|'))):
            raise PolicyViolationError(f'Unsafe workspace path: {value!r}')
    return posix.as_posix()


def _opaque_path(name: str) -> bool:
    """Native paths which cannot round-trip through the JSON file tools."""
    return '\\' in name or bool(_INVALID_TEXT.search(name))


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


def _check_argv(command: str) -> list[str]:
    """A baseline entry must be one command. Never extract snippets from prose."""
    invalid = PolicyViolationError('基线检查需要单条可执行命令，不支持说明文字、反引号或 Shell 命令串')
    if any(c in command for c in ('\n', '\r', '\0', '`', '$(')):
        raise invalid
    lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    lexer.commenters = ''
    try:
        argv = list(lexer)
    except ValueError as exc:
        raise invalid from exc
    if (not argv or not re2.fullmatch(r'[a-zA-Z0-9_./+-]+', argv[0])
            or any(a.startswith('#') or a and all(c in lexer.punctuation_chars for c in a) for a in argv)
            or Path(argv[0]).stem.lower() in {'bash', 'sh', 'dash', 'zsh', 'cmd', 'powershell', 'pwsh'}):
        raise invalid
    return argv


def _verified_python(root: Path) -> Path | None:
    # A venv can be repository-controlled. Only use the host executable,
    # never a project-supplied python binary or pytest shim.
    venv = root / '.venv'
    python = venv / 'bin/python'
    if (os.name == 'posix' and not _linked(venv) and not _linked(python.parent)
            and (venv / 'pyvenv.cfg').is_file() and python.is_file() and python.samefile(sys.executable)):
        return python
    return None


def _qa_argv(command: str, root: Path, env: dict[str, str]) -> list[str]:
    """Resolve only the requested Python tool, without adding repository directories to PATH."""
    argv = _check_argv(command)
    tool = argv[0]
    search = os.pathsep.join(p for p in env.get('PATH', os.defpath).split(os.pathsep) if os.path.isabs(p))
    if os.name == 'posix' and tool == 'uv':
        binary = Path.home() / '.local/bin/uv'
        if (not shutil.which(tool, path=search) and not binary.resolve().is_relative_to(root)
                and binary.is_file() and os.access(binary, os.X_OK)):
            return [str(binary), *argv[1:]]
    if tool in {'python', 'python3', 'pytest'} and (python := _verified_python(root)):
        return [str(python), *(['-m', 'pytest'] if tool == 'pytest' else []), *argv[1:]]
    binary = shutil.which(str(root / tool) if '/' in tool else tool, path=search)
    if not binary and tool == 'python':
        binary = shutil.which('python3', path=search)
    if not binary:
        raise OrchestratorError(f'检查命令不可用：{tool}。请核对命令格式或宿主工具配置')
    return [binary, *argv[1:]]


def _walk_error(error: OSError) -> None:
    raise OrchestratorError(f'Cannot enumerate workspace: {error}') from error


_LOCKS: dict[Path, RLock] = {}
_REGISTRY_LOCK = RLock()
_MAX_DISCOVERY_BYTES = 1024 * 1024


def _locked(method):
    @wraps(method)
    def serialized(self, *args, **kwargs):
        with self.lock:
            return method(self, *args, **kwargs)
    return serialized


def _sensitive(name: str) -> bool:
    for part in name.casefold().split('/'):
        if part in {'.env.example', '.env.sample', '.env.template'}:
            continue
        if any(fnmatch.fnmatchcase(part, rule) for rule in
               ('.env', '.env.*', 'servers_config.json', '*.pem', '*.key', 'id_rsa*', 'id_ed25519*', '*credentials*.json')):
            return True
    return False


def _decode(data: bytes) -> str:
    if b'\0' not in data:
        try:
            return data.decode('utf-8')
        except UnicodeDecodeError:
            pass
    raise OrchestratorError('Expected UTF-8 text, not a binary file')


class WorkspaceManager:
    authorized_scope: list[str] | None = None

    def __init__(self, root: Path | str) -> None:
        self._root = Path(root).resolve()
        self._root.mkdir(parents=True, exist_ok=True)
        with _REGISTRY_LOCK:
            self.lock = _LOCKS.setdefault(self._root, RLock())

    @property
    def root_path(self) -> str:
        return str(self._root)

    def _path(self, relative_path: str, *, audit: bool = False) -> Path:
        if not audit and _sensitive(normalize_relative(relative_path)):
            raise PolicyViolationError(f'Sensitive workspace path: {relative_path!r}')
        candidate = self._root
        for part in normalize_relative(relative_path).split('/'):
            candidate = candidate / part
            if _path_key(part) in _PROTECTED or _linked(candidate):
                raise PolicyViolationError(f'Protected workspace path: {relative_path!r}')
        # Resolve short names and filesystem aliases before enforcing lexical scope.
        if candidate.resolve() != candidate:
            raise PolicyViolationError(f'Workspace path resolves through an alias: {relative_path!r}')
        return candidate

    def _inventory(self, glob_pattern: str = '**/*') -> list[str]:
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

    def list_files(self, glob_pattern: str = '**/*', *, respect_gitignore: bool = True) -> list[str]:
        ignore = None
        if respect_gitignore and (self._root / '.gitignore').is_file():
            try:
                ignore = GitIgnoreSpec.from_lines(self.read_file('.gitignore').splitlines())
            except (ValueError, OrchestratorError):
                pass
        return [name for name in self._inventory(glob_pattern)
                if not _opaque_path(name) and not _sensitive(name) and not (ignore and ignore.match_file(name))]

    def _text(self, name: str) -> str:
        path = self._path(name)
        info = path.stat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink > 1:
            raise PolicyViolationError('Expected an unaliased regular file')
        return _decode(path.read_bytes())

    def read_file(self, relative_path: str, *, start_line: int | None = None, end_line: int | None = None) -> str:
        content = self._text(relative_path)
        if start_line is None and end_line is None:
            return content
        start = 1 if start_line is None else start_line
        if start < 1 or (end_line is not None and end_line < start):
            raise OrchestratorError('Invalid line range')
        return ''.join(content.splitlines(keepends=True)[start - 1:end_line])

    def read_file_chunk(self, relative_path: str, *, start_line: int = 1, end_line: int = 200,
                        max_bytes: int = 32768) -> dict[str, Any]:
        if not 1 <= start_line <= end_line or max_bytes < 1:
            raise OrchestratorError('Invalid line range or byte limit')
        name = normalize_relative(relative_path)
        content = self._text(name)
        lines = content.splitlines()
        stop = min(end_line, len(lines))
        output = bytearray()
        last = start_line - 1
        clipped = False
        for i in range(start_line, stop + 1):
            row = f'{i}: {lines[i-1]}\n'.encode()
            remaining = max_bytes - len(output)
            output.extend(row[:remaining])
            last = i
            if remaining < len(row):
                clipped = True
                break
        return dict(path=name, sha256=hashlib.sha256(content.encode()).hexdigest(), start_line=start_line,
                    end_line=last, total_lines=len(lines), numbered_content=output.decode(errors='ignore'),
                    truncated=clipped or start_line > 1 or last < len(lines))

    def _discover(self, pattern: str = '**/*', read_scope: list[str] | None = None):
        for name in self.list_files(pattern):
            if read_scope is not None and not in_scope(name, read_scope):
                continue
            try:
                if self._path(name).stat().st_size <= _MAX_DISCOVERY_BYTES:
                    yield name, self._text(name)
            except (OSError, OrchestratorError):
                continue

    def search_files(self, query: str, *, glob_pattern: str = '**/*', regex: bool = False,
                     case_sensitive: bool = False, context_lines: int = 1, max_results: int = 30,
                     read_scope: list[str] | None = None) -> dict[str, Any]:
        if not 0 < len(query) <= 512 or not 0 <= context_lines <= 5 or not 1 <= max_results <= 50:
            raise OrchestratorError('Invalid search bounds')
        if not any(c in glob_pattern for c in '*?['):
            self._path(glob_pattern)
        options = re2.Options()
        options.case_sensitive = case_sensitive
        options.literal = not regex
        options.log_errors = False
        try:
            matcher = re2.compile(query, options=options)
        except re2.error as exc:
            raise OrchestratorError(f'Invalid search pattern: {exc}') from exc
        matches = []
        budget = 32 * 1024 * 1024
        clipped = False
        for name, content in self._discover(glob_pattern, read_scope):
            budget -= len(content.encode())
            if budget < 0:
                return dict(matches=matches, truncated=True)
            lines = content.splitlines()
            for i, line in enumerate(lines):
                if not matcher.search(line):
                    continue
                if len(matches) == max_results:
                    return dict(matches=matches, truncated=True)
                context = lines[max(0, i-context_lines):i+context_lines+1]
                clipped |= any(len(row) > 512 for row in context)
                matches.append(dict(path=name, line_number=i+1, line=line[:512],
                                    context=[row[:512] for row in context]))
        return dict(matches=matches, truncated=clipped)

    def build_repository_context(self, *, max_files: int = 200, read_scope: list[str] | None = None) -> RepositoryContext:
        stacks = {'pyproject.toml': 'Python', 'requirements.txt': 'Python', 'package.json': 'Node.js',
                  'Cargo.toml': 'Rust', 'go.mod': 'Go', 'pom.xml': 'Java', 'tsconfig.json': 'TypeScript'}
        commands = {'Python': 'pytest', 'Node.js': 'npm test', 'Rust': 'cargo test', 'Go': 'go test ./...'}
        files = [name for name, _ in self._discover(read_scope=read_scope)]
        sample = files[:max_files]
        names = {Path(name).name for name in sample}
        stack = {v for k, v in stacks.items() if k in names}
        if any(name.endswith('.py') for name in sample):
            stack.add('Python')
        tests = {commands[s] for s in stack if s in commands}
        tests.update(d for d in ('tests/', 'test/') if any(name.startswith(d) for name in sample))
        keys = set(stacks) | {'README.md', 'Makefile', 'Dockerfile', 'main.py', 'app.py', 'index.js', 'pytest.ini'}
        return RepositoryContext(snapshot_hash=self.compute_snapshot(), total_files=len(files),
            directory_summary=sorted({str(Path(name).parent) for name in sample}), detected_stack=sorted(stack),
            key_files=[name for name in sample if Path(name).name in keys], test_entrypoints=sorted(tests),
            truncated=len(files) > len(sample))

    def _writable(self, relative_path: str, write_scope: list[str],
                  shared_file_owners: dict[str, str] | None, instance_id: str | None) -> Path:
        checkpoint()
        name = normalize_relative(relative_path)
        if self.authorized_scope is not None and not in_scope(name, self.authorized_scope):
            raise PolicyViolationError(f'超出已确认的计划范围: {name}')
        path = self._path(name)
        if any(_path_key(part) in _IGNORED for part in name.split('/')):
            raise PolicyViolationError(f'File is excluded from workspace auditing: {name!r}')
        if not in_scope(name, write_scope) or foreign_owned(name, shared_file_owners or {}, instance_id):
            raise PolicyViolationError(f'{instance_id!r} may not write {name!r}')
        existing = path.stat() if path.exists() else None
        if existing and (not stat.S_ISREG(existing.st_mode) or existing.st_nlink > 1):
            raise PolicyViolationError(f'Expected an unaliased regular file: {name!r}')
        return path

    @_locked
    def delete_file(self, relative_path: str, *, expected_sha256: str | None = None,
                    write_scope: list[str], shared_file_owners: dict[str, str] | None = None,
                    instance_id: str | None = None) -> dict[str, Any]:
        name = normalize_relative(relative_path)
        path = self._writable(name, write_scope, shared_file_owners, instance_id)
        if not path.is_file():
            raise OrchestratorError(f'File not found: {name}')
        digest = self._remember(path)
        if expected_sha256 is not None and digest != expected_sha256:
            raise OrchestratorError('Stale delete: expected_sha256 mismatch')
        path.unlink()
        return {'path': name, 'before_sha256': digest, 'deleted': True}

    @_locked
    def move_file(self, source_path: str, destination_path: str, *, expected_sha256: str | None = None,
                  overwrite: bool = False, write_scope: list[str], shared_file_owners: dict[str, str] | None = None,
                  instance_id: str | None = None) -> dict[str, Any]:
        src_name, dst_name = normalize_relative(source_path), normalize_relative(destination_path)
        if src_name == dst_name:
            raise OrchestratorError('Source and destination must differ')
        src = self._writable(src_name, write_scope, shared_file_owners, instance_id)
        dst = self._writable(dst_name, write_scope, shared_file_owners, instance_id)
        if not src.is_file():
            raise OrchestratorError(f'File not found: {src_name}')
        if dst.exists() and not overwrite:
            raise OrchestratorError(f'Destination exists: {dst_name}')
        digest = self._remember(src)
        if expected_sha256 is not None and digest != expected_sha256:
            raise OrchestratorError('Stale move: expected_sha256 mismatch')
        if dst.exists():
            self._remember(dst)
        dst.parent.mkdir(parents=True, exist_ok=True)
        os.replace(src, self._path(dst_name))
        return {'source_path': src_name, 'destination_path': dst_name, 'sha256': digest, 'moved': True}

    @_locked
    def edit_file(self, relative_path: str, edits: list[dict[str, str]], *, expected_sha256: str | None = None,
                  write_scope: list[str], shared_file_owners: dict[str, str] | None = None,
                  instance_id: str | None = None) -> dict[str, Any]:
        name = normalize_relative(relative_path)
        self._writable(name, write_scope, shared_file_owners, instance_id)
        original = self._text(name)
        before = hashlib.sha256(original.encode()).hexdigest()
        if expected_sha256 is not None and before != expected_sha256:
            raise OrchestratorError('Stale edit: expected_sha256 mismatch')
        if not edits:
            raise OrchestratorError('Expected at least one edit')
        spans = []
        for edit in edits:
            target, replacement = edit.get('target'), edit.get('replacement')
            if not target or not isinstance(target, str) or not isinstance(replacement, str):
                raise OrchestratorError('Expected non-empty target and string replacement')
            if '\r\n' in original and '\n' not in original.replace('\r\n', ''):
                target = target.replace('\r\n', '\n').replace('\n', '\r\n')
                replacement = replacement.replace('\r\n', '\n').replace('\n', '\r\n')
            start = original.find(target)
            if start < 0 or original.find(target, start+1) != -1:
                raise OrchestratorError('Edit target must match exactly once')
            spans.append((start, start+len(target), replacement))
        result = original
        limit = len(original)
        for start, stop, replacement in sorted(spans, reverse=True):
            if stop > limit:
                raise OrchestratorError('Overlapping edit targets')
            result = result[:start] + replacement + result[stop:]
            limit = start
        self.write_file(name, result, write_scope=write_scope, shared_file_owners=shared_file_owners,
                        instance_id=instance_id)
        return dict(path=name, before_sha256=before, after_sha256=hashlib.sha256(result.encode()).hexdigest(),
                    edits_applied=len(spans))

    @_locked
    def write_file(self, relative_path: str, content: str, *, write_scope: list[str],
                   shared_file_owners: dict[str, str] | None = None, instance_id: str | None = None) -> str:
        return self.write_bytes(relative_path, content.encode('utf-8'), write_scope=write_scope,
                                shared_file_owners=shared_file_owners, instance_id=instance_id)

    @_locked
    def write_bytes(self, relative_path: str, content: bytes, *, write_scope: list[str],
                    shared_file_owners: dict[str, str] | None = None, instance_id: str | None = None) -> str:
        name = normalize_relative(relative_path)
        path = self._writable(name, write_scope, shared_file_owners, instance_id)
        existing = path.stat() if path.exists() else None
        if existing:
            self._remember(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        # Replace in place only after the full write has succeeded.
        with NamedTemporaryFile(dir=path.parent, delete_on_close=False) as temp:
            temp.write(content)
            temp.close()
            if existing:
                os.chmod(temp.name, stat.S_IMODE(existing.st_mode))
            os.replace(temp.name, self._path(name))
        return name

    def _blob(self, digest: str) -> Path:
        if len(digest) != 64 or any(c not in '0123456789abcdef' for c in digest):
            raise OrchestratorError('Invalid pre-image hash')
        path = self._root / '.pm-agent' / 'blobs' / digest
        if any(_linked(p) for p in (path.parent.parent, path.parent, path)):
            raise PolicyViolationError('Unsafe pre-image store')
        if path.exists() and (not path.is_file() or path.stat().st_nlink != 1):
            raise PolicyViolationError('Unsafe pre-image file')
        return path

    def _remember(self, source: Path) -> str:
        with source.open('rb') as file:
            digest = hashlib.file_digest(file, 'sha256').hexdigest()
        path = self._blob(digest)
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            with NamedTemporaryFile(dir=path.parent, delete_on_close=False) as temp:
                with source.open('rb') as file:
                    shutil.copyfileobj(file, temp)
                temp.close()
                os.replace(temp.name, path)
        return digest

    def capture_file_hashes(self) -> dict[str, str]:
        return self._hashes(remember=True)

    @_locked
    def _hashes(self, *, remember: bool = False) -> dict[str, str]:
        hashes = {}
        for name in self._inventory():
            path = self._root / name
            if _opaque_path(name):
                # Track drift without exposing an undecodable name to JSON, copying
                # its contents into the blob store, or allowing edits via an alias.
                key = '.pm-agent/opaque/' + hashlib.sha256(os.fsencode(name)).hexdigest()
                if _linked(path):
                    hashes[key] = 'link:' + hashlib.sha256(os.fsencode(os.readlink(path))).hexdigest()
                else:
                    if path.resolve() != path or not path.is_file():
                        raise PolicyViolationError('Invalid workspace entry')
                    with path.open('rb') as file:
                        hashes[key] = hashlib.file_digest(file, 'sha256').hexdigest()
                continue
            if _linked(path):
                target = os.fsencode(os.readlink(path))
                hashes[name] = 'link:' + hashlib.sha256(target).hexdigest()
            else:
                path = self._path(name, audit=True)
                if not remember or _sensitive(name) or path.stat().st_nlink > 1:
                    with path.open('rb') as file:
                        hashes[name] = hashlib.file_digest(file, 'sha256').hexdigest()
                else:
                    hashes[name] = self._remember(path)
        return hashes

    def compute_snapshot(self) -> str:
        return self.snapshot_for(self._hashes())

    @staticmethod
    def snapshot_for(files: dict[str, str]) -> str:
        digest = hashlib.sha256()
        for name, content_hash in sorted(files.items()):
            digest.update(name.encode('utf-8', errors='surrogateescape') + b'\0' + content_hash.encode('ascii') + b'\0')
        return digest.hexdigest()

    def diff_since_snapshot(self, base_files: dict[str, str]) -> list[str]:
        base = {normalize_relative(path): value for path, value in base_files.items()}
        current = self._hashes()
        return sorted(name for name in base.keys() | current.keys() if base.get(name) != current.get(name))

    def _image(self, digest: str | None) -> list[str]:
        if digest is None:
            return []
        data = self._blob(digest).read_bytes()
        if hashlib.sha256(data).hexdigest() != digest:
            raise OrchestratorError('Corrupt pre-image')
        return _decode(data).splitlines(keepends=True)

    def _patch(self, name: str, before: str | None, after: str | None, limit: int) -> FilePatch:
        patch = FilePatch(path=name, before_sha256=before, after_sha256=after,
                          change_type='added' if not before else 'deleted' if not after else 'modified')
        if before == after:
            return patch
        try:
            self._path(name)
            lines = difflib.unified_diff(self._image(before), self._image(after),
                                         f'a/{name}' if before else '/dev/null',
                                         f'b/{name}' if after else '/dev/null')
            for line in lines:
                if not line.endswith('\n'):
                    line += '\n\\ No newline at end of file\n'
                remaining = limit - len(patch.unified_diff)
                patch.unified_diff += line[:remaining]
                if len(line) > remaining:
                    patch.truncated = True
                    break
        except (OSError, OrchestratorError):
            patch.truncated = True
        return patch

    def build_changeset(self, base_files: dict[str, str], *, paths: list[str] | None = None,
                        max_patch_chars: int = 12000, max_total_chars: int = 48000,
                        preview_files: int | None = None) -> ChangeSet:
        current = self.capture_file_hashes()
        changes = ChangeSet(base_snapshot=self.snapshot_for(base_files), result_snapshot=self.snapshot_for(current))
        names = base_files.keys() | current.keys() if paths is None else {normalize_relative(p) for p in paths}
        changed = sorted(name for name in names if base_files.get(name) != current.get(name))
        if preview_files is not None:
            # Give the evidence page a searchable preview of each visible file.
            # Bound both the number of diffs and their combined text, without
            # changing the model's existing patch budget or exposing hidden paths.
            visible = [name for name in changed if not _sensitive(name) and not name.startswith('.pm-agent/')]
            changes.truncated = len(visible) != len(changed) or len(visible) > preview_files
            changed = visible[:max(0, preview_files)]
        remaining = max_total_chars
        for index, name in enumerate(changed):
            if remaining <= 0:
                changes.truncated = True
                break
            budget = remaining if preview_files is None else max(1, remaining // (len(changed) - index))
            patch = self._patch(name, base_files.get(name), current.get(name), min(max_patch_chars, budget))
            remaining -= len(patch.unified_diff)
            changes.patches.append(patch)
            changes.truncated |= patch.truncated
        return changes

    def diff_file(self, relative_path: str, *, base_files: dict[str, str], max_chars: int = 16000) -> FilePatch:
        name = normalize_relative(relative_path)
        self._path(name)
        current = self.capture_file_hashes()
        if name not in current and name not in base_files:
            raise OrchestratorError('File not in workspace or baseline')
        return self._patch(name, base_files.get(name), current.get(name), max_chars)

    def _runtime_configs(self) -> list[str]:
        # Node and Python's mimetypes need these public files. Grant neither
        # their parent directories nor redirected or locally writable files.
        configs = []
        for path in (Path('/etc/ssl/openssl.cnf'), Path('/etc/mime.types')):
            if path.is_file() and path.resolve() == path and not path.is_relative_to(self._root):
                info = path.stat()
                if info.st_uid == 0 and info.st_mode & 0o004 and not info.st_mode & 0o022:
                    configs.append(str(path))
        return configs

    def _browser_cache(self, env) -> Path | None:
        name = env.get('PLAYWRIGHT_BROWSERS_PATH')
        if not name or name == '0':
            return None
        cache = Path(name)
        if (cache.is_absolute() and cache.resolve() == cache and cache.name == 'ms-playwright'
                and not self._root.is_relative_to(cache) and not cache.is_relative_to(self._root)):
            return cache
        env.pop('PLAYWRIGHT_BROWSERS_PATH')
        return None

    def _pytest_browser_cache(self, argv, cwd, env) -> Path | None:
        from pm_orchestrator.delivery_tests import browser_runtimes

        # A PATH lookup can also return a project binary. Require the verified
        # interpreter even when that fallback happens to have the same path.
        python = _verified_python(self._root)
        if not python or argv[:3] != [str(python), '-m', 'pytest'] or not (cwd / 'tests').is_dir():
            return None
        version = f'python{sys.version_info.major}.{sys.version_info.minor}'
        package = python.parent.parent / 'lib' / version / 'site-packages/playwright'
        if package.is_dir() and package.resolve() == package:
            cache = self._browser_cache(env)
            if cache and cache.is_dir() and any(p.name.startswith('chromium') for p in browser_runtimes(cache)):
                return cache
        return None

    def _sandbox_command(self, argv, env):
        if sys.platform != 'linux':
            raise PolicyViolationError('当前宿主缺少受支持的命令沙箱，命令未执行')
        runtime = ['/usr/bin', '/usr/sbin', '/usr/lib', '/usr/lib64', '/usr/share', '/usr/local/bin',
                   '/usr/local/lib', '/bin', '/lib', '/lib64', '/etc/ld.so.cache', '/etc/localtime',
                   '/dev/urandom', '/dev/random', '/dev/zero']
        if any(self._root.is_relative_to(Path(folder).resolve()) for folder in runtime):
            raise PolicyViolationError('项目目录与命令运行时重叠，拒绝执行')
        runtime.extend(self._runtime_configs())
        for venv in (Path(sys.prefix), self._root / '.venv'):
            if venv == Path(sys.base_prefix) or _linked(venv):
                continue
            for name in ('pyvenv.cfg', 'lib', 'bin'):
                path = venv / name
                if path.exists() and path.resolve() == path and not self._root.is_relative_to(path):
                    runtime.append(str(path))
        if argv[0] == str(Path.home() / '.local/bin/uv') and not Path(argv[0]).resolve().is_relative_to(self._root):
            runtime.append(argv[0])
        if cache := self._browser_cache(env):
            runtime.append(str(cache))
        helper = Path(__file__).with_name('_command_sandbox.py').resolve()
        return [sys.executable, '-I', '-S', str(helper), json.dumps(runtime), *argv]

    def _browser_pytest(self, argv, cwd, cache, timeout_seconds, validate_lease):
        """Use a private PID namespace for Chromium children and deny network sockets even inside it."""
        from pm_orchestrator.delivery_tests import _network_filter, browser_sandbox

        # Resolve only the interpreter verified by _qa_argv. No project paths
        # enter PATH and no other virtualenv files or host environment survive.
        venv = self._root / '.venv'
        env = {
            'HOME': '/home/test', 'TMPDIR': '/tmp', 'TMP': '/tmp', 'TEMP': '/tmp', 'PATH': '/venv/bin:/usr/bin:/bin',
            'LANG': 'C.UTF-8', 'PLAYWRIGHT_BROWSERS_PATH': '/browsers', 'PYTHONPATH': '/candidate/src',
            'PYTHONNOUSERSITE': '1', 'PYTHONDONTWRITEBYTECODE': '1', 'PYTEST_ADDOPTS': '-o cache_dir=/tmp/pytest-cache',
        }
        with TemporaryFile() as rules:
            try:
                _network_filter(rules)
                cmd = browser_sandbox(cwd, cache, rules.fileno(), workspace=self._root, configs=self._runtime_configs())
                for name in ('pyvenv.cfg', 'lib'):
                    path = venv / name
                    if path.resolve() != path:
                        raise PolicyViolationError('浏览器测试的虚拟环境路径不可重定向')
                    cmd.extend(('--ro-bind', str(path), '/venv/' + name))
            except (OSError, RuntimeError) as exc:
                raise PolicyViolationError(f'无法准备离线浏览器测试：{exc}') from exc
            # The verified executable may itself be a symlink to a host path
            # outside this namespace. Bind its resolved file, never the bin tree.
            cmd.extend(('--ro-bind', str(Path(sys.executable).resolve()), '/venv/bin/python',
                        '--symlink', 'python', '/venv/bin/python3',
                        '--', '/venv/bin/python', *argv[1:]))
            validate_lease()
            result = self._launch_command(cmd, cwd, env, 180 if timeout_seconds is None else timeout_seconds,
                                          validate_lease, pass_fds=(rules.fileno(),))
        if result.returncode and result.stderr.startswith('bwrap:'):
            raise PolicyViolationError('离线浏览器沙盒启动失败，请检查命名空间和运行时配置')
        return result

    def run_command(self, command: str, *, project_id: str, work_order: WorkOrder, role: RoleManifest,
                    policy: PolicyEngineProtocol, target_environment: str = 'isolated', artifact_version: str = '',
                    timeout_seconds: int | None = None, approvals: list[ApprovalDecision] | None = None,
                    approval_requests: list[ApprovalRequest] | None = None) -> CommandExecutionRecord:
        return self._run_command(command, project_id=project_id, work_order=work_order, role=role, policy=policy,
                                 target_environment=target_environment, artifact_version=artifact_version,
                                 timeout_seconds=timeout_seconds, approvals=approvals, approval_requests=approval_requests)

    @_locked
    def _run_command(self, command: str, *, project_id: str, work_order: WorkOrder, role: RoleManifest,
                     policy: PolicyEngineProtocol, target_environment: str = 'isolated', artifact_version: str = '',
                     timeout_seconds: int | None = None, approvals: list[ApprovalDecision] | None = None,
                     approval_requests: list[ApprovalRequest] | None = None,
                     baseline: BaselineCopy | None = None) -> CommandExecutionRecord:
        checkpoint()
        if not command.strip():
            raise PolicyViolationError('命令不能为空')
        candidate = snapshot = self.compute_snapshot()
        if baseline is not None:
            # Only the host's pre-edit comparison may have different command and live snapshots.
            # Keep runtime discovery and drift detection on the original workspace.
            if (work_order.instance_id != 'qa@baseline' or work_order.phase != Phase.VERIFICATION
                    or role.id != 'qa' or not work_order.attempt_id or work_order.write_scope
                    or work_order.allowed_tools != ['run_command'] or target_environment != 'isolated'
                    or candidate != baseline.candidate or work_order.base_snapshot != baseline.snapshot
                    or artifact_version != baseline.snapshot):
                raise PolicyViolationError('基线复测授权或候选快照已变化')
            snapshot = baseline.snapshot
        if work_order.attempt_id and artifact_version and artifact_version != snapshot:
            raise PolicyViolationError('命令所绑定的候选版本已变化')
        policy.check_operation(project_id=project_id, work_order=work_order, role=role, tool_name='run_command',
                               operation=command, target_environment=target_environment,
                               artifact_version=artifact_version or snapshot,
                               approvals=approvals, approval_requests=approval_requests)
        config = getattr(policy, 'config', None)
        prefixes = tuple(p.upper() for p in getattr(config, 'sensitive_env_prefixes', ()))
        # Target labels never grant access to the orchestrator process's credentials.
        clean_env = {k: v for k, v in os.environ.items() if k.upper() in _BASE_ENV
                     and not k.upper().startswith(prefixes)}
        invocation: list[str] | str = command
        first = command.strip().split(maxsplit=1)
        if (work_order.phase == Phase.EXECUTION and target_environment == 'isolated'
                and _PYTEST_COMMAND.fullmatch(command.strip(' \t'))):
            # Run with the same verified interpreter as QA. The receipt and the
            # policy check still refer to the exact command on the assignment.
            invocation = _qa_argv(command, self._root, clean_env)
        if work_order.instance_id == 'qa@baseline' or (
                role.id == 'qa' and first and first[0] in {'python', 'python3', 'pytest', 'uv'}):
            invocation = _qa_argv(command, self._root, clean_env)
            # Candidate tests run with a temporary HOME. Resolve the browser
            # cache before changing it, without inheriting credentials or ports.
            cache = os.environ.get("PLAYWRIGHT_BROWSERS_PATH")
            if cache and (cache == "0" or os.path.isabs(cache)):
                clean_env["PLAYWRIGHT_BROWSERS_PATH"] = cache
            elif sys.platform.startswith("linux"):
                base = Path(os.getenv("XDG_CACHE_HOME") or Path.home() / ".cache")
                if base.is_absolute() and (base / "ms-playwright").is_dir():
                    clean_env["PLAYWRIGHT_BROWSERS_PATH"] = str(base / "ms-playwright")
        # Keep the real project, its state database and the parent's home out of the command.
        from pm_orchestrator.harnesses import StagingWorkspace
        with (StagingWorkspace(baseline.source if baseline else self, work_order.read_scope) as stage,
              TemporaryDirectory(prefix='pm-check-') as scratch):
            cwd = stage.root
            if baseline and stage.staging_before != baseline.visible_files:
                raise CandidateChangedError('复测副本与原始基线不符')
            clean_env.update(HOME=scratch, TMPDIR=scratch, TMP=scratch, TEMP=scratch,
                             PYTHONPATH=str(cwd / 'src'), PYTHONNOUSERSITE='1', PYTHONDONTWRITEBYTECODE='1')
            argv = ['/bin/sh', '-c', invocation] if isinstance(invocation, str) else invocation
            # A project-relative executable must come from the filtered copy.
            if not isinstance(invocation, str) and '/' in first[0] and not os.path.isabs(first[0]):
                argv[0] = str(cwd / normalize_relative(first[0]))
            def validate_lease():
                if hasattr(policy, 'check_grant'):
                    policy.check_grant(work_order, 'run_command')

            if (sys.platform == 'linux' and target_environment == 'isolated' and role.id == 'qa'
                    and work_order.phase == Phase.VERIFICATION and not work_order.answer_for
                    and _PYTEST_COMMAND.fullmatch(command.strip(' \t'))
                    and (cache := self._pytest_browser_cache(argv, cwd, clean_env))):
                result = self._browser_pytest(argv, cwd, cache, timeout_seconds, validate_lease)
            else:
                invocation = self._sandbox_command(argv, clean_env)
                validate_lease()
                result = self._launch_command(invocation, cwd, clean_env, 30 if timeout_seconds is None else timeout_seconds,
                                              validate_lease)
            validate_lease()
            if result.returncode == 126 and 'PM sandbox:' in result.stderr:
                raise PolicyViolationError('命令隔离环境不可用，已拒绝执行：' + result.stderr[:256])
            if WorkspaceManager(cwd).compute_snapshot() != self.snapshot_for(stage.staging_before):
                if work_order.instance_id == 'qa@baseline':
                    raise CandidateChangedError('Baseline mutated isolated candidate')
                raise CandidateChangedError('检查改变了候选副本，已丢弃副本，此结果不能作为验收依据')
            if self.compute_snapshot() != candidate:
                raise CandidateChangedError('检查期间项目已变化，结果不能作为验收依据')
            return CommandExecutionRecord(command=command, snapshot_hash=snapshot, exit_code=result.returncode,
                attempt_id=work_order.attempt_id, sandboxed=True,
                verification_eligible=(target_environment == 'isolated'
                    and not getattr(policy, 'is_sensitive_command', lambda *_: False)(command, target_environment)),
                stdout_excerpt=result.stdout[-8192:], stderr_excerpt=result.stderr[-8192:], environment=target_environment)

    @staticmethod
    def _launch_command(invocation, cwd, clean_env, timeout_seconds, validate_lease, *, pass_fds=()):
        checkpoint()
        try:
            with subprocess.Popen(invocation, cwd=cwd, env=clean_env, stdin=subprocess.DEVNULL,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, pass_fds=pass_fds,
                                  start_new_session=True) as proc:
                try:
                    deadline = time.monotonic() + timeout_seconds
                    # Drain both pipes, keeping only a bounded tail even for very noisy builds.
                    tails = [bytearray(), bytearray()]
                    with selectors.DefaultSelector() as streams:
                        for stream, tail in zip((proc.stdout, proc.stderr), tails):
                            streams.register(stream, selectors.EVENT_READ, tail)
                        while streams.get_map() or proc.poll() is None:
                            checkpoint()
                            validate_lease()
                            left = deadline - time.monotonic()
                            if left <= 0:
                                raise subprocess.TimeoutExpired(invocation, timeout_seconds)
                            for key, _ in streams.select(min(left, .1)):
                                data = os.read(key.fd, 65536)
                                if data:
                                    key.data.extend(data)
                                    del key.data[:-32768]
                                else:
                                    streams.unregister(key.fileobj)
                    return subprocess.CompletedProcess(invocation, proc.returncode,
                        *(tail.decode(errors='replace') for tail in tails))
                finally:
                    with suppress(ProcessLookupError):
                        os.killpg(proc.pid, signal.SIGKILL)
        except subprocess.TimeoutExpired as exc:
            raise CommandExecutionError(f'隔离检查超过 {timeout_seconds} 秒，已终止') from exc
        except OSError as exc:
            raise CommandExecutionError(f'Command execution failed: {exc}') from exc
