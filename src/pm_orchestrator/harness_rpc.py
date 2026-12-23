"""Isolated stdio clients. Only read-only discussions may reuse a native session."""

from __future__ import annotations

import json
import re
import os
import selectors
import signal
import subprocess
import time
from contextlib import contextmanager, suppress
from tempfile import TemporaryDirectory
from threading import Lock, Timer
from pathlib import Path

from pm_orchestrator import usage
from pm_orchestrator.interfaces import OrchestratorError
from pm_orchestrator.cancellation import checkpoint
from pm_orchestrator.cross_review import observe_model


class TransportUnavailable(Exception):
    """The primary transport failed before a task was submitted."""


class HarnessRateLimit(OrchestratorError):
    def __init__(self):
        super().__init__("上游请求受限（429），未自动重发")


class StagedRateLimit(HarnessRateLimit):
    """The rate-limited worker only ran in a disposable copy."""


def is_rate_limit(error):
    # Inspect only transport errors, never command output or model text.
    return bool(error and re.search(r"\b429\b|rate[_ -]?limit|too many requests|usageLimitExceeded",
                                    str(error), re.IGNORECASE))


class HarnessInterrupted(OrchestratorError):
    """A local channel closed after submission. Retrying needs a fresh checkpoint check."""

    kind = "channel_closed"
    submitted = True

    def __init__(self, backend):
        self.backend = backend
        super().__init__(f"{backend} 主通道中断，任务已发送，未自动重试")


class HarnessTimeout(OrchestratorError):
    def __init__(self, backend, kind, submitted):
        self.backend, self.kind, self.submitted = backend, kind, submitted
        label = "空闲超时" if kind == "idle" else "总时限超时"
        state = "任务已发送，未自动重试" if submitted else "任务未发送"
        super().__init__(f"{backend} {kind} timeout（{label}），{state}")


class TurnDeadline:
    """One monotonic budget shared by setup, the native turn and any pre-submit fallback."""

    def __init__(self, backend, idle_seconds, total_seconds):
        self.backend = backend
        self.idle_seconds, self.total_seconds = idle_seconds, total_seconds
        self.started = self.last_activity = time.monotonic()
        self.submitted = False

    def remaining(self):
        idle = self.last_activity + self.idle_seconds
        total = self.started + self.total_seconds
        left = min(idle, total) - time.monotonic()
        if left <= 0:
            raise HarnessTimeout(self.backend, "idle" if idle < total else "total", self.submitted)
        return left

    def progress(self):
        self.remaining()
        self.last_activity = time.monotonic()


class _RPC:
    def __init__(self, process, deadline, limit):
        self.process = process
        self.deadline = deadline
        self.remaining = limit
        self.serial = 0
        self.session = None
        self.images = []
        self.buffer = bytearray()
        self.io = selectors.DefaultSelector()
        self.io.register(process.stdout, selectors.EVENT_READ)
        os.set_blocking(process.stdin.fileno(), False)

    def _pump(self, pending=None):
        checkpoint()
        left = self.deadline.remaining()
        if not self.deadline.submitted:
            left = min(left, self.deadline.started + 15 - time.monotonic())
            if left <= 0:
                raise TransportUnavailable("RPC handshake timeout")
        ready = self.io.select(min(left, .25))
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
        self.deadline.remaining()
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
                if is_rate_limit(msg["error"]):
                    raise HarnessRateLimit()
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


_CLIENT = {"name": "pm_orchestrator", "version": "0.3.0"}


def _runtime_model(rpc, model):
    if model:
        rpc.runtime_model = usage.label(model)
    observe_model(model)


