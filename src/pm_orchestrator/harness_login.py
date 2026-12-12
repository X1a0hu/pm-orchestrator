"""Short-lived browser handoffs to the installed CLIs' own sign-in commands."""

import asyncio
import os
import re
import secrets
import signal
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from fastapi import HTTPException
from pydantic import SecretStr

from pm_orchestrator.harnesses import _binary, _env
from pm_orchestrator.models import StrictModel


class LoginRequest(StrictModel):
    action: Literal['start', 'status', 'submit', 'cancel']
    flow_id: str = ''
    code: SecretStr | None = None


@dataclass
class _Flow:
    id: str
    process: asyncio.subprocess.Process
    expiry: asyncio.TimerHandle
    submitted: bool = False


async def _challenge(backend, stream):
    # Never relay general CLI output: it can contain credentials or local configuration.
    raw = bytearray()
    while len(raw) < 32768 and (chunk := await stream.read(4096)):
        raw.extend(chunk)
        text = re.sub(r'\x1b\[[0-9;?]*[a-zA-Z]', '', raw.decode(errors='replace'))
        if backend == 'codex':
            url = 'https://auth.openai.com/codex/device'
            if url not in text:
                continue
            match = re.search(r'(?m)^[ \t]*([A-Z0-9]{3,8}-[A-Z0-9]{3,8})[ \t]*\r?\n', text.split(url, 1)[1])
            if match:
                return {'url': url, 'device_code': match[1]}
        else:
            match = re.search(r'https://accounts\.google\.com/[^\s]+(?=\s)', text)
            if match and urlsplit(match[0]).path in ('/o/oauth2/auth', '/o/oauth2/v2/auth'):
                return {'url': match[0]}
    raise HTTPException(502, '未获取到官方授权地址，请检查 CLI 版本和服务器网络')


async def _stop(process):
    if process.returncode is None:
        with suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
    await process.wait()


class HarnessLogins:
    def __init__(self):
        self._flows: dict[str, _Flow] = {}
        self._lock = asyncio.Lock()

    async def _expire(self, backend, flow_id):
        async with self._lock:
            flow = self._flows.get(backend)
            if flow and flow.id == flow_id:
                self._flows.pop(backend)
                await _stop(flow.process)

    async def close(self):
        async with self._lock:
            for flow in self._flows.values():
                flow.expiry.cancel()
                await _stop(flow.process)
            self._flows.clear()

    async def _start(self, backend):
        binary = _binary(backend)
        if not binary:
            raise HTTPException(409, '服务器未安装对应的 CLI')
        cmd = '--device-auth' if backend == 'codex' else '--no-browser'
        try:
            process = await asyncio.create_subprocess_exec(
                binary, 'login', cmd, cwd=Path.home(), env=_env(backend), start_new_session=True,
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        except OSError as exc:
            raise HTTPException(502, '无法启动登录程序') from exc
        try:
            challenge = await asyncio.wait_for(_challenge(backend, process.stdout), 20)
        except BaseException as exc:
            await _stop(process)
            if isinstance(exc, TimeoutError):
                raise HTTPException(504, '授权请求超时，请稍后重试') from exc
            raise
        flow_id = secrets.token_urlsafe(24)
        timer = asyncio.get_running_loop().call_later(
            900, lambda: asyncio.create_task(self._expire(backend, flow_id)))
        self._flows[backend] = _Flow(flow_id, process, timer)
        return {'state': 'pending', 'flow_id': flow_id, **challenge}

    async def handle(self, backend, body: LoginRequest):
        async with self._lock:
            flow = self._flows.get(backend)
            if body.action == 'start':
                if flow:
                    if flow.process.returncode is None:
                        raise HTTPException(409, '已有登录请求，请在原窗口完成或取消')
                    flow.expiry.cancel()
                    self._flows.pop(backend)
                return await self._start(backend)
            if not flow or not secrets.compare_digest(flow.id.encode(), body.flow_id.encode()):
                raise HTTPException(410, '登录请求已失效，请重新登录')
            process = flow.process
            if body.action == 'cancel':
                flow.expiry.cancel()
                self._flows.pop(backend)
                await _stop(process)
                return {'state': 'cancelled'}
            if body.action == 'submit' and process.returncode is None:
                code = body.code.get_secret_value().strip() if body.code else ''
                if (backend != 'antigravity' or flow.submitted or not 1 <= len(code) <= 4096
                        or any(c.isspace() or not c.isprintable() for c in code)):
                    raise HTTPException(400, '无效的授权码或登录状态')
                flow.submitted = True
                with suppress(ConnectionError):
                    process.stdin.write((code + '\n').encode())
                    await process.stdin.drain()
            if process.returncode is None:
                return {'state': 'pending'}
            return {'state': 'success' if process.returncode == 0 else 'failed'}
