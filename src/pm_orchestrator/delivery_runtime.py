"""Switch a single preconfigured Trip systemd unit to an immutable Git revision."""
from __future__ import annotations

import os
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory
import time
from uuid import uuid4

import httpx

from pm_orchestrator.cancellation import checkpoint
from pm_orchestrator.delivery_git import DeliveryError, require

LOCAL = 'http://127.0.0.1:8766'
PUBLIC = 'https://trip.chosen1.cv'
UNIT = 'travel-planning-agent-web.service'
STATIC = Path('src/travel_agent/web/static')


class Runtime:
    def __init__(self, config):
        self.root, self.workspace = config.releases, config.workspace

    def current(self):
        target = (self.root / 'current').resolve(strict=True)
        require(target.parent == self.root and re.fullmatch('[0-9a-f]{40}', target.name),
                '当前上线版本无效，请检查服务配置')
        return target.name

    def prepare(self, repo, commit):
        require(re.fullmatch('[0-9a-f]{40}', commit), '版本标识无效')
        release = self.root / commit
        if release.exists():
            require(not release.is_symlink() and (release / 'runtime.conf').is_file(), '版本目录不完整')
            return
        with TemporaryDirectory(dir=self.root) as tmp:
            staged = Path(tmp) / 'release'
            repo.export(commit, staged)
            # Only the serving copy can see these paths. Never put secrets in a test tree.
            for name in ('.env', 'config', 'data'):
                path = staged / name
                if path.is_dir():
                    shutil.rmtree(path)
                path.symlink_to(self.workspace / name)
            (staged / STATIC / f'pm-version-{commit}.txt').write_text(commit)
            (staged / 'runtime.conf').write_text(
                f'PYTHONPATH={release}/src\nPYTHONDONTWRITEBYTECODE=1\n')
            staged.rename(release)

    def point(self, commit):
        link = self.root / ('.current-' + uuid4().hex)
        link.symlink_to(self.root / commit)
        os.replace(link, self.root / 'current')

    def activate(self, commit):
        self.point(commit)
        subprocess.run(['systemctl', '--user', 'restart', UNIT], check=True, capture_output=True, timeout=100)

    def wait_idle(self):
        idle = 0
        for _ in range(60):
            checkpoint()
            try:
                status = httpx.get(LOCAL + '/api/status', trust_env=False, timeout=3).raise_for_status().json()
                # Older installations have no counter. Check open streams as well.
                sockets = subprocess.check_output(
                    ['ss', '-ntH', 'state', 'established', '( sport = :8766 )'], timeout=5)
                idle = idle + 1 if not status.get('active_runs') and not sockets.strip() else 0
                if idle >= 2:
                    return
            except (httpx.HTTPError, ValueError):
                idle = 0
            time.sleep(2)
        raise DeliveryError('Trip 仍有运行中的请求或状态接口不可用，已保留原版本')

    def verify(self, commit):
        index = (self.root / commit / STATIC / 'index.html').read_bytes()
        for base in (LOCAL, PUBLIC):
            with httpx.Client(base_url=base, trust_env=False, timeout=5) as client:
                deadline = time.monotonic() + (115 if base == LOCAL else 45)
                while True:
                    try:
                        query = {'v': commit}
                        status = client.get('/api/status', params=query).raise_for_status().json()
                        if (status.get('ready') is True and status.get('runtime_version')
                                and client.get(f'/static/pm-version-{commit}.txt').raise_for_status().text == commit
                                and client.get('/', params=query).raise_for_status().content == index):
                            break
                    except (ValueError, httpx.HTTPError):
                        pass
                    if time.monotonic() >= deadline:
                        side = '本机' if base == LOCAL else '公网'
                        raise DeliveryError(f'{side}健康检查或版本校验未通过')
                    time.sleep(1)