def _start_codex(rpc, root, writable, model):
    rpc.call("initialize", {"clientInfo": _CLIENT, "capabilities": {}})
    rpc.send(method="initialized", params={})
    options = dict(cwd=str(root), ephemeral=True, approvalPolicy="never",
                   sandbox="workspace-write" if writable else "read-only")
    if model:
        options["model"] = model
    # Leave modelProvider unset: the CLI must resolve its existing provider and credentials.
    thread = rpc.call("thread/start", options)
    thread_id = thread["thread"]["id"]
    _runtime_model(rpc, thread.get("model") or thread["thread"].get("model"))
    expected = "workspaceWrite" if writable else "readOnly"
    if thread["sandbox"]["type"] != expected or thread["approvalPolicy"] != "never":
        raise OrchestratorError("Codex App Server 未应用指定的沙箱或审批策略")
    return thread_id


def command_activity(item: dict) -> str:
    """Expose a fixed action label only. Command lines, paths and output remain private."""
    actions = item.get("commandActions")
    if isinstance(actions, list) and actions:
        kinds = [a.get("type") for a in actions if isinstance(a, dict)]
        if "search" in kinds:
            return "search_files"
        if "read" in kinds:
            return "read_file"
        if "listFiles" in kinds:
            return "list_files"
    command = item.get("command")
    if isinstance(command, str):
        # Recognize only the executable at the start of a simple command.
        prefix = re.sub(r"^(?:/\S*/)?(?:ba|z)?sh\s+-[lc]+\s+['\"]?", "", command.strip())
        if re.match(r"^(?:[.\w/-]+/)?(?:pytest|python[.\d]*\s+-m\s+(?:pytest|unittest)|"
                    r"(?:npm|pnpm|yarn)\s+(?:run\s+)?test|node\s+--test)(?:\s|$|['\"])", prefix):
            return "test_command"
        if re.match(r"^(?:npm|pnpm|yarn)\s+(?:run\s+)?build(?:\s|$|['\"])", prefix):
            return "build_command"
    return "command_execution"


def _codex(rpc, root, writable, model, prompt, schema, begin, activity, effort, service_tier, call):
    thread_id = rpc.session = rpc.session or _start_codex(rpc, root, writable, model)
    final = None
    completed = None
    updates = {}

    def event(method, params):
        nonlocal final, completed
        if params.get("threadId") != thread_id:
            return
        if method == "model/rerouted":
            _runtime_model(rpc, params.get("toModel"))
        elif method == "thread/tokenUsage/updated":
            # Several updates can arrive for a single turn, even before turn/start
            # returns. Retain only counters for the final update of each turn.
            payload = params.get("tokenUsage")
            turn_id = params.get("turnId", "")
            if isinstance(payload, dict) and isinstance(turn_id, str):
                prior = updates.get(turn_id)
                total, last = usage.counters(payload.get("total")), usage.counters(payload.get("last"))
                # With several internal requests, last alone cannot represent a
                # whole turn. A duplicated notification is still one sample.
                multiple = prior is not None and (prior[2] or prior[:2] != (total, last))
                updates[turn_id] = total, last, multiple
        elif method == "error" and is_rate_limit(params.get("error")):
            if params.get("willRetry"):
                activity("turn.rate_limited")
            else:
                raise HarnessRateLimit()
        elif method == "turn/completed":
            completed = params["turn"]
        elif method in ("item/agentMessage/delta", "item/reasoning/summaryTextDelta", "item/reasoning/textDelta",
                        "item/commandExecution/outputDelta", "item/fileChange/outputDelta", "item/plan/delta"):
            if isinstance(params.get("delta"), str) and params["delta"]:
                activity("turn.progress")
        elif method in ("item/started", "item/completed"):
            item = params["item"]
            kind = item.get("type")
            if kind == "agentMessage" and method == "item/completed":
                final = item.get("text")
            elif kind in ("commandExecution", "fileChange"):
                tool = command_activity(item) if kind == "commandExecution" else "file_change"
                activity(method.replace("/", "."), tool)
            elif kind in ("reasoning", "mcpToolCall", "webSearch", "plan"):
                activity("turn.progress")

    params = {"threadId": thread_id, "outputSchema": schema,
              "input": [{"type": "text", "text": prompt, "text_elements": []},
                        *[dict(type="image", url=f"data:{a.mime};base64,{a.data}") for a in rpc.images]]}
    if effort:
        params["effort"] = effort
    if service_tier:
        params["serviceTierForTurn"] = service_tier
    begin("app_server")
    turn = rpc.call("turn/start", params, event)["turn"]
    while completed is None:
        rpc.dispatch(rpc.receive(), event)
    # Codex reports a thread-wide cumulative total. On a reused session subtract
    # only a known immediate predecessor. A missing baseline cannot be assumed zero.
    total, last, multiple = updates.get(turn["id"], updates.get("", ({}, {}, False)))
    # If a cumulative series loses its baseline, the last request alone does
    # not prove whole-turn usage. Resume counting on the next comparable turn.
    single_request = last if not total and not multiple else {}
    previous = getattr(rpc, "usage_total", {})
    rpc.usage_total = total
    if call.session_reused:
        total = {k: v - previous[k] for k, v in total.items() if k in previous and v >= previous[k]}
        if total.get("cached_input_tokens", 0) > total.get("input_tokens", 0):
            total.pop("cached_input_tokens", None)
    if completed.get("id") == turn["id"]:
        call.counts = usage.counters(completed.get("usage")) or total or single_request
    if is_rate_limit(completed.get("error")):
        raise HarnessRateLimit()
    if completed["id"] != turn["id"] or completed["status"] != "completed" or not final:
        raise OrchestratorError("Codex App Server 未成功完成本次任务")
    return final


