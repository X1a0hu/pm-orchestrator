"""Isolated, one-turn stdio clients for Codex App Server and Antigravity ACP."""

from __future__ import annotations

import json
import os
import selectors
import signal
import subprocess
import time
from contextlib import suppress

from pm_orchestrator.interfaces import OrchestratorError


class TransportUnavailable(Exception):
    """The primary transport failed before a task was submitted."""


class _RPC:
    def __init__(self, process, deadline, limit):
        self.process = process
        self.deadline = deadline
        self.remaining = limit
        self.serial = 0
        self.buffer = bytearray()
        self.io = selectors.DefaultSelector()
        self.io.register(process.stdout, selectors.EVENT_READ)
        os.set_blocking(process.stdin.fileno(), False)

    def _pump(self, pending=None):
        left = self.deadline - time.monotonic()
        if left <= 0 or not (ready := self.io.select(left)):
            raise TimeoutError
        for key, _ in ready:
            if key.fileobj is self.process.stdin:
                pending = pending[os.write(key.fd, pending[:4096]):]
            else:
                chunk = os.read(key.fd, 65536)
                if not chunk:
                    raise EOFError
                self.remaining -= len(chunk)
                if self.remaining < 0:
                    raise OrchestratorError("Agent RPC output limit exceeded")
                self.buffer.extend(chunk)
        return pending

    def send(self, **message):
        data = json.dumps({"jsonrpc": "2.0", **message}, ensure_ascii=False) + "\n"
        pending = memoryview(data.encode())
        self.io.register(self.process.stdin, selectors.EVENT_WRITE)
        try:
            while pending:
                pending = self._pump(pending)
        finally:
            self.io.unregister(self.process.stdin)

    def receive(self):
        while (end := self.buffer.find(b"\n")) < 0:
            self._pump()
        line = self.buffer[:end]
        del self.buffer[:end + 1]
        frame = json.loads(line)
        if not isinstance(frame, dict):
            raise ValueError("Invalid RPC response")
        return frame

    def call(self, method, params, on_event=None):
        self.serial += 1
        self.send(id=self.serial, method=method, params=params)
        while True:
            msg = self.receive()
            if "method" in msg:
                self.dispatch(msg, on_event)
                continue
            if msg.get("id") != self.serial:
                continue
            if "error" in msg:
                code = msg["error"].get("code")
                if code == -32601:
                    raise TransportUnavailable(method)
                if code == -32000 and method.startswith("session/"):
                    raise OrchestratorError("Antigravity ACP 需要登录，请在引擎设置中授权")
                raise OrchestratorError(f"Agent RPC {method} 请求失败 ({code})")
            return msg["result"]

    def dispatch(self, msg, on_event):
        method = msg["method"]
        if "id" not in msg:
            if on_event:
                on_event(method, msg.get("params") or {})
            return
        # No client filesystem/terminal capabilities or interactive approvals are granted.
        if method == "session/request_permission":
            self.send(id=msg["id"], result={"outcome": {"outcome": "cancelled"}})
        elif method in ("item/commandExecution/requestApproval", "item/fileChange/requestApproval"):
            self.send(id=msg["id"], result={"decision": "decline"})
        else:
            self.send(id=msg["id"], error={"code": -32601, "message": "Unsupported client request"})


_CLIENT = {"name": "pm_orchestrator", "version": "0.2.0"}


