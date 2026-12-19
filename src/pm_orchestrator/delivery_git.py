"""Build and publish a reviewed Trip tree without staging the user's worktree."""
from __future__ import annotations

import hashlib
import io
import os
from pathlib import Path
import subprocess
import tarfile
from tempfile import TemporaryDirectory
import time

from pm_orchestrator.workspace import _sensitive, in_scope, normalize_relative


class DeliveryError(RuntimeError):
    """Only these fixed, credential-free messages are safe for the activity log."""


class UncertainPush(DeliveryError):
    """Do not change the release again until the remote has been reconciled."""


def require(condition, message):
    if not condition:
        raise DeliveryError(message)


def allowed(name: str) -> bool:
    return (name == normalize_relative(name, pattern=True) and not _sensitive(name)
            and not any(p.startswith('.') or p in {'node_modules', '__pycache__', 'servers_config.json'}
                        for p in name.split('/'))
            and in_scope(name, ['src/travel_agent', 'tests', 'README.md']))


class Repository:
    def __init__(self, config):
        self.root, self.remote = config.workspace, config.remote

    def git(self, *args, data=None, index=None, raw=False):
        env = {k: v for k, v in os.environ.items() if k in {
            'PATH', 'HOME', 'LANG', 'USER', 'SSH_AUTH_SOCK', 'XDG_RUNTIME_DIR'}}
        env.update(GIT_TERMINAL_PROMPT='0', GIT_LITERAL_PATHSPECS='1', GIT_NO_REPLACE_OBJECTS='1',
                   GIT_SSH_COMMAND='ssh -o BatchMode=yes -o ConnectTimeout=10')
        if index:
            env['GIT_INDEX_FILE'] = str(index)
        try:
            output = subprocess.run(['git', '-c', 'core.hooksPath=/dev/null', *args], cwd=self.root,
                                    env=env, capture_output=True, input=data, timeout=60, check=True).stdout
        except (OSError, subprocess.SubprocessError) as exc:
            raise DeliveryError(f'Git {args[0]} 未成功，请检查仓库、网络和远端权限') from exc
        return output if raw else output.decode().strip()

    def head(self):
        require(self.git('rev-parse', '--show-toplevel') == str(self.root)
                and self.git('symbolic-ref', 'HEAD') == 'refs/heads/main', '只允许在目标仓库 main 分支交付')
        require(self.git('remote', 'get-url', '--push', '--all', 'origin') == self.remote,
                '推送地址与服务授权不符')
        return self.git('rev-parse', 'HEAD')

    def upstream(self):
        for attempt in range(3):
            try:
                result = self.git('ls-remote', '--exit-code', self.remote, 'refs/heads/main')
                return result.split()[0]
            except DeliveryError:
                if attempt == 2:
                    raise
                time.sleep(1 + attempt)

    def check_index(self, paths, parent):
        # Refuse overlapping staged work. Unrelated staged paths remain untouched.
        require(not self.git('diff', '--cached', '--name-only', parent, '--', *paths),
                '交付文件存在已暂存改动，请先处理')
        require(not self.git('ls-files', '--unmerged'), '仓库存在未解决的冲突')

    def build(self, parent, base, current, scopes, *, bootstrap=False):
        entries = {}
        for row in self.git('ls-tree', '-rz', parent, raw=True).split(b'\0'):
            if not row:
                continue
            meta, name = row.decode().split('\t', 1)
            mode, kind, oid = meta.split()
            require(kind == 'blob' and mode in {'100644', '100755'} and not _sensitive(name)
                    and name != 'config/servers_config.json' and '.pm-agent' not in Path(name).parts,
                    '仓库包含链接、子模块或敏感文件')
            entries[name] = (mode, oid)

        if bootstrap:
            paths = sorted(p for p in current.keys() | entries.keys() if in_scope(p, scopes))
        else:
            paths = sorted(p for p in current.keys() | base.keys() if current.get(p) != base.get(p))
        require(paths, '本批没有可发布的文件变更')
        for p in paths:
            require(allowed(p) and in_scope(p, scopes), '文件变更超出授权的交付范围')
            if not bootstrap:
                original = (hashlib.sha256(self.git('cat-file', 'blob', entries[p][1], raw=True)).hexdigest()
                            if p in entries else None)
                require(original == base.get(p), '变更文件包含本轮开始前的未提交内容')
        self.check_index(paths, parent)
        with TemporaryDirectory() as tmp:
            index = Path(tmp) / 'index'
            self.git('read-tree', parent, index=index)
            for name in paths:
                if name not in current:
                    self.git('update-index', '--force-remove', '--', name, index=index)
                    continue
                source = self.root / name
                require(source.resolve() == source and source.is_file() and source.stat().st_nlink == 1,
                        '不能交付链接或非普通文件')
                data = source.read_bytes()
                require(hashlib.sha256(data).hexdigest() == current[name], '交付期间文件已变化')
                oid = self.git('hash-object', '-w', '--stdin', data=data)
                mode = entries[name][0] if name in entries else '100644'
                self.git('update-index', '--add', '--cacheinfo', mode, oid, name, index=index)
            tree = self.git('write-tree', index=index)
        require(tree != self.git('rev-parse', parent + '^{tree}'), '本轮代码已与主分支一致')
        return tree, paths

    def export(self, tree, directory):
        data = self.git('archive', '--format=tar', tree, raw=True)
        with tarfile.open(fileobj=io.BytesIO(data)) as archive:
            require(all(entry.isfile() or entry.isdir() for entry in archive), '候选版本包含链接')
            archive.extractall(directory, filter='data')

    def commit(self, tree, parent, version):
        return self.git('-c', 'user.name=PM Orchestrator', '-c', 'user.email=pm-orchestrator@localhost',
                        'commit-tree', tree, '-p', parent, '-m', f'Deliver reviewed Trip changes (v{version})')

    def push(self, commit, parent):
        # A transport error may arrive after GitHub updated the ref. Reconcile before any retry.
        for attempt in range(2):
            try:
                self.git('push', '--no-follow-tags', self.remote, commit + ':refs/heads/main')
            except DeliveryError:
                pass
            try:
                actual = self.upstream()
            except DeliveryError as err:
                raise UncertainPush('暂时无法核实推送结果，保留已验证版本，重试将先核对远端') from err
            if actual == commit:
                return
            require(actual == parent, '远端分支已变化，已停止推送')
            if not attempt:
                time.sleep(2)
        raise DeliveryError('推送未生效，请检查远端写入权限或分支保护')

    def finish(self, commit, parent, paths):
        head = self.head()
        tracking = 'refs/remotes/origin/main'
        if self.git('for-each-ref', '--format=%(objectname)', tracking) == parent:
            self.git('update-ref', tracking, commit, parent)
        if head == parent:
            self.check_index(paths, parent)
            self.git('update-ref', 'refs/heads/main', commit, parent)
        else:
            require(head == commit, '本地主分支已变化，请核对远端提交')
            if not self.git('diff', '--cached', '--name-only', commit, '--', *paths):
                return
            self.check_index(paths, parent)
        self.git('reset', '-q', commit, '--', *paths)