def _start_acp(rpc, root, writable, model, effort):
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
        chosen = rpc.call("session/set_model", dict(sessionId=sid, modelId=model)) or {}
        _runtime_model(rpc, chosen.get("currentModelId") or chosen.get("modelId"))
    else:
        _runtime_model(rpc, (session.get("models") or {}).get("currentModelId"))
    if effort:
        option = next((o for o in session.get("configOptions") or []
                       if o.get("category") == "thought_level" or o.get("id") in
                       {"effort", "reasoning_effort", "thought_level"}), None)
        if not option or effort not in {o.get("value") for o in option.get("options", [])}:
            raise TransportUnavailable("ACP effort")
        rpc.call("session/set_config_option", dict(sessionId=sid, configId=option["id"], value=effort))
    return sid


def antigravity_prompt(prompt, schema):
    return prompt + "\nReturn only a JSON object matching this JSON Schema:\n" + json.dumps(schema, ensure_ascii=False)


def _acp(rpc, root, writable, model, prompt, schema, begin, activity, effort, service_tier, call):
    sid = rpc.session = rpc.session or _start_acp(rpc, root, writable, model, effort)
    chunks = []

    def event(method, params):
        if method != "session/update" or params.get("sessionId") != sid:
            return
        update = params["update"]
        kind = update.get("sessionUpdate")
        if kind == "current_model_update":
            _runtime_model(rpc, update.get("currentModelId"))
        if kind in ("agent_message_chunk", "agent_thought_chunk") and update["content"]["type"] == "text":
            text = update["content"]["text"]
            if isinstance(text, str) and text:
                activity("turn.progress")
                if kind == "agent_message_chunk":
                    chunks.append(text)
        elif kind in ("tool_call", "tool_call_update"):
            # ACP can stream progress as ordinary assistant messages. A JSON
            # example sent before a tool ran is never the final answer.
            if kind == "tool_call":
                chunks.clear()
            tool = {"read": "read_file", "edit": "edit_file", "execute": "run_command"}.get(update.get("kind"), "")
            activity("item.completed" if update.get("status") == "completed" else "item.started", tool)

    text = antigravity_prompt(prompt, schema)
    begin("acp")
    inputs = [dict(type="text", text=text), *[dict(type="image", data=a.data, mimeType=a.mime) for a in rpc.images]]
    result = rpc.call("session/prompt", dict(sessionId=sid, prompt=inputs), event)
    # A usage_update notification's used/size describe context occupancy, not
    # billed tokens. Only the session/prompt result can attest this turn's usage.
    call.counts = usage.counters(result.get("usage") or result.get("usageMetadata"))
    if result["stopReason"] != "end_turn":
        raise OrchestratorError("Antigravity ACP 未成功完成本次任务")
    # A completed but empty final message is invalid structured output.
    # Let the schema validator classify it separately from a transport error.
    return "".join(chunks)