def _codex(rpc, root, writable, model, prompt, schema, begin, activity):
    rpc.call("initialize", {"clientInfo": _CLIENT, "capabilities": {}})
    rpc.send(method="initialized", params={})
    options = dict(cwd=str(root), ephemeral=True, approvalPolicy="never",
                   sandbox="workspace-write" if writable else "read-only")
    if model:
        options["model"] = model
    # Leave modelProvider unset: the CLI must resolve its existing provider and credentials.
    thread = rpc.call("thread/start", options)
    thread_id = thread["thread"]["id"]
    expected = "workspaceWrite" if writable else "readOnly"
    if thread["sandbox"]["type"] != expected or thread["approvalPolicy"] != "never":
        raise OrchestratorError("Codex App Server 未应用指定的沙箱或审批策略")
    final = None
    completed = None

    def event(method, params):
        nonlocal final, completed
        if params.get("threadId") != thread_id:
            return
        if method == "turn/completed":
            completed = params["turn"]
        elif method in ("item/started", "item/completed"):
            item = params["item"]
            kind = item.get("type")
            if kind == "agentMessage" and method == "item/completed":
                final = item.get("text")
            elif kind in ("commandExecution", "fileChange"):
                activity(method.replace("/", "."), "command_execution" if kind == "commandExecution" else "file_change")

    begin("app_server")
    turn = rpc.call("turn/start", {"threadId": thread_id, "outputSchema": schema,
                    "input": [{"type": "text", "text": prompt, "text_elements": []}]}, event)["turn"]
    while completed is None:
        rpc.dispatch(rpc.receive(), event)
    if completed["id"] != turn["id"] or completed["status"] != "completed" or not final:
        raise OrchestratorError("Codex App Server 未成功完成本次任务")
    return final


def _acp(rpc, root, writable, model, prompt, schema, begin, activity):
    init = rpc.call("initialize", dict(protocolVersion=1, clientCapabilities={}, clientInfo=_CLIENT))
    if init["protocolVersion"] != 1:
        raise TransportUnavailable("ACP version")
    session = rpc.call("session/new", dict(cwd=str(root), mcpServers=[]))
    sid = session["sessionId"]
    modes = session.get("modes") or {}
    available = {mode["id"] for mode in modes.get("availableModes", [])}
    mode = "accept-edits" if writable and "accept-edits" in available else "auto" if writable else "plan"
    if available and mode not in available:
        raise TransportUnavailable("ACP mode")
    if modes.get("currentModeId") != mode:
        rpc.call("session/set_mode", dict(sessionId=sid, modeId=mode))
    if model:
        rpc.call("session/set_model", dict(sessionId=sid, modelId=model))
    chunks = []

    def event(method, params):
        if method != "session/update" or params.get("sessionId") != sid:
            return
        update = params["update"]
        kind = update.get("sessionUpdate")
        if kind == "agent_message_chunk" and update["content"]["type"] == "text":
            chunks.append(update["content"]["text"])
        elif kind in ("tool_call", "tool_call_update"):
            tool = {"read": "read_file", "edit": "edit_file", "execute": "run_command"}.get(update.get("kind"), "")
            activity("item.completed" if update.get("status") == "completed" else "item.started", tool)

    text = prompt + "\nReturn only a JSON object matching this JSON Schema:\n" + json.dumps(schema, ensure_ascii=False)
    begin("acp")
    result = rpc.call("session/prompt", dict(sessionId=sid, prompt=[dict(type="text", text=text)]), event)
    if result["stopReason"] != "end_turn" or not chunks:
        raise OrchestratorError("Antigravity ACP 未成功完成本次任务")
    return "".join(chunks)


def run_primary(backend, binary, env, root, writable, model, prompt, schema, deadline, limit, activity):
    codex = backend == "codex"
    args = (["app-server", "--stdio", "-c", "agents.enabled=false"] if codex else
            ["acp", "--stdio", "--sandbox"])
    submitted = False

    def begin(transport):
        nonlocal submitted
        # Never replay a prompt after even a partial write to the agent.
        submitted = True
        rpc.deadline = deadline
        activity("turn.started", "", transport)

    try:
        with subprocess.Popen([binary, *args], cwd=root, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, start_new_session=True) as process:
            rpc = _RPC(process, min(deadline, time.monotonic() + 15), limit)
            try:
                run = _codex if codex else _acp
                output = run(rpc, root, writable, model, prompt, schema, begin, activity)
                activity("turn.completed", "")
                return output
            finally:
                rpc.io.close()
                with suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGTERM)
                    with suppress(subprocess.TimeoutExpired):
                        process.wait(timeout=.5)
                    os.killpg(process.pid, signal.SIGKILL)
    except (TransportUnavailable, EOFError, OSError, ValueError, TypeError, KeyError) as exc:
        if submitted:
            raise OrchestratorError(f"{backend} 主通道中断或超时，任务已发送，未自动重试") from exc
        raise TransportUnavailable(backend) from exc
