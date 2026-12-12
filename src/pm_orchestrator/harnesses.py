"""Live backend discovery, isolated CLI execution and host-side attestation."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import secrets
import selectors
import shutil
import signal
import stat
import subprocess
import sys
import time
import tomllib
from contextlib import suppress
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from threading import Lock
from typing import Any, Callable, Literal
from urllib.parse import urlsplit

import httpx
from pydantic import Field, ValidationError

from pm_orchestrator import models as m
from pm_orchestrator.cancellation import checkpoint
from pm_orchestrator.agent_runner import AgentRunner, _ExecutionReport, _json, _messages, _phase_for
from pm_orchestrator.harness_rpc import TransportUnavailable, run_primary
from pm_orchestrator.interfaces import OrchestratorError, PolicyViolationError, ToolCallRequest
from pm_orchestrator.llm import OpenAICompatibleClient, OpenAIConfig, _parse_json
from pm_orchestrator.models import CustomAPIConfigView, HarnessBackend, HarnessStatus, Phase
from pm_orchestrator.workspace import (
    WorkspaceManager, _IGNORED, _PROTECTED, _linked, _path_key, _sensitive, _walk_error, normalize_relative,
)

CUSTOM_API_PRESETS = {
    "deepseek": dict(base_url="https://api.deepseek.com/v1", default_model="deepseek-chat"),
    "openrouter": dict(base_url="https://openrouter.ai/api/v1", default_model="deepseek/deepseek-chat"),
    "siliconflow": dict(base_url="https://api.siliconflow.cn/v1", default_model="deepseek-ai/DeepSeek-V3"),
    "openai": dict(base_url=None, default_model="gpt-4.1-mini"),
    "custom": dict(base_url=None, default_model="deepseek-chat"),
}


def mask_api_key(key: str) -> str:
    return ("sk-****" + key[-4:] if len(key) > 8 else "****") if key else ""


class CustomAPIConfigStore:
    def __init__(self, config_root: Path | str, settings_file: Path | str | None = None):
        self.path = Path(config_root) / ".pm-agent" / "custom_api.json"
        self.settings_file = settings_file or Path(config_root) / ".env"

    def _read(self):
        if _linked(self.path.parent) or _linked(self.path):
            raise OrchestratorError("API 配置不允许使用链接")
        if not self.path.exists():
            return {}
        if not self.path.is_file() or self.path.stat().st_nlink != 1:
            raise OrchestratorError("无效的 API 配置文件")
        data = json.loads(self.path.read_text())
        if not isinstance(data, dict):
            raise OrchestratorError("无效的 API 配置")
        return data

    def resolve(self) -> OpenAIConfig:
        data = self._read()
        data.pop("preset", None)
        if (data.get("api_key") or "").strip():
            return OpenAIConfig(**data)
        return OpenAIConfig.from_env(self.settings_file)

    def view(self) -> CustomAPIConfigView:
        saved = self._read()
        try:
            config = self.resolve()
        except OrchestratorError:
            return CustomAPIConfigView(configured=False, **{k: saved[k] for k in
                ("preset", "base_url", "model", "timeout_seconds") if k in saved})
        return CustomAPIConfigView(configured=True, preset=saved.get("preset", "custom"),
            base_url=config.base_url, model=config.model, timeout_seconds=config.timeout_seconds,
            masked_api_key=mask_api_key(config.api_key))

    def update(self, *, preset=None, base_url=None, model=None, api_key=None, timeout_seconds=None):
        old = self._read()
        preset = preset or old.get("preset", "custom")
        if preset not in CUSTOM_API_PRESETS:
            raise OrchestratorError("未知 API 预设")
        defaults = CUSTOM_API_PRESETS[preset]
        previous = old if old.get("preset") == preset else {}
        url = base_url or previous.get("base_url", defaults["base_url"])
        if url:
            parsed = urlsplit(url)
            if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username is not None or parsed.query or parsed.fragment:
                raise OrchestratorError("请使用不含凭据的 HTTP(S) API 地址")
        data = dict(preset=preset, api_key=(api_key or "").strip() or old.get("api_key", ""), base_url=url,
                    model=model or previous.get("model", defaults["default_model"]),
                    timeout_seconds=old.get("timeout_seconds", 90.) if timeout_seconds is None else timeout_seconds)
        if data["timeout_seconds"] <= 0 or not data["model"].strip():
            raise OrchestratorError("无效的模型或超时设置")
        encoded = json.dumps(data, allow_nan=False)
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=self.path.parent, delete_on_close=False) as tmp:
            os.fchmod(tmp.fileno(), 0o600)
            tmp.write(encoded.encode())
            tmp.close()
            os.replace(tmp.name, self.path)
        return self.view()


def _codex_home() -> Path:
    return Path(os.getenv("PM_CODEX_HOME") or os.getenv("CODEX_HOME") or (Path.home() / ".codex")).expanduser()


def _codex_settings(home: Path) -> tuple[str, str, dict]:
    cfg_path = home / "config.toml"
    try:
        data = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError, UnicodeError):
        return "", "", {}
    model = str(data.get("model") or "").strip()
    provider_id = str(data.get("model_provider") or "").strip()
    providers = data.get("model_providers")
    provider = providers.get(provider_id) if provider_id and isinstance(providers, dict) else None
    return model, provider_id, provider if isinstance(provider, dict) else {}


def _is_sub2api(provider_id: str, provider: dict) -> bool:
    url = str(provider.get("base_url") or "")
    host = urlsplit(url).hostname or ""
    return host.startswith("sub.") or any("sub2api" in value.lower()
                                         for value in (provider_id, url, str(provider.get("name", ""))))


def _codex_custom_provider(home: Path) -> tuple[bool, str, str, str | None]:
    model, provider_id, provider = _codex_settings(home)
    if not provider:
        return False, model, "", None
    env_key = str(provider.get("env_key") or "").strip() or None
    ready = (
        bool(str(provider.get("experimental_bearer_token") or "").strip())
        or provider.get("requires_openai_auth") is False
        or bool(env_key and os.getenv(env_key, "").strip())
    )
    base_url = str(provider.get("base_url") or "").strip()
    host = urlsplit(base_url).hostname or ""
    raw_name = str(provider.get("name") or provider_id).strip()
    if _is_sub2api(provider_id, provider):
        label = f"sub2api · {host}" if host else "sub2api"
    else:
        label = f"{raw_name} · {host}" if host and host not in raw_name else raw_name
    return ready, model, label, env_key


def _env(backend):
    keep = {"HOME", "USER", "LANG", "LC_ALL", "TMPDIR", "VIRTUAL_ENV", "XDG_CONFIG_HOME"}
    env = {k: v for k, v in os.environ.items() if k in keep}
    env["PATH"] = os.pathsep.join(filter(None, [str(Path.home() / ".local/bin"),
                                               str(Path.home() / ".codex/packages/standalone/current/bin"),
                                               os.getenv("PATH")]))
    if backend == HarnessBackend.CODEX:
        if home := os.getenv("PM_CODEX_HOME") or os.getenv("CODEX_HOME"):
            env["CODEX_HOME"] = home
        _, _, _, env_key = _codex_custom_provider(_codex_home())
        if env_key and not env_key.upper().startswith(("PROD_", "PM_AUTH_")) and (val := os.getenv(env_key)):
            env[env_key] = val
    elif key := os.getenv("GEMINI_API_KEY"):
        env["GEMINI_API_KEY"] = key
    return env


def _binary(backend):
    explicit = os.getenv(f"PM_{backend.upper()}_BIN")
    search_path = _env(backend)["PATH"]
    candidates = [explicit] if explicit else (["codex"] if backend == "codex" else ["agy", "antigravity"])
    for name in candidates:
        if name and (path := shutil.which(os.path.expanduser(name), path=search_path)):
            return os.path.abspath(path)
    if backend != "codex" and not explicit:
        found = sorted(Path.home().glob(".t3/tools/antigravity-acp/*/versions/*/antigravity"),
                       key=lambda p: p.stat().st_mtime, reverse=True)
        for item in found:
            if item.is_file() and os.access(item, os.X_OK):
                return str(item.resolve())
    return None


def _sdk_available():
    try:
        return importlib.util.find_spec("google.antigravity") is not None
    except (ImportError, ValueError):
        return False


def _probe(backend, path, *args):
    try:
        result = subprocess.run([path, *args], env=_env(backend), stdin=subprocess.DEVNULL,
                                capture_output=True, timeout=3, text=True, errors="replace")
        return result.returncode == 0, (result.stdout + result.stderr).strip()
    except (OSError, subprocess.TimeoutExpired):
        return False, ""


class Sub2APICatalog:
    """Fetch on every request. Only reuse a result on failure for the same provider and credential."""

    def __init__(self):
        self._lock = Lock()
        self._last: tuple[bytes, list[str]] | None = None

    def refresh(self) -> dict | None:
        _, provider_id, provider = _codex_settings(_codex_home())
        if not _is_sub2api(provider_id, provider):
            return None
        base = urlsplit(str(provider.get("base_url") or "").strip())
        if (base.scheme not in ("http", "https") or not base.hostname or base.username is not None
                or base.query or base.fragment):
            raise ValueError("Invalid sub2api base URL")
        path = base.path.rstrip("/")
        if not path.endswith("/v1"):
            path += "/v1"
        url = base._replace(path=path + "/models").geturl()
        env_key = str(provider.get("env_key") or "").strip()
        if env_key.upper().startswith(("PROD_", "PM_AUTH_")):
            raise ValueError("Protected environment variable")
        token = (os.getenv(env_key, "") if env_key else str(provider.get("experimental_bearer_token") or "")).strip()
        if not token:
            raise ValueError("Missing sub2api credential")
        identity = hashlib.sha256(f"{url}\0{token}".encode()).digest()
        with self._lock:
            try:
                response = httpx.get(url, headers={"Authorization": f"Bearer {token}", "Cache-Control": "no-cache"},
                                     follow_redirects=False, timeout=6)
                response.raise_for_status()
                body = response.json()
                rows = body.get("data") if isinstance(body, dict) else None
                if not isinstance(rows, list) or body.get("error"):
                    raise ValueError("Invalid model catalog")
                ids = []
                for row in rows:
                    model = row.get("id") if isinstance(row, dict) else None
                    if (not isinstance(model, str) or not model.strip() or not model.isprintable()
                            or len(model) > 256 or model.startswith("-") or token in model):
                        raise ValueError("Invalid model identifier")
                    ids.append(model)
                models = list(dict.fromkeys(ids))
            except (httpx.HTTPError, ValueError):
                if self._last is None or self._last[0] != identity:
                    raise
                return {"models": self._last[1], "source": "sub2api", "stale": True}
            self._last = identity, models
            return {"models": models, "source": "sub2api", "stale": False}


def list_harness_models(backend: HarnessBackend, config: OpenAIConfig | None = None) -> list[str]:
    if backend == HarnessBackend.CUSTOM_API:
        if not config:
            return []
        with OpenAICompatibleClient(config.model_copy(update={"timeout_seconds": 6, "max_retries": 0})).client as client:
            models = [m.id for m in client.models.list().data if config.api_key not in m.id]
    else:
        path = _binary(backend)
        if not path:
            return []
        args = ["debug", "models"] if backend == HarnessBackend.CODEX else ["models"]
        result = subprocess.run([path, *args], env=_env(backend), cwd=Path.home(), stdin=subprocess.DEVNULL,
                                capture_output=True, timeout=8, text=True, errors="replace")
        if result.returncode:
            raise OrchestratorError("Model discovery failed")
        if backend == HarnessBackend.CODEX:
            models = [m.get("slug") for m in json.loads(result.stdout)["models"] if m.get("visibility") != "hide"]
        else:
            text = re.sub(r"\x1b\[[0-9;?]*[a-zA-Z]", "", result.stdout)
            models = re.findall(r"(?m)^\s*[*•-]?\s*([\w.]+(?:[-/:][\w.]+)+)(?=\s|$)", text)
    return list(dict.fromkeys(m for m in models if isinstance(m, str) and 0 < len(m) <= 256
                              and m.isprintable() and not m.startswith("-")))[:500]


def codex_sandbox() -> bool | None:
    binary = _binary("codex")
    if not binary or not sys.platform.startswith("linux"):
        return None
    # Newer CLIs select the host platform; "linux" would become the command to run.
    ok, help_text = _probe("codex", binary, "sandbox", "--help")
    if not ok:
        return False
    platform_args = ["linux"] if re.search(r"(?m)^\s*linux(?:\s|$)", help_text) else []
    with TemporaryDirectory(prefix="pm-check-") as folder:
        nonce = secrets.token_hex(16)
        (Path(folder) / "input").write_text(nonce)
        try:
            result = subprocess.run([binary, "sandbox", *platform_args, "-c", 'sandbox_mode="workspace-write"',
                "--", "/bin/sh", "-c", "cat input > output"], cwd=folder, env=_env("codex"),
                stdin=subprocess.DEVNULL, capture_output=True, timeout=6)
            return result.returncode == 0 and (Path(folder) / "output").read_text() == nonce
        except (OSError, subprocess.TimeoutExpired):
            return False


def probe_codex() -> HarnessStatus:
    path = _binary("codex")
    status = HarnessStatus(backend="codex", display_name="Codex", available=bool(path), authenticated=False,
                           binary_path=path, detail="未检测到 Codex CLI")
    if path:
        ok, version = _probe("codex", path, "--version")
        status.version = version[:100] if ok else ""
        custom_ready, custom_model, custom_label, _ = _codex_custom_provider(_codex_home())
        if custom_model:
            status.default_model = custom_model
        ok, message = _probe("codex", path, "login", "status")
        oauth_ready = ok and "not logged in" not in message.lower()
        status.authenticated = oauth_ready or custom_ready
        if custom_ready:
            status.detail = f"已接入自定义网关 ({custom_label})" + (f" · 默认模型 {custom_model}" if custom_model else "")
        else:
            status.detail = "" if status.authenticated else "已安装 Codex CLI，请在终端执行 codex login 登录或配置 config.toml"
    return status


def probe_antigravity() -> HarnessStatus:
    path = _binary("antigravity")
    available = bool(path) or _sdk_available()
    auth = bool(os.getenv("GEMINI_API_KEY"))
    version = ""
    if path:
        ok, output = _probe("antigravity", path, "--version")
        version = output[:100] if ok else ""
        if not auth:
            ok, message = _probe("antigravity", path, "login", "--status")
            auth = ok and not any(s in message.lower() for s in ("not logged", "not signed", "unauthenticated"))
            if not auth and (ok or "unknown flag" in message.lower()):
                ok, message = _probe("antigravity", path, "usage", "--output-format", "json")
                auth = ok and bool(message) and not any(s in message.lower() for s in ("not logged", "unauthenticated", '"error"'))
    detail = "" if auth else "请执行 agy 登录或设置 GEMINI_API_KEY"
    return HarnessStatus(backend="antigravity", display_name="Antigravity", binary_path=path, version=version,
        authenticated=available and auth, available=available, detail=detail if available else
        "未检测到 agy CLI（可通过官方安装包安装并在终端执行 agy 完成首次登录）")


def probe_all_harnesses(config_root: Path | str = ".", settings_file=None) -> list[HarnessStatus]:
    view = CustomAPIConfigStore(config_root, settings_file).view()
    return [probe_codex(), probe_antigravity(), HarnessStatus(backend="custom_api", display_name="Custom API",
            available=True, authenticated=view.configured, default_model=view.model,
            detail="已配置（未联网验证）" if view.configured else "请配置 API Key")]


def _files(root: Path, *, reject: bool):
    if _linked(root) or not root.is_dir():
        raise PolicyViolationError("Invalid staging root")
    for directory, dirs, files in os.walk(root, onerror=_walk_error):
        for name in dirs[:] + files:
            path = Path(directory) / name
            relative = path.relative_to(root).as_posix()
            info = path.lstat()
            directory_entry = name in dirs
            unsafe = (_linked(path) or _path_key(name) in _IGNORED | _PROTECTED or _sensitive(relative)
                      or (name.lower().startswith(".env") and name.lower() not in
                          {".env.example", ".env.sample", ".env.template"})
                      or (not directory_entry and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1)))
            if unsafe:
                if reject:
                    raise PolicyViolationError(f"Forbidden staging entry: {relative}")
                if directory_entry:
                    dirs.remove(name)
                continue
            if not directory_entry:
                if normalize_relative(relative) != relative:
                    raise PolicyViolationError("Ambiguous staging path")
                yield relative, path, stat.S_IMODE(info.st_mode)


class StagingWorkspace:
    def __init__(self, workspace: WorkspaceManager):
        self.workspace = workspace
        self.staging_before = {}

    def __enter__(self):
        self.temp = TemporaryDirectory(prefix="pm-stage-")
        self.root = Path(self.temp.name)
        try:
            with self.workspace.lock:
                for name, source, mode in _files(Path(self.workspace.root_path), reject=False):
                    target = self.root / name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(source, target)
                    with target.open("rb") as stream:
                        self.staging_before[name] = hashlib.file_digest(stream, "sha256").hexdigest()
                    target.chmod(mode & 0o777)
            return self
        except BaseException:
            self.temp.cleanup()
            raise

    def __exit__(self, *args):
        self.temp.cleanup()


class PromotionGate:
    @staticmethod
    def promote(staging_root: Path, staging_before: dict[str, str], real_workspace: WorkspaceManager,
                real_base_files: dict[str, str], order: m.WorkOrder, spec: m.UnifiedSpec, phase: Phase):
        after, writes = {}, {}
        for name, path, mode in _files(staging_root, reject=True):
            data = path.read_bytes()
            after[name] = hashlib.sha256(data).hexdigest()
            if staging_before.get(name) != after[name]:
                try:
                    writes[name] = (data.decode("utf-8"), mode)
                except UnicodeDecodeError:
                    raise PolicyViolationError(f"Only UTF-8 edits can be promoted: {name}") from None
        deleted = staging_before.keys() - after.keys()
        changed = sorted(writes.keys() | deleted)
        if not changed:
            return []
        if not order.write_scope or phase == Phase.RELEASE:
            raise PolicyViolationError("Read-only order changed staging files")
        if phase == Phase.VERIFICATION and deleted:
            raise PolicyViolationError("Verification phase may not delete workspace files")
        permissions = dict(write_scope=order.write_scope, shared_file_owners=spec.shared_file_owners,
                           instance_id=order.instance_id)
        with real_workspace.lock:
            current = real_workspace.capture_file_hashes()
            targets = {}
            for name in changed:
                if current.get(name) != real_base_files.get(name) or current.get(name) != staging_before.get(name):
                    raise PolicyViolationError(f"Workspace drift: {name}")
                # Use exactly the same scope, ownership and alias checks as write_file, before any mutation.
                target = real_workspace._writable(name, **permissions)
                if any(parent.exists() and not parent.is_dir() for parent in target.parents):
                    raise PolicyViolationError(f"Invalid parent: {name}")
                targets[name] = target
            for name, (content, mode) in writes.items():
                real_workspace.write_file(name, content, **permissions)
                targets[name].chmod(mode & 0o777)
            for name in deleted:
                real_workspace.delete_file(name, expected_sha256=staging_before[name], **permissions)
        return changed


class _RequestedOperation(m.StrictModel):
    tool_name: Literal["deploy_release", "run_command"]
    operation: str = Field(min_length=1)
    target_environment: str = Field(min_length=1)
    diff_summary: str = Field(min_length=1)
    impact: str = Field(min_length=1)
    rollback_plan: str = Field(min_length=1)


class _ExternalExecutionReport(_ExecutionReport):
    proposed_verification_commands: list[str] = Field(default_factory=list, max_length=12)
    requested_operations: list[_RequestedOperation] = Field(default_factory=list, max_length=1)


def _export_strict_schema(schema_cls):
    schema = schema_cls.model_json_schema()

    def normalize(node):
        if isinstance(node, list):
            for child in node:
                normalize(child)
        elif isinstance(node, dict):
            node.pop("default", None)
            if node.get("type") == "object":
                if "properties" not in node:
                    # Strict schemas disallow open-ended dictionaries. Decode these on receipt.
                    node.clear()
                    node.update(type="string", description="JSON encoded object, e.g. {}")
                else:
                    node.update(required=list(node["properties"]), additionalProperties=False)
            for child in node.values():
                normalize(child)

    normalize(schema)
    return schema


def _structured(raw, schema):
    try:
        return _parse_json(raw, schema)
    except ValidationError as exc:
        # Only decode maps where Pydantic expects a dict (including nested contract examples).
        errors = exc.errors()
        if not any(e["type"] == "dict_type" for e in errors):
            raise
        result = json.loads(raw)
        for error in errors:
            if error["type"] == "dict_type" and isinstance(error["input"], str):
                parent = result
                *parents, key = error["loc"]
                for part in parents:
                    parent = parent[part]
                parent[key] = json.loads(error["input"])
        return schema.model_validate(result)


_OUTPUT_LIMIT = 8 * 1024 * 1024


def _stream(args, root, backend, prompt, timeout_seconds, on_line):
    deadline = time.monotonic() + timeout_seconds
    with subprocess.Popen(args, cwd=root, env=_env(backend), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, text=True, start_new_session=True) as proc, selectors.DefaultSelector() as io:
        try:
            pending = memoryview(prompt.encode())
            io.register(proc.stdin, selectors.EVENT_WRITE)
            io.register(proc.stdout, selectors.EVENT_READ)
            io.register(proc.stderr, selectors.EVENT_READ)
            buffer = b""
            total = 0
            while io.get_map():
                left = deadline - time.monotonic()
                if left <= 0:
                    raise OrchestratorError(f"{backend} timeout")
                checkpoint()
                for key, _ in io.select(min(left, .25)):
                    pipe = key.fileobj
                    if pipe is proc.stdin:
                        try:
                            pending = pending[os.write(key.fd, pending[:4096]):]
                        except BrokenPipeError:
                            pending = b""
                        if not pending:
                            io.unregister(pipe)
                            pipe.close()
                        continue
                    chunk = os.read(key.fd, 65536)
                    if not chunk:
                        io.unregister(pipe)
                        continue
                    total += len(chunk)
                    if total > _OUTPUT_LIMIT:
                        raise OrchestratorError(f"{backend} output limit exceeded")
                    if pipe is proc.stdout:
                        *lines, buffer = (buffer + chunk).split(b"\n")
                        for line in lines:
                            on_line(line)
            if buffer:
                on_line(buffer)
            if proc.wait(timeout=max(0, deadline - time.monotonic())):
                raise OrchestratorError(f"{backend} exited with code {proc.returncode}")
        except subprocess.TimeoutExpired:
            raise OrchestratorError(f"{backend} timeout") from None
        finally:
            # Also reap any helpers left running after a successful CLI exit.
            with suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGTERM)
                with suppress(subprocess.TimeoutExpired):
                    proc.wait(timeout=.3)
                os.killpg(proc.pid, signal.SIGKILL)


class _ExternalRunner(AgentRunner):
    backend: HarnessBackend

    def __init__(self, policy, workspace, *, model=None, timeout_seconds=300, event_sink=None,
                 actor_name="pm", pm_role=None, release_executor=None):
        super().__init__(self, policy, workspace, pm_role=pm_role, release_executor=release_executor)
        self.model, self.timeout_seconds = model, timeout_seconds
        self.event_sink: Callable[[str, str, dict[str, Any]], None] | None = event_sink
        self.actor = actor_name

    def _explore_readonly(self, *args, **kwargs):
        return []

    def complete_json(self, messages, schema, **kwargs):
        with StagingWorkspace(self.workspace) as stage:
            result = self._invoke(stage.root, messages, schema, False)
            for name, path, _ in _files(stage.root, reject=True):
                if hashlib.sha256(path.read_bytes()).hexdigest() != stage.staging_before.pop(name, None):
                    raise PolicyViolationError("Read-only call modified staging")
            if stage.staging_before:
                raise PolicyViolationError("Read-only call deleted files")
            return result

    def _invoke(self, root, messages, schema, writable, *, lease=None, images=()):
        checkpoint()
        result = None
        steps = 0
        transport = ""

        def activity(kind, tool="", channel=""):
            nonlocal steps, transport
            if channel:
                transport = channel
            steps += 1
            if self.event_sink and steps <= 200:
                self.event_sink("harness.activity", self.actor, dict(backend=self.backend.value, step=steps,
                                transport=transport, tool_name=tool, summary=kind))

        def receive(line):
            nonlocal result
            try:
                event = json.loads(line)
            except (ValueError, UnicodeError):
                return
            if not isinstance(event, dict):
                return
            kind = event.get("event") or event.get("type")
            if kind == "result":
                body = event.get("result", event)
                if isinstance(body, dict):
                    if body.get("status") not in (None, "SUCCESS"):
                        raise OrchestratorError(str(body.get("error") or f"status={body.get('status')}"))
                    result = body["structured_output"] if body.get("structured_output") is not None else body.get("response")
            elif kind in ("init", "step_update", "item.started", "item.completed", "turn.started", "turn.completed"):
                if self.event_sink:
                    item = event.get("item")
                    step = event.get("step_update")
                    step = step if isinstance(step, dict) else event
                    tool = (item.get("type") if isinstance(item, dict) else None) or step.get("tool_name")
                    if tool not in ("command_execution", "file_change", "read_file", "write_file", "run_command",
                                    "write_to_file", "edit_file", "replace_file_content", "view_file",
                                    "list_files", "search_files", "grep_search"):
                        tool = ""
                    activity(kind, tool)

        deadline = time.monotonic() + self.timeout_seconds
        prompt = "\n".join(msg["content"] for msg in messages)
        strict = _export_strict_schema(schema)
        binary = _binary(self.backend)
        if binary:
            try:
                raw = run_primary(self.backend, binary, _env(self.backend), root, writable, self.model,
                                  prompt, strict, deadline, _OUTPUT_LIMIT, activity, lease=lease, images=images)
            except TransportUnavailable:
                fallback = "exec" if self.backend == HarnessBackend.CODEX else "headless"
                activity("transport.fallback", channel=fallback)
            else:
                try:
                    return _structured(raw, schema)
                except (ValueError, KeyError, TypeError) as exc:
                    raise OrchestratorError(f"{transport}: 无法读取有效的 {schema.__name__} 输出") from exc
        elif self.backend == HarnessBackend.ANTIGRAVITY:
            transport = "sdk"
        if images:
            raise OrchestratorError("备用通道不支持图片，请恢复主通道或移除图片")
        with TemporaryDirectory(prefix="pm-output-") as directory:
            schema_file, output = Path(directory) / "schema.json", Path(directory) / "last.json"
            schema_file.write_text(_json(strict))
            args, stdin = self._command(root, schema_file, output, prompt, writable)
            try:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise OrchestratorError(f"{self.backend} timeout")
                _stream(args, root, self.backend, stdin, remaining, receive)
                if self.backend == HarnessBackend.CODEX:
                    info = output.lstat()
                    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > _OUTPUT_LIMIT:
                        raise OrchestratorError("Invalid Codex output file")
                    result = output.read_text()
                return _structured(result if isinstance(result, str) else _json(result), schema)
            except (OSError, ValueError, KeyError, TypeError) as exc:
                raise OrchestratorError(f"{self.backend}: 无法读取有效的 {schema.__name__} 输出") from exc

    def run_member_execution(self, *, spec, work_order, role, approvals=None, approval_requests=None,
                             latest_baseline=None):
        order = work_order
        if (order.project_id, order.spec_version, order.role_id) != (spec.project_id, spec.version, role.id):
            raise PolicyViolationError("工单上下文不匹配")
        phase = order.phase or _phase_for(role, order)
        verifier = Phase.VERIFICATION in role.phases or phase == Phase.VERIFICATION
        allowed = set(self.policy.resolve_effective_tools(role, phase, work_order=order)) & set(order.allowed_tools)
        base = self.workspace.capture_file_hashes()
        snapshot = self.workspace.snapshot_for(base)
        commands, issues = [], []
        observed = None

        def execute(tool, args):
            receipt = self._execute_tool(ToolCallRequest("host", tool, args), allowed, spec, order, role,
                                         approvals, approval_requests, base)
            if not isinstance(receipt, m.CommandExecutionRecord):
                raise OrchestratorError("未配置发布执行器或没有收到执行回执")
            commands.append(receipt)

        decisions = {d.approval_id: d for d in approvals or [] if d.approved}
        grant = next((r for r in approval_requests or [] if r.approval_id in decisions and
                      (r.project_id, r.work_order_id, r.requested_by) ==
                      (order.project_id, order.order_id, order.instance_id)), None)
        if grant:
            if grant.artifact_version != snapshot or not self.policy.validate_approval(grant, decisions[grant.approval_id]):
                raise PolicyViolationError("审批已失效")
            tool = grant.approval_id.partition(":")[0]
            if tool == "run_command":
                execute(tool, dict(command=grant.operation, target_environment=grant.target_environment))
            elif tool == "deploy_release":
                execute(tool, grant.model_dump(include={"operation", "target_environment", "artifact_version",
                                                        "diff_summary", "impact", "rollback_plan"}))
            else:
                raise PolicyViolationError("审批未绑定工具")
            report = _ExternalExecutionReport(summary="已执行审批操作")
        else:
            writable = bool(order.write_scope) and phase != Phase.RELEASE
            messages = _messages(role, "执行工单，仅在授权范围编辑。不得直接发布或执行高风险操作，"
                "通过 requested_operations 申请一次操作。验证命令填入 proposed_verification_commands 供宿主执行。"
                "只申领已覆盖的验收项。", spec=spec, work_order=order, phase=phase, latest_baseline=latest_baseline,
                effective_tools=sorted(allowed), writable=writable)
            with StagingWorkspace(self.workspace) as stage:
                report = self._invoke(stage.root, messages, _ExternalExecutionReport, writable)
                PromotionGate.promote(stage.root, stage.staging_before, self.workspace, base, order, spec, phase)
            for op in report.requested_operations:
                if op.tool_name not in allowed:
                    raise PolicyViolationError(f"未授权的操作: {op.tool_name}")
                self.policy.check_operation(**op.model_dump(), project_id=order.project_id, work_order=order,
                    role=role, phase=phase, artifact_version=self.workspace.compute_snapshot())
                if op.tool_name == "run_command":
                    execute("run_command", dict(command=op.operation, target_environment=op.target_environment))
            if verifier:
                if report.proposed_verification_commands:
                    verified_snapshot = self.workspace.compute_snapshot()
                    for command in report.proposed_verification_commands:
                        if not command.strip():
                            raise PolicyViolationError("验证命令不能为空")
                        execute("run_command", dict(command=command))
                    if all(c.exit_code == 0 for c in commands) and self.workspace.compute_snapshot() == verified_snapshot:
                        observed = verified_snapshot
                elif not order.write_scope and not commands and self.workspace.compute_snapshot() == snapshot:
                    observed = snapshot
        return self._finish_execution(report, order, role, spec, phase, verifier, snapshot,
            self.workspace.compute_snapshot(), self.workspace.diff_since_snapshot(base), commands, issues, observed)


class CodexHarnessRunner(_ExternalRunner):
    backend = HarnessBackend.CODEX

    def _command(self, root, schema, output, prompt, writable):
        path = _binary(self.backend)
        if not path:
            raise OrchestratorError("未检测到 Codex CLI")
        mode = ["workspace-write", "--approve-for-me"] if writable else ["read-only", "-c", 'approval_policy="never"']
        return [path, "exec", "-s", *mode, "-c", "agents.enabled=false", "-C", str(root),
                "--skip-git-repo-check", "--ephemeral",
                "--color", "never", "--json", "--output-schema", str(schema), "-o", str(output),
                *(["-m", self.model] if self.model else [])], prompt


class AntigravityHarnessRunner(_ExternalRunner):
    backend = HarnessBackend.ANTIGRAVITY

    def _command(self, root, schema, output, prompt, writable):
        path = _binary(self.backend)
        if not path:
            if not _sdk_available():
                raise OrchestratorError("未检测到 agy CLI 或 google.antigravity SDK")
            return [sys.executable, "-I", str(Path(__file__).with_name("_antigravity_sdk.py"))], _json(
                dict(prompt=prompt, schema=schema.read_text(), model=self.model, writable=writable))
        inputs, stdin = ["-p", prompt], ""
        if len(prompt.encode("utf-8")) > 65536:
            inputs = ["--input-format", "stream-json"]
            stdin = _json({"event": "user", "message": {"content": prompt}}) + "\n"
        return [path, *inputs, "--mode", "auto" if writable else "plan", "--sandbox",
                *(["--dangerously-skip-permissions"] if writable else []), "--disable-slash-commands",
                "--output-format", "stream-json", "--json-schema", str(schema),
                *(["--model", self.model] if self.model else [])], stdin


class _ModelOverride:
    def __init__(self, client, model):
        self.client, self.model = client, model

    def complete_json(self, *args, **kwargs):
        return self.client.complete_json(*args, **(kwargs | {"model": self.model}))

    def chat_with_tools(self, *args, **kwargs):
        return self.client.chat_with_tools(*args, **(kwargs | {"model": self.model}))


class RoutingAgentRunner:
    sessions = None

    def __init__(self, policy, workspace, harness_config: m.ProjectHarnessConfig, *, llm=None, config_root=None,
                 settings_file=None, pm_role=None, release_executor=None, event_sink=None, timeout_seconds=300):
        self.policy, self.workspace, self.harness_config = policy, workspace, harness_config
        self.llm = llm
        self._owns_llm = False
        self.config_store = CustomAPIConfigStore(config_root or workspace.root_path, settings_file)
        self.options = dict(pm_role=pm_role, release_executor=release_executor)
        self.event_sink, self.timeout_seconds = event_sink, timeout_seconds

    def close(self):
        if self._owns_llm:
            self.llm.client.close()
            self.llm = None
            self._owns_llm = False

    def _runner(self, project_id, member=None):
        checkpoint()
        actor = member.instance_id if member else "pm"
        binding = self.harness_config.resolve(member.role_id if member else "pm", actor)
        if binding.backend == HarnessBackend.CUSTOM_API:
            if self.llm is None:
                self.llm = OpenAICompatibleClient(self.config_store.resolve())
                self._owns_llm = True
            client = _ModelOverride(self.llm, binding.model) if binding.model else self.llm
            return AgentRunner(client, self.policy, self.workspace, **self.options)
        cls = CodexHarnessRunner if binding.backend == HarnessBackend.CODEX else AntigravityHarnessRunner

        def emit(kind, actor, payload):
            if self.event_sink:
                self.event_sink(m.ProjectEvent(project_id=project_id, event_type=kind, actor=actor, payload=payload))

        return cls(self.policy, self.workspace, actor_name=actor, model=binding.model, event_sink=emit,
                   timeout_seconds=self.timeout_seconds, **self.options)

    def discussion(self, pid, role_id, actor, messages, schema, images, session_id):
        member = None if actor == "pm" else m.RoleAssignment(instance_id=actor, role_id=role_id, rationale="只读咨询")
        runner = self._runner(pid, member)
        if isinstance(runner, _ExternalRunner):
            key = (pid, actor, session_id, runner.backend, runner.model)
            lease = (self.sessions, key) if self.sessions else None
            with TemporaryDirectory(prefix="pm-readonly-") as root:
                return runner._invoke(Path(root), messages, schema, False, lease=lease, images=images)
        if images:
            messages[-1]["content"] = [{"type": "text", "text": messages[-1]["content"]},
                *[dict(type="image_url", image_url={"url": f"data:{a.mime};base64,{a.data}"}) for a in images]]
        return runner.llm.complete_json(messages, schema)

    def run_pm_intake(self, **kwargs):
        return self._runner(kwargs["project_id"]).run_pm_intake(**kwargs)

    def run_member_proposal(self, **kwargs):
        return self._runner(kwargs["brief"].project_id, kwargs["assignment"]).run_member_proposal(**kwargs)

    def run_pm_synthesize_spec(self, **kwargs):
        return self._runner(kwargs["brief"].project_id).run_pm_synthesize_spec(**kwargs)

    def run_member_spec_review(self, **kwargs):
        return self._runner(kwargs["spec"].project_id, kwargs["assignment"]).run_member_spec_review(**kwargs)

    def run_member_execution(self, **kwargs):
        return self._runner(kwargs["spec"].project_id, kwargs["work_order"]).run_member_execution(**kwargs)

    def run_pm_review(self, *, changeset=None, base_files=None, **kwargs):
        return self._runner(kwargs["brief"].project_id).run_pm_review(changeset=changeset, base_files=base_files, **kwargs)

    def run_pm_incremental_analysis(self, **kwargs):
        return self._runner(kwargs["brief"].project_id).run_pm_incremental_analysis(**kwargs)


class _ProbeResult(m.StrictModel):
    answer: str


def check_engine(backend, model, policy):
    """Never pass a project, its settings or file names to a capability probe."""
    cls = CodexHarnessRunner if backend == "codex" else AntigravityHarnessRunner
    result = {"model": model, "connected": False, "read": False, "write": False, "command": False}

    def activity(kind, actor, payload):
        if payload.get("transport"):
            result["transport"] = payload["transport"]

    with TemporaryDirectory(prefix="pm-probe-") as folder:
        root = Path(folder)
        nonce = secrets.token_hex(12)
        (root / "input.txt").write_text(nonce)
        runner = cls(policy, WorkspaceManager(root), model=model, timeout_seconds=45, event_sink=activity)
        sandbox = codex_sandbox() if backend == "codex" else None
        instruction = ("不要调用工具，直接返回 answer=ok" if sandbox is False else
                       "只在当前临时目录运行命令 cat input.txt > output.txt，并把读取的值原样返回在 answer。")
        try:
            response = runner._invoke(root, [{"content": instruction}], _ProbeResult, sandbox is not False)
            result["connected"] = True
            result["read"] = response.answer.strip() == nonce
            result["write"] = runner.workspace.read_file("output.txt").strip() == nonce
            result["command"] = result["write"] and result["read"]
        except (OSError, OrchestratorError):
            pass
        result["sandbox"] = sandbox if backend == "codex" else None
        return result