def _close(rpc):
    rpc.io.close()
    with rpc.process as process, suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGTERM)
        with suppress(subprocess.TimeoutExpired):
            process.wait(timeout=.5)
        os.killpg(process.pid, signal.SIGKILL)
    if rpc.temp:
        rpc.temp.cleanup()


class DiscussionSessions:
    """Lease an idle RPC exclusively; forget invalid, idle or overlong contexts."""

    def __init__(self):
        self.lock = Lock()
        self.idle = {}

    def take(self, key):
        with self.lock:
            entry = self.idle.pop(key, None)
        if entry:
            rpc, timer = entry
            timer.cancel()
            if rpc.process.poll() is None:
                return rpc
            _close(rpc)

    def discard(self, key, expected):
        with self.lock:
            if self.idle.get(key, (None,))[0] != expected:
                return
            rpc, timer = self.idle.pop(key)
        timer.cancel()
        _close(rpc)

    def put(self, key, rpc):
        timer = Timer(300, self.discard, (key, rpc))
        timer.daemon = True
        with self.lock:
            self.idle[key] = (rpc, timer)
            timer.start()
            oldest = next(iter(self.idle))
            evict = self.idle[oldest][0] if len(self.idle) > 8 else None
        if evict:
            self.discard(oldest, evict)

    def close(self, pid=None):
        with self.lock:
            entries = list(self.idle.items())
        for key, (rpc, _) in entries:
            if pid is None or key[0] == pid:
                self.discard(key, rpc)


@contextmanager
def _connection(args, env, root, deadline, limit, lease):
    rpc = lease[0].take(lease[1]) if lease else None
    if not rpc:
        temp = TemporaryDirectory(prefix="pm-dialog-") if lease else None
        cwd = Path(temp.name) if temp else root
        process = subprocess.Popen(args, cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.DEVNULL, start_new_session=True)
        rpc = _RPC(process, deadline, limit)
        rpc.temp, rpc.root, rpc.turns = temp, cwd, 0
    else:
        rpc.deadline = deadline
    rpc.remaining = limit
    rpc.turns += 1
    try:
        yield rpc
    except BaseException:
        _close(rpc)
        raise
    else:
        rpc.images = []
        if lease and rpc.turns < 12 and not any(rpc.root.iterdir()):
            lease[0].put(lease[1], rpc)
        else:
            _close(rpc)


def run_primary(backend, binary, env, root, writable, model, prompt, schema, deadline, limit, activity,
                *, lease=None, images=(), effort=None, service_tier=None, usage_call=None):
    codex = backend == "codex"
    call = usage_call or usage.Call()
    args = (["app-server", "--stdio", "-c", "agents.enabled=false"] if codex else
            ["acp", "--stdio", "--sandbox"])
    if lease and codex:
        args.extend(["-c", "features.shell_tool=false", "-c", "mcp_servers={}"])
    def begin(transport):
        # Never replay a prompt after even a partial write to the agent.
        deadline.submitted = True
        activity("turn.started", "", transport)

    try:
        with _connection([binary, *args], env, root, deadline, limit, lease) as rpc:
            rpc.images = images
            run = _codex if codex else _acp
            call.session_reused = rpc.session is not None
            try:
                output = run(rpc, rpc.root, writable, model, prompt, schema, begin, activity, effort, service_tier, call)
            finally:
                if deadline.submitted:
                    call.runtime_model = getattr(rpc, "runtime_model", "")
                else:
                    call.session_reused = None
            activity("turn.completed", "")
            return output
    except (TransportUnavailable, EOFError, OSError, ValueError, TypeError, KeyError) as exc:
        if deadline.submitted:
            raise HarnessInterrupted(backend) from exc
        raise TransportUnavailable(backend) from exc
