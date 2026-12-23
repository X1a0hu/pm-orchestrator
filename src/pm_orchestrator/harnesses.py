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
from contextlib import nullcontext, suppress
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from threading import Lock
from typing import Any, Callable, Literal, get_args
from urllib.parse import urlsplit, urlunsplit

import httpx
from pydantic import Field, ValidationError

from pm_orchestrator import models as m, usage
from pm_orchestrator.cancellation import StagedExecutionStopped, Stopped, checkpoint
from pm_orchestrator.agent_runner import (
    AgentRunner, _ExecutionReport, _REPORT_GUIDANCE, _json, _messages, _phase_for,
)
from pm_orchestrator.concurrency import ConcurrencyController
from pm_orchestrator.cross_review import (
    ReviewBlocked, ReviewSession, adopt_stage, current_binding, observe_model, review_candidates,
    using_alternate_reviewer,
)
from pm_orchestrator.harness_rpc import (
    HarnessRateLimit, HarnessTimeout, StagedRateLimit, TransportUnavailable, TurnDeadline, antigravity_prompt,
    command_activity, is_rate_limit, run_primary,
)
from pm_orchestrator.interfaces import (
    CandidateChangedError, CommandExecutionError, InvalidQAReport, OrchestratorError, PolicyViolationError,
    QAReportOperationDenied, ToolCallRequest,
)
from pm_orchestrator.llm import OpenAICompatibleClient, OpenAIConfig, _parse_json, output_schema
from pm_orchestrator.models import CustomAPIConfigView, HarnessBackend, HarnessStatus, Phase
from pm_orchestrator.review_evidence import HandoffCheck, ReviewEvidence, VerificationHandoff
from pm_orchestrator.rework import can_reverify
from pm_orchestrator.verification import _is_check
from pm_orchestrator.workspace import (
    WorkspaceManager, in_scope, _IGNORED, _PROTECTED, _linked, _opaque_path, _path_key, _sensitive, _walk_error,
    normalize_relative,
)

GEMINI_OPENAI_URL = "https://generativelanguage.googleapis.com/v1beta/openai/"
# Google's OpenAI compatibility layer accepts a different subset for each model.
_GEMINI_EFFORTS = {
    "gemini-helium": ["minimal", "low", "medium", "high", "xhigh"],
    "gemini-4-neon": ["low", "medium", "high", "xhigh"],
    "gemini-4-carbon": ["low", "medium", "high"],
    "gemini-4-hydrogen": ["low", "medium", "high", "xhigh"],
}
CUSTOM_API_PRESETS = {
    "deepseek": {"base_url": "https://api.deepseek.com/v1", "default_model": "deepseek-chat",
                 "suggested_models": ["deepseek-chat", "deepseek-reasoner"]},
    "gemini": {"base_url": GEMINI_OPENAI_URL, "default_model": "gemini-helium",
               "suggested_models": list(_GEMINI_EFFORTS)},
    "openrouter": {"base_url": "https://openrouter.ai/api/v1", "default_model": "deepseek/deepseek-chat"},
    "siliconflow": {"base_url": "https://api.siliconflow.cn/v1", "default_model": "deepseek-ai/DeepSeek-V3"},
    "openai": {"base_url": None, "default_model": "gpt-4.1-mini"},
    "custom": {"base_url": None, "default_model": "deepseek-chat"},
}
_UNSET = object()


def mask_api_key(key: str) -> str:
    if len(key) <= 8:
        return "****" if key else ""
    return ("sk-****" if key.startswith("sk-") else "****") + key[-4:]


def _endpoint(url: str | None) -> str:
    # The SDK adds a final slash. Keep all other differences, including paths.
    return (url or "").removesuffix("/")


def _validate_preset_url(preset: str, url: str | None) -> None:
    if preset == "gemini" and _endpoint(url) != _endpoint(GEMINI_OPENAI_URL):
        raise OrchestratorError("Gemini 预设仅支持 Google 官方地址。使用其他网关请选自定义。")


def gemini_catalog(config: OpenAIConfig, models: list[str]) -> dict | None:
    if _endpoint(config.base_url) != _endpoint(GEMINI_OPENAI_URL):
        return None
    normalized = (name.removeprefix("models/") for name in models)
    names = list(dict.fromkeys(name for name in normalized if name and not name.startswith("-")))
    return {"models": names, "options": {
        name: {"efforts": efforts, "fast": False} for name, efforts in _GEMINI_EFFORTS.items()
    }}


class CustomAPIConfigStore:
    def __init__(self, config_root: Path | str, settings_file: Path | str | None = None):
        self.path = Path(config_root) / ".pm-agent" / "custom_api.json"
        self.settings_file = settings_file
        self.default_env = Path(config_root) / ".env"

    def _read(self):
        if _linked(self.path.parent) or _linked(self.path):
            raise OrchestratorError("API 配置不允许使用链接")
        if not self.path.exists():
            return {}
        if not self.path.is_file() or self.path.stat().st_nlink != 1:
            raise OrchestratorError("无效的 API 配置文件")
        data = json.loads(self.path.read_text())
        if not isinstance(data, dict) or not isinstance(data.get("api_key", ""), str):
            raise OrchestratorError("无效的 API 配置")
        return data

    def _config(self, saved, workspace):
        if (saved.get("api_key") or "").strip():
            config = OpenAIConfig(**{k: v for k, v in saved.items() if k != "preset"})
            _validate_preset_url(saved.get("preset", "custom"), config.base_url)
            return config
        if self.settings_file or workspace is None:
            return OpenAIConfig.from_env(self.settings_file or self.default_env)
        return OpenAIConfig.from_env(Path(workspace) / ".env", fallback_file=self.default_env)

    def resolve(self, workspace: Path | str | None = None) -> OpenAIConfig:
        try:
            return self._config(self._read(), workspace)
        except ValueError as exc:
            raise OrchestratorError("OpenAI 配置格式无效，请核对模型与连接参数") from exc

    def view(self, workspace: Path | str | None = None) -> CustomAPIConfigView:
        try:
            saved = self._read()
            config = self._config(saved, workspace)
            url = urlsplit(config.base_url or "")
            public = urlunsplit((url.scheme, url.netloc.rpartition("@")[2], url.path, "", ""))
            stored = bool((saved.get("api_key") or "").strip())
            preset = saved.get("preset", "custom")
            if not stored:
                preset = next((name for name, details in CUSTOM_API_PRESETS.items() if name != "custom"
                               and _endpoint(config.base_url) == _endpoint(details["base_url"])), "custom")
            return CustomAPIConfigView(configured=True, stored_key=stored, preset=preset,
                base_url=public.replace(config.api_key, "***") if public else None,
                model=config.model.replace(config.api_key, "***"), timeout_seconds=config.timeout_seconds,
                masked_api_key=mask_api_key(config.api_key))
        except (OrchestratorError, ValueError):
            return CustomAPIConfigView(configured=False)

    def update(self, *, preset=None, base_url=_UNSET, model=None, api_key=None, timeout_seconds=None):
        old = self._read()
        preset = preset or old.get("preset", "custom")
        if preset not in CUSTOM_API_PRESETS:
            raise OrchestratorError("未知 API 预设")
        defaults = CUSTOM_API_PRESETS[preset]
        previous = old if old.get("preset", "custom") == preset else {}
        # An omitted URL edits the current connection. Explicit null resets to the preset.
        url = (previous.get("base_url", defaults["base_url"]) if base_url is _UNSET
               else (base_url or "").strip() or defaults["base_url"])
        _validate_preset_url(preset, url)
        if url:
            try:
                parsed = urlsplit(url)
            except ValueError as exc:
                raise OrchestratorError("无效的 API 地址") from exc
            if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username is not None or parsed.query or parsed.fragment:
                raise OrchestratorError("请使用不含凭据的 HTTP(S) API 地址")
        key = (api_key or "").strip()
        if not key and _endpoint(url) == _endpoint(previous.get("base_url")):
            key = (previous.get("api_key") or "").strip()
        if not key:
            raise OrchestratorError("请输入 API Key。切换服务商或接口地址后需要重新填写。")
        data = {"preset": preset, "api_key": key, "base_url": url,
                "model": model or previous.get("model", defaults["default_model"]),
                "timeout_seconds": old.get("timeout_seconds", 90.) if timeout_seconds is None else timeout_seconds}
        if len(key) > 8 and (key in data["model"] or key in (url or "")):
            raise OrchestratorError("请从 API 地址和模型名中移除密钥")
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


def _codex_config(home: Path) -> dict:
    cfg_path = home / "config.toml"
    try:
        return tomllib.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError, UnicodeError):
        return {}


def _codex_settings(home: Path) -> tuple[str, str, dict]:
    data = _codex_config(home)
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
        if env_key and not env_key.upper().startswith(("PROD_", "PM_AUTH_", "PM_APPROVER")) and (val := os.getenv(env_key)):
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
        if env_key.upper().startswith(("PROD_", "PM_AUTH_", "PM_APPROVER")):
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


def codex_catalog(gateway: dict | None = None) -> dict:
    """The gateway controls availability; the CLI advertises per-model runtime options."""
    binary = _binary(HarnessBackend.CODEX)
    if not binary:
        return gateway or {"models": []}
    try:
        result = subprocess.run([binary, "debug", "models"], env=_env(HarnessBackend.CODEX),
            cwd=Path.home(), stdin=subprocess.DEVNULL, capture_output=True, timeout=6,
            text=True, errors="replace", check=True)
        rows = json.loads(result.stdout)["models"]
        visible = {r["slug"]: r for r in rows if isinstance(r.get("slug"), str)
                   and r.get("visibility") != "hide" and 0 < len(r["slug"]) <= 256
                   and r["slug"].isprintable() and not r["slug"].startswith("-")}
    except (OSError, ValueError, subprocess.SubprocessError, KeyError, TypeError, AttributeError):
        if gateway is not None:
            return gateway
        raise
    catalog = gateway or {"models": list(visible)[:500]}
    options = {}
    for model in catalog["models"]:
        row = visible.get(model)
        if not row:
            continue
        efforts = [item.get("effort") for item in row.get("supported_reasoning_levels") or []
                   if isinstance(item, dict) and item.get("effort") in get_args(m.ReasoningEffort)]
        tiers = row.get("service_tiers")
        if efforts or tiers is not None:
            options[model] = {"efforts": list(dict.fromkeys(efforts)),
                              "fast": None if tiers is None else any(isinstance(t, dict) and t.get("id") == "priority"
                                                                     for t in tiers)}
    return {**catalog, "options": options} if options else catalog


def list_harness_models(backend: HarnessBackend, config: OpenAIConfig | None = None) -> list[str]:
    if backend == HarnessBackend.CODEX:
        return codex_catalog()["models"]
    if backend == HarnessBackend.CUSTOM_API:
        if not config:
            return []
        with OpenAICompatibleClient(config.model_copy(update={"timeout_seconds": 6, "max_retries": 0})).client as client:
            models = [m.id for m in client.models.list().data if config.api_key not in m.id]
    else:
        path = _binary(backend)
        if not path:
            return []
        result = subprocess.run([path, "models"], env=_env(backend), cwd=Path.home(), stdin=subprocess.DEVNULL,
                                capture_output=True, timeout=8, text=True, errors="replace")
        if result.returncode:
            raise OrchestratorError("Model discovery failed")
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


def resolved_model(binding: m.RoleHarnessBinding, workspace, config_store, *, llm=None) -> str | None:
    """Resolve a configured default exactly as runtime routing does, without calling an engine."""
    model = (binding.model or "").strip()
    if not model and binding.backend == HarnessBackend.CUSTOM_API:
        if llm is not None:
            return getattr(getattr(llm, "config", None), "model", None)
        configured = config_store.view(workspace)
        return configured.model if configured.configured else None
    if not model and binding.backend == HarnessBackend.CODEX:
        model = _codex_settings(_codex_home())[0]
    return model or None


def preset_effort(backend: HarnessBackend, model: str | None) -> str | None:
    """Antigravity catalog variants already select a reasoning level by ID."""
    if backend != HarnessBackend.ANTIGRAVITY or not isinstance(model, str):
        return None
    match = re.fullmatch(r"(?:gemini|claude)-[\w.-]+-(none|low|medium|high|xhigh|max)", model.strip(), re.ASCII)
    return match[1] if match else None


def selected_backend(binding: m.RoleHarnessBinding) -> HarnessBackend:
    """Validate options on a selected route before reducing it to a backend ID."""
    if (binding.backend == HarnessBackend.ANTIGRAVITY and binding.effort
            and not preset_effort(binding.backend, binding.model) and not _binary(binding.backend)):
        raise ReviewBlocked("Antigravity 指定思考强度需要安装 agy CLI，已暂停复核。")
    return binding.backend


def check_review_sandbox(backends, *, sandbox=None) -> None:
    """The web admission path checks login in project_action after this sandbox check."""
    if HarnessBackend.CODEX not in backends:
        return
    result = (sandbox or codex_sandbox)()
    if result is False:
        raise ReviewBlocked("Codex 沙箱实测未通过，已暂停复核。请修复隔离环境或重新绑定独立的审查模型。")
    if result is None and not _binary("codex"):
        raise ReviewBlocked("未检测到 Codex CLI，已暂停复核。请安装本机引擎或重新绑定独立的审查模型。")


def check_review_backends(backends, runner) -> None:
    """Check the selected routes under the workspace lock, before consuming a retry."""
    check_review_sandbox(backends)
    for backend, probe in ((HarnessBackend.CODEX, probe_codex), (HarnessBackend.ANTIGRAVITY, probe_antigravity)):
        if backend in backends:
            status = probe()
            if not status.available or not status.authenticated:
                raise ReviewBlocked(f"{status.display_name} 不可用，已暂停复核。{status.detail}")
    if HarnessBackend.CUSTOM_API in backends and runner.llm is None:
        try:
            # Resolving and constructing the client sends no requests. Pin it
            # for this action so execution uses the same checked configuration.
            runner._api_client()
        except (OrchestratorError, ValueError, OSError, TypeError, httpx.InvalidURL) as exc:
            raise ReviewBlocked("自定义 API 配置不可用，已暂停复核。请检查接口设置和 OPENAI_API_KEY。") from exc


def probe_codex() -> HarnessStatus:
    path = _binary("codex")
    status = HarnessStatus(backend="codex", display_name="Codex", available=bool(path), authenticated=False,
                           binary_path=path, detail="未检测到 Codex CLI")
    if path:
        ok, version = _probe("codex", path, "--version")
        status.version = version[:100] if ok else ""
        cfg = _codex_config(_codex_home())
        if cfg.get("model_reasoning_effort") in get_args(m.ReasoningEffort):
            status.default_effort = cfg["model_reasoning_effort"]
        tier = cfg.get("service_tier")
        if tier in ("fast", "priority", "default", "standard"):
            status.default_service_tier = "priority" if tier in ("fast", "priority") else "default"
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
            # Python test runs create these directories even in a clean copy.
            # They are never part of the workspace snapshot or promoted.
            if (directory_entry and _path_key(name) in {"__pycache__", ".pytest_cache"}
                    and not _linked(path)):
                dirs.remove(name)
                continue
            if _opaque_path(relative):
                if reject:
                    raise PolicyViolationError("隔离副本含无法安全写入的文件名，请使用有效的 UTF-8 路径")
                if directory_entry:
                    dirs.remove(name)
                continue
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


def _stage_scope(member):
    """A local engine can inspect every byte copied into its working directory."""
    tools = getattr(member, "allowed_tools", None)
    if tools is not None and "read_file" not in tools:
        return []
    return getattr(member, "read_scope", None)


def _execution_stage(workspace, order):
    if "list_files" in order.allowed_tools and "read_file" not in order.allowed_tools:
        return StagingWorkspace(workspace, order.read_scope, list_only=True)
    return StagingWorkspace(workspace, _stage_scope(order))


class StagingWorkspace:
    def __init__(self, workspace: WorkspaceManager, read_scope: list[str] | None = None, *, list_only=False):
        self.read_scope = read_scope
        self.list_only = list_only
        self.workspace = workspace
        self.staging_before = {}
        self.visible_files = []

    def __enter__(self):
        self.temp = TemporaryDirectory(prefix="pm-stage-")
        self.root = Path(self.temp.name)
        try:
            with self.workspace.lock:
                for name, source, mode in _files(Path(self.workspace.root_path), reject=False):
                    if self.read_scope is not None and not in_scope(name, self.read_scope):
                        continue
                    if self.list_only:
                        if len(self.visible_files) < 200:
                            self.visible_files.append(name)
                        continue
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

    def check_unchanged(self) -> None:
        remaining = self.staging_before.copy()
        for name, path, _ in _files(self.root, reject=True):
            with path.open("rb") as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != remaining.pop(name, None):
                    raise PolicyViolationError("Read-only call modified staging")
        if remaining:
            raise PolicyViolationError("Read-only call deleted files")

    def __exit__(self, *args):
        self.temp.cleanup()


_PROMOTABLE_BINARY_SUFFIXES = frozenset({
    ".png", ".jpg", ".jpeg", ".webp", ".gif", ".ico", ".bmp", ".avif",
    ".woff", ".woff2", ".ttf", ".otf", ".eot",
    ".pdf", ".mp3", ".mp4", ".webm", ".ogg", ".wav",
})
_MAX_BINARY_PROMOTE_BYTES = 16 * 1024 * 1024


class PromotionGate:
    @staticmethod
    def promote(staging_root: Path, staging_before: dict[str, str], real_workspace: WorkspaceManager,
                real_base_files: dict[str, str], order: m.WorkOrder, spec: m.UnifiedSpec, phase: Phase):
        after, writes, binary_writes = {}, {}, {}
        for name, path, mode in _files(staging_root, reject=True):
            data = path.read_bytes()
            after[name] = hashlib.sha256(data).hexdigest()
            if staging_before.get(name) != after[name]:
                try:
                    if b"\0" in data:
                        raise UnicodeDecodeError("utf-8", data, 0, 1, "nul byte")
                    writes[name] = (data.decode("utf-8"), mode)
                except UnicodeDecodeError:
                    suffix = Path(name).suffix.lower()
                    if suffix not in _PROMOTABLE_BINARY_SUFFIXES:
                        raise PolicyViolationError(f"Only UTF-8 edits can be promoted: {name}") from None
                    if len(data) > _MAX_BINARY_PROMOTE_BYTES:
                        raise PolicyViolationError(f"Binary asset exceeds size limit: {name}") from None
                    binary_writes[name] = (data, mode & 0o666)
        deleted = staging_before.keys() - after.keys()
        changed = sorted(writes.keys() | binary_writes.keys() | deleted)
        if not changed:
            return []
        if not order.write_scope or phase == Phase.RELEASE:
            raise PolicyViolationError("Read-only order changed staging files")
        if getattr(order, "attempt_id", ""):
            if "write_file" not in order.allowed_tools and (binary_writes or writes and (
                    "edit_file" not in order.allowed_tools or writes.keys() - staging_before.keys())):
                raise PolicyViolationError("工单未授权写回新文件或二进制文件")
            if deleted and "delete_file" not in order.allowed_tools:
                raise PolicyViolationError("工单未授权删除文件")
            if order.read_scope is not None and any(not in_scope(f, order.read_scope) for f in changed):
                raise PolicyViolationError("变更不在工单读取范围内")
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
            for name, (content, mode) in binary_writes.items():
                real_workspace.write_bytes(name, content, **permissions)
                targets[name].chmod(mode & 0o666)
            for name in deleted:
                real_workspace.delete_file(name, expected_sha256=staging_before[name], **permissions)
        return changed


class _RequestedOperation(m.StrictModel):
    criteria_ids: list[str] = Field(default_factory=list)
    tool_name: Literal["deploy_release", "run_command"]
    operation: str = Field(min_length=1)
    target_environment: str = Field(min_length=1)
    diff_summary: str = Field(min_length=1)
    impact: str = Field(min_length=1)
    rollback_plan: str = Field(min_length=1)


class _ExternalExecutionReport(_ExecutionReport):
    proposed_verification_commands: list[str] = Field(default_factory=list, max_length=12)
    requested_operations: list[_RequestedOperation] = Field(default_factory=list, max_length=8)


_QA_CONTEXT = (
    "你是独立 QA，只读核验隔离副本。仅使用 effective_tools 列出的能力，禁止编辑、发布、访问外部服务。"
    "list_files/read_file/search_files/diff_file 对应本机列目录、读文件、搜索、查看差异等只读操作。"
    "latest_baseline 仅是修改前的对照，不能作为当前候选的通过或失败证据。"
    "host_regression 是宿主在本次候选隔离副本上实测的回执。核对退出码、跳过项、覆盖范围和当前源码。"
    "host_regression_errors 中的检查未完成，须如实说明。已有回执或未完成的命令不要重复申请。"
    "基线与候选的回执均由宿主绑定到各自的快照和执行轮次。在 test_cases 中分别说明命令、结果、跳过情况及实际覆盖范围。"
    "仅将实际核实的验收项 ID 写入 criteria_claimed。不得把未实测的上游、浏览器或部署说成通过。"
    + _REPORT_GUIDANCE +
    "\n最终只提交一个符合 JSON Schema 的对象。summary 与 expected_vs_actual 是字符串，"
    "宿主会根据工单、快照和实测回执自动生成 VerificationEvidence。不要输出该对象、snapshot_hash 或 criteria_ids。"
    "test_cases、criteria_claimed、unresolved_issues 都是字符串数组。verification_passed 是布尔值，"
    "存在必验失败或未核实时填 false。无求助时 help_requests、help_replies 均为 []。不要粘贴日志或另附 Markdown。"
)

_QA_GUIDANCE = _QA_CONTEXT + (
    "宿主已经代为提交并执行 host_regression 中的命令。只在还需要额外的独立检查且获准 run_command 时"
    "填写 proposed_verification_commands，每项一条可自动退出的授权命令，不含注释、Markdown、命令串或服务进程。"
    "没有新增检查时 proposed_verification_commands 和 requested_operations 均为 []。不要向自己派工。"
)


class _HandoffExecution(_ExternalExecutionReport):
    handoff_checks: list[HandoffCheck]


class _HandoffReview(m.ReviewReport):
    handoff_checks: list[HandoffCheck]


def _export_strict_schema(schema_cls, *, qa_retry=False):
    schema = output_schema(schema_cls)
    if qa_retry:
        # The retry only collects findings. The receiving side still parses the full
        # report and rejects unsolicited actions, including on transports without schema enforcement.
        schema['properties'].pop('requested_operations')
        schema['properties'].pop('proposed_verification_commands')
        schema['$defs'].pop('_RequestedOperation')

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


class _InvalidOutput(OrchestratorError):
    """Only schema-defined field names and error categories may leave the parser."""

    def __init__(self, backend, schema, error):
        self.diagnostic = "json_invalid"
        if isinstance(error, ValidationError):
            first = error.errors(include_input=False, include_context=False, include_url=False)[0]
            field = next(iter(first["loc"]), None)
            category = first["type"]
            self.diagnostic = f"{field}.{category}" if field in schema.model_fields else category
        super().__init__(f"{backend}: 无法读取有效的 {schema.__name__} 输出")


def _single_execution_json(raw: str) -> str:
    """Allow prose or a fence around one answer, never select one of two reports."""
    def unique_fields(pairs):
        fields = dict(pairs)
        if len(fields) != len(pairs):
            raise ValueError("Duplicate field in report")
        return fields

    start = re.search(r"[\[{]", raw)
    if not start or start[0] != "{":
        raise ValueError("Expected a single report")
    _, end = json.JSONDecoder(object_pairs_hook=unique_fields).raw_decode(raw, start.start())
    if re.search(r"[\[{}\]]", raw[end:]):
        raise ValueError("Ambiguous execution report")
    return raw[start.start():end]


def _validated_output(raw, schema, backend, *, readonly=False):
    try:
        if readonly and schema is _ExternalExecutionReport:
            raw = _single_execution_json(raw)
        return _structured(raw, schema)
    except (ValueError, KeyError, TypeError, RecursionError) as exc:
        raise _InvalidOutput(backend, schema, exc) from None


_OUTPUT_LIMIT = 8 * 1024 * 1024


def _stream(args, root, backend, prompt, timeout_seconds, on_line, *, deadline=None):
    deadline = deadline or TurnDeadline(backend, timeout_seconds, timeout_seconds)
    deadline.remaining()
    with subprocess.Popen(args, cwd=root, env=_env(backend), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, text=True, start_new_session=True) as proc, selectors.DefaultSelector() as io:
        try:
            deadline.submitted = True
            pending = memoryview(prompt.encode())
            io.register(proc.stdin, selectors.EVENT_WRITE)
            io.register(proc.stdout, selectors.EVENT_READ)
            io.register(proc.stderr, selectors.EVENT_READ)
            buffer = b""
            total = 0
            while io.get_map():
                left = deadline.remaining()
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
            while proc.poll() is None:
                checkpoint()
                with suppress(subprocess.TimeoutExpired):
                    proc.wait(timeout=min(deadline.remaining(), .25))
            deadline.remaining()
            if proc.returncode:
                raise OrchestratorError(f"{backend} exited with code {proc.returncode}")
        finally:
            # Also reap any helpers left running after a successful CLI exit.
            with suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGTERM)
                with suppress(subprocess.TimeoutExpired):
                    proc.wait(timeout=.3)
                os.killpg(proc.pid, signal.SIGKILL)


class _ExternalRunner(AgentRunner):
    concurrency: ConcurrencyController | None = None
    usage_scope: usage.Scope | None = None
    pm_backend: str | None = None
    chat = False
    backend: HarnessBackend
    review_evidence: tuple[ReviewEvidence, str] | None = None
    handoff: VerificationHandoff | None = None

    def __init__(self, policy, workspace, *, model=None, effort=None, service_tier=None, timeout_seconds=300,
                 total_timeout_seconds=1800, event_sink=None, actor_name="pm", pm_role=None, release_executor=None):
        super().__init__(self, policy, workspace, pm_role=pm_role, release_executor=release_executor)
        preset = preset_effort(self.backend, model)
        self.model, self.timeout_seconds = model.strip() if preset else model, timeout_seconds
        self.total_timeout_seconds = total_timeout_seconds
        # Preserve the selected catalog variant even for saved, conflicting settings.
        # Report its actual level, but never send a second selector over ACP or the CLI.
        self.effort, self.service_tier = preset or effort, service_tier
        self._effort_option = None if preset else effort
        self.event_sink: Callable[[str, str, dict[str, Any]], None] | None = event_sink
        self.actor = actor_name

    def _explore_readonly(self, *args, **kwargs):
        return []

    # The coordinator can prepare the copy before handing a read to a worker.
    readonly_stage: StagingWorkspace | None = None
    read_scope: list[str] | None = None

    def complete_json(self, messages, schema, **kwargs):
        with (nullcontext(self.readonly_stage) if self.readonly_stage else StagingWorkspace(self.workspace, self.read_scope)) as stage:
            result = self._invoke(stage.root, messages, schema, False)
            stage.check_unchanged()
            return result

    def _invoke(self, root, messages, schema, writable, *, lease=None, images=(), qa_retry_until=None):
        slot = (self.concurrency.slot(self.backend, chat=self.chat, pm_backend=self.pm_backend)
                if self.concurrency else nullcontext())
        with slot:
            if self.review_evidence:
                if writable or lease or self.backend != HarnessBackend.CODEX:
                    raise PolicyViolationError("验收附件需要独立只读 Codex 会话")
                bundle, snapshot = self.review_evidence
                with bundle.staged(root, self.workspace, snapshot) as instruction:
                    if self.handoff:
                        instruction += "\n" + self.handoff.instructions()
                    messages = [dict(role="system", content=instruction), *messages]
                    if self.handoff:
                        reviewer, extended = {
                            _ExternalExecutionReport: ("qa", _HandoffExecution),
                            m.ReviewReport: ("pm", _HandoffReview),
                        }[schema]
                        result = self._invoke_admitted(root, messages, extended, False, lease=None, images=images)
                        self.handoff.checks[reviewer] = result.handoff_checks
                        return schema.model_validate(result.model_dump(exclude={"handoff_checks"}))
                    return self._invoke_admitted(root, messages, schema, False, lease=None, images=images)
            return self._invoke_admitted(root, messages, schema, writable, lease=lease, images=images,
                                         qa_retry_until=qa_retry_until)

    def _invoke_admitted(self, root, messages, schema, writable, *, lease, images, qa_retry_until=None):
        checkpoint()
        total = self.total_timeout_seconds if qa_retry_until is None else qa_retry_until - time.monotonic()
        deadline = TurnDeadline(self.backend, self.timeout_seconds, total)
        deadline.remaining()
        steps = 0
        transport = ""
        last_event = deadline.started

        def activity(kind, tool="", channel="", **extra):
            nonlocal steps, transport, last_event
            if channel:
                transport = channel
            if kind == "turn.rate_limited" and self.concurrency:
                self.concurrency.rate_limited(self.backend)
            if kind not in ("transport.fallback", "turn.timeout", "turn.rate_limited", "init", "turn.started"):
                deadline.progress()
            if not self.event_sink:
                return
            now = time.monotonic()
            # Renew on every valid delta, but never store its content or flood the project event stream.
            if kind not in ("turn.completed", "turn.timeout") and (kind == "turn.progress" or steps >= 200):
                if now - last_event < 10:
                    return
            last_event = now
            steps += 1
            self.event_sink("harness.activity", self.actor, dict(backend=self.backend.value, step=steps,
                            transport=transport, tool_name=tool, summary=kind, elapsed_seconds=int(now - deadline.started),
                            effort=self.effort, idle_timeout_seconds=self.timeout_seconds,
                            total_timeout_seconds=self.total_timeout_seconds, **extra))

        try:
            with usage.measure(messages, self.model, self.effort, scope=self.usage_scope) as call:
                try:
                    qa_retry = qa_retry_until is not None
                    return self._run_turn(root, messages, schema, writable, deadline, activity, lease, images, call, qa_retry)
                finally:
                    call.submitted = deadline.submitted
        except HarnessTimeout as exc:
            activity("turn.timeout", timeout_kind=exc.kind, submitted=exc.submitted)
            raise
        except HarnessRateLimit:
            activity("turn.rate_limited")
            raise

    def _run_turn(self, root, messages, schema, writable, deadline, activity, lease, images, call, qa_retry=False):
        result = None

        def receive(line):
            nonlocal result
            try:
                event = json.loads(line)
            except (ValueError, UnicodeError):
                return
            if not isinstance(event, dict):
                return
            kind = event.get("event") or event.get("type")
            if kind in {"init", "thread.started", "turn.started", "turn.completed", "result"}:
                # Only inspect the transport envelope, never structured model output.
                meta = event.get(kind)
                meta = meta if isinstance(meta, dict) else event
                observed = meta.get("model") or meta.get("modelId") or event.get("model")
                call.runtime_model = usage.label(observed) or call.runtime_model
                observe_model(observed)
                if kind in {"turn.completed", "result"}:
                    data = (meta.get("usage") or meta.get("usageMetadata") or meta.get("usage_metadata")
                            or event.get("usage") or event.get("usageMetadata") or event.get("usage_metadata"))
                    call.counts = usage.counters(data) or call.counts
            if kind in ("error", "turn.failed") and is_rate_limit(event):
                raise HarnessRateLimit()
            if kind == "result":
                body = event.get("result", event)
                if isinstance(body, dict):
                    if body.get("status") not in (None, "SUCCESS"):
                        if is_rate_limit(body.get("error")):
                            raise HarnessRateLimit()
                        raise OrchestratorError(str(body.get("error") or f"status={body.get('status')}"))
                    result = body["structured_output"] if body.get("structured_output") is not None else body.get("response")
                    if result is not None:
                        activity("turn.completed")
            elif kind in ("init", "step_update", "item.started", "item.updated", "item.completed", "turn.started",
                          "turn.completed"):
                item = event.get("item")
                step = event.get("step_update")
                if kind.startswith("item.") and not (isinstance(item, dict) and item.get("type")):
                    return
                if kind == "step_update" and not (step or event.get("tool_name")):
                    return
                step = step if isinstance(step, dict) else event
                tool = (item.get("type") if isinstance(item, dict) else None) or step.get("tool_name")
                if tool not in ("command_execution", "file_change", "read_file", "write_file", "run_command",
                                "write_to_file", "edit_file", "replace_file_content", "view_file",
                                "list_files", "search_files", "grep_search"):
                    tool = ""
                if tool == "command_execution" and isinstance(item, dict):
                    tool = command_activity(item)
                activity(kind, tool)

        prompt = "\n".join(msg["content"] for msg in messages)
        strict = _export_strict_schema(schema, qa_retry=qa_retry)
        binary = _binary(self.backend)
        if binary:
            try:
                raw = run_primary(self.backend, binary, _env(self.backend), root, writable, self.model,
                                  prompt, strict, deadline, _OUTPUT_LIMIT, activity, lease=lease, images=images,
                                  effort=self._effort_option, service_tier=self.service_tier, usage_call=call)
            except TransportUnavailable:
                fallback = "exec" if self.backend == HarnessBackend.CODEX else "headless"
                activity("transport.fallback", channel=fallback)
            else:
                return _validated_output(raw, schema, self.backend, readonly=not writable)
        elif self.backend == HarnessBackend.ANTIGRAVITY:
            activity("turn.started", channel="sdk")
        if images:
            raise OrchestratorError("备用通道不支持图片，请恢复主通道或移除图片")
        with TemporaryDirectory(prefix="pm-output-") as directory:
            schema_file, output = Path(directory) / "schema.json", Path(directory) / "last.json"
            # agy 1.6.3 can spend minutes without progress enforcing nested
            # reports. Use the ACP contract on the first submission. Both paths
            # validate the reply locally with _structured and the same schema.
            if (self.backend == HarnessBackend.ANTIGRAVITY and binary and not writable
                    and schema in (_ExternalExecutionReport, m.ReviewReport)):
                prompt = antigravity_prompt(prompt, strict)
                schema_file = None
            else:
                schema_file.write_text(_json(strict))
            args, stdin = self._command(root, schema_file, output, prompt, writable)
            try:
                _stream(args, root, self.backend, stdin, self.timeout_seconds, receive, deadline=deadline)
                if self.backend == HarnessBackend.CODEX:
                    info = output.lstat()
                    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > _OUTPUT_LIMIT:
                        raise OrchestratorError("Invalid Codex output file")
                    result = output.read_text()
                return _validated_output(result if isinstance(result, str) else _json(result), schema, self.backend,
                                         readonly=not writable)
            except (OSError, ValueError, KeyError, TypeError) as exc:
                raise OrchestratorError(f"{self.backend}: 无法读取有效的 {schema.__name__} 输出") from exc

    def _candidate_regressions(self, spec, order, role, snapshot, base, unavailable):
        """Give QA current receipts, never run a worker's shell text on its behalf."""
        contract = spec.preservation_contract
        whole = "python -m pytest -q -rs"
        if (whole in contract.regression_checks and (order.allowed_commands is None or whole in order.allowed_commands)
                and any(name.startswith("tests/") and name.endswith(".py") for name in base)):
            commands = [whole]
        else:
            # A signed pre/post pair may name specific pytest files. No shell,
            # switches, globs, imports or path traversal from a generated plan.
            commands = []
            for command in dict.fromkeys(contract.regression_checks):
                match = re.fullmatch(r"python -m pytest -q (tests/(?:[\w-]+/)*test_[\w-]+\.py)", command, re.ASCII)
                if (match and match[1] in base and not _sensitive(match[1]) and spec.status == m.SpecStatus.LOCKED
                        and command in contract.baseline_checks and not self.review_evidence
                        and (order.allowed_commands is None or command in order.allowed_commands)
                        and not self.policy.is_sensitive_command(command)):
                    commands.append(command)
            if len(commands) > 8:
                return []  # Leave larger suites to the verifier's explicit selection.
        records = []
        for command in commands:
            # Reuse this verifier's lease, snapshot, environment and policy checks.
            try:
                result = self.workspace.run_command(command, project_id=spec.project_id, work_order=order,
                    role=role, policy=self.policy, artifact_version=snapshot, timeout_seconds=180 if command == whole else None)
            except CommandExecutionError as exc:
                # No fabricated receipt. Preserve other checks and let QA report
                # the missing evidence. A denial, cancellation or drift still aborts.
                self._check_grant(order)
                if self.workspace.compute_snapshot() != snapshot:
                    raise CandidateChangedError('检查期间项目已变化，结果不能作为验收依据') from exc
                unavailable[command] = str(exc)
                continue
            records.append(result.model_copy(update={"criteria_ids": order.criteria_ids}))
        return records

    def _stage_execution(self, stage, spec, order, role, latest_baseline=None, regression=None, unavailable=None):
        phase = order.phase or _phase_for(role, order)
        allowed = set(self.policy.resolve_effective_tools(role, phase, work_order=order)) & set(order.allowed_tools)
        self._check_grant(order)
        writable = bool(order.write_scope and allowed.intersection({"edit_file", "write_file", "delete_file", "move_file"}))
        writable = writable and phase != Phase.RELEASE
        readonly_qa = (phase == Phase.VERIFICATION and role.id == "qa" and not writable and can_reverify(order)
                       and not self.review_evidence and not self.handoff)
        context = dict(spec=spec, work_order=order, context_notes=order.context_notes, changeset=self._review_changes(order),
            phase=phase, latest_baseline=latest_baseline, host_regression=regression,
            host_regression_errors=unavailable,
            visible_files=stage.visible_files if "list_files" in allowed and "read_file" not in allowed else [],
            effective_tools=sorted(allowed), writable=writable)
        messages = _messages(role, _QA_GUIDANCE if readonly_qa else
            "你正在本机 Agent 的隔离工作目录中。effective_tools 是工单的逻辑能力，按以下映射使用本机原生工具。"
            "list_files/read_file/search_files/diff_file 对应通过 exec_command 等终端工具调用 ls、rg、"
            "cat、sed、diff 等只读文件操作。edit_file/write_file 对应 apply_patch 或原生文件编辑器。"
            "这些操作仅在对应能力已列出时授权，编辑严格限制于 write_scope。"
            "不要求工具名称与能力名称相同。run_command 专指其他命令和申请宿主执行，"
            "其缺失不影响上述已授权文件操作。不得以此运行脚本、访问外部或执行越权操作。"
            "优先按 rework_feedback 逐项修复，在授权范围内自检。仅在已安排 QA 时交接独立验证，"
            "非阻塞事项不用等待其他成员。"
            "确有交付依赖时才设置 blocks_current_order=true，suggested_role_id 填对应角色或成员实例。"
            "在隔离副本内完成当前工单，未经授权不得发布或执行高风险操作。"
            "有 run_command 权限的开发成员须用 requested_operations 申请宿主在最终版本运行自测，"
            "工单逐条列出的 isolated 自测命令可一次申请最多 8 条，每条单独一项。其他操作每次只能申请一项。"
            "本机副本中的自测仅作参考。即使副本没有 python 或项目虚拟环境，也应按授权向宿主申请 pytest 自测。"
            "浏览器 ES 模块缺少模块配置时用 node --input-type=module --check < 文件路径 做语法检查。"
            "每项操作必须在 effective_tools 内，criteria_ids 标明实际覆盖的验收项。"
            "target_environment 必须是准确的环境 ID，隔离测试用 isolated，不写环境描述。"
            "仅具备 run_command 权限的验证者可填写 proposed_verification_commands，"
            "每项只含一条可自动退出的独立命令，不含说明、Markdown、命令串、常驻服务或交互步骤。"
            "latest_baseline 是修改前的记录。host_regression 是宿主在本次候选副本的实际回归结果。"
            "已通过的同一条命令无需重复申请。核对每条回执的退出码和跳过项，仅申领实际覆盖的验收项。"
            "host_regression_errors 列出的检查未完成，必须报告缺失的证据，本轮不会重复运行这些命令。"
            "本地测试不代表真实上游、浏览器或部署通过。"
            "QA 不能把验证请求再转交给自己。缺少授权或环境导致无法核实本工单必验项时必须报告阻断。"
            "按实际覆盖范围分别报告已验证、失败和未验证的部分，不得以缺少外部核验为由跳过本地检查。"
            + _REPORT_GUIDANCE, **context)
        budget_end = time.monotonic() + self.total_timeout_seconds
        try:
            return self._invoke(stage.root, messages, _ExternalExecutionReport, writable)
        except _InvalidOutput as exc:
            if not readonly_qa:
                raise
            diagnostic = exc.diagnostic

        def unchanged():
            checkpoint()
            self._check_grant(order)
            stage.check_unchanged()
            if self.workspace.compute_snapshot() != order.base_snapshot:
                raise CandidateChangedError("QA 报告生成期间候选已变化，已停止重试")

        unchanged()
        if self.event_sink:
            self.event_sink("qa.report_retry", order.instance_id, {"order_id": order.order_id,
                "attempt_id": order.attempt_id, "snapshot": order.base_snapshot, "diagnostic": diagnostic,
                "host_commands": [c.command for c in regression or []], "checks_unavailable": bool(unavailable)})
        # One fresh read-only request. Never feed the rejected response back to
        # the model or repeat host checks, operations or an interrupted turn.
        correction = ("\n上次报告没有通过格式校验（" + diagnostic + "）。本次仅补交结论。"
                      "工单中要求的验证申请已由宿主处理，引用现有回执即可。禁止申请或执行操作、命令。"
                      "命令和统计仅作为 test_cases 中的文字记录。缺少必要证据时在 unresolved_issues 说明。")
        context['effective_tools'] = sorted(allowed - {'run_command'})
        retry = _messages(role, _QA_CONTEXT + correction, **context)
        try:
            report = self._invoke(stage.root, retry, _ExternalExecutionReport, False, qa_retry_until=budget_end)
        except _InvalidOutput as exc:
            unchanged()
            raise InvalidQAReport(exc.diagnostic) from None
        unchanged()
        if report.requested_operations or set(report.proposed_verification_commands) - {c.command for c in regression or []}:
            raise QAReportOperationDenied()
        # The correction may cite existing results, including failures. They
        # must not be run a second time or replaced by model-provided data.
        report.proposed_verification_commands = []
        return report

    def _check_self_test_batch(self, operations, order, phase, allowed):
        """Reject a mixed batch before promoting edits or launching its first command."""
        if len(operations) <= 1:
            return
        if (phase != Phase.EXECUTION or order.answer_for or 'run_command' not in allowed
                or not order.allowed_commands or not order.write_scope
                or order.allowed_environments is not None and 'isolated' not in order.allowed_environments
                or len({op.operation for op in operations}) != len(operations)
                or any(op.tool_name != 'run_command' or op.target_environment != 'isolated'
                       or op.operation not in order.allowed_commands or not _is_check(op.operation)
                       or self.policy.is_sensitive_command(op.operation, op.target_environment)
                       or set(op.criteria_ids) - set(order.criteria_ids) for op in operations)):
            raise PolicyViolationError('批量自测仅限工单逐条授权的不同隔离检查，其他操作须单独申请')

    def run_member_execution(self, *, spec, work_order, role, approvals=None, approval_requests=None,
                             latest_baseline=None, prepared=None):
        order = work_order
        self._check_grant(order)
        if (order.project_id, order.spec_version, order.role_id) != (spec.project_id, spec.version, role.id):
            raise PolicyViolationError("工单上下文不匹配")
        phase = order.phase or _phase_for(role, order)
        verifier = Phase.VERIFICATION in role.phases or phase == Phase.VERIFICATION
        allowed = set(self.policy.resolve_effective_tools(role, phase, work_order=order)) & set(order.allowed_tools)
        base = self.workspace.capture_file_hashes()
        snapshot = self.workspace.snapshot_for(base)
        commands, issues = [], []
        deferred = False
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
            regression, unavailable = [], {}
            if (phase == Phase.VERIFICATION and role.id == "qa" and not order.write_scope
                    and not order.answer_for and order.read_scope is None and "run_command" in allowed
                    and (order.allowed_environments is None or "isolated" in order.allowed_environments)
                    and spec.preservation_contract):
                regression = self._candidate_regressions(spec, order, role, snapshot, base, unavailable)
                commands.extend(regression)
                issues.extend(f'回归检查未完成（{cmd}）：{reason}' for cmd, reason in unavailable.items())
                if self.event_sink and order.attempt_id and (regression or unavailable):
                    # Persist only signed command metadata, without log output.
                    # This event is diagnostic and cannot satisfy an acceptance criterion.
                    self.event_sink("qa.regression", order.instance_id, {
                        "order_id": order.order_id, "attempt_id": order.attempt_id, "snapshot": snapshot,
                        "unavailable": list(unavailable),
                        "checks": [{"command": c.command, "exit_code": c.exit_code, "sandboxed": c.sandboxed,
                                    "verification_eligible": c.verification_eligible} for c in regression],
                    })
            with (nullcontext(prepared[0]) if prepared else _execution_stage(self.workspace, order)) as stage:
                try:
                    report = (prepared[1].result() if prepared else
                              self._stage_execution(stage, spec, order, role, latest_baseline, regression or None,
                                                    unavailable or None))
                    checkpoint()
                except Stopped as exc:
                    if commands or unavailable:
                        raise
                    raise StagedExecutionStopped() from exc
                except HarnessRateLimit as exc:
                    if commands or unavailable:
                        raise
                    raise StagedRateLimit() from exc
                self._check_grant(order)
                self._check_self_test_batch(report.requested_operations, order, phase, allowed)
                PromotionGate.promote(stage.root, stage.staging_before, self.workspace, base, order, spec, phase)
            try:
                for op in report.requested_operations:
                    if op.tool_name == "run_command" and self._defer_verification(
                            order, role, phase, allowed, op.operation, op.target_environment):
                        deferred = True
                        continue
                    if op.tool_name not in allowed:
                        raise PolicyViolationError(f"未授权的操作: {op.tool_name}")
                    self.policy.check_operation(**op.model_dump(exclude={"criteria_ids"}), project_id=order.project_id,
                        work_order=order, role=role, phase=phase, artifact_version=self.workspace.compute_snapshot())
                    if op.tool_name == "run_command":
                        if op.operation in unavailable and op.target_environment == "isolated":
                            continue
                        execute("run_command", dict(command=op.operation, target_environment=op.target_environment,
                                                    criteria_ids=op.criteria_ids))
                if not verifier:
                    # Execution roles never run the verification list on the host.
                    deferred |= any(self._defer_verification(order, role, phase, allowed, command)
                                    for command in report.proposed_verification_commands)
                elif report.proposed_verification_commands:
                    verified_snapshot = self.workspace.compute_snapshot()
                    passed = {c.command for c in regression if c.snapshot_hash == verified_snapshot and c.exit_code == 0
                              and c.environment == "isolated" and c.sandboxed and c.verification_eligible}
                    for command in report.proposed_verification_commands:
                        if not command.strip():
                            raise PolicyViolationError("验证命令不能为空")
                        if command in unavailable or command in passed:
                            continue
                        if self._defer_verification(order, role, phase, allowed, command):
                            deferred = True
                            continue
                        execute("run_command", dict(command=command))
                    if commands and self.workspace.compute_snapshot() == verified_snapshot:
                        observed = verified_snapshot
            except PolicyViolationError as exc:
                if not commands or isinstance(exc, CandidateChangedError):
                    raise
                # Stop at a denial, preserving all preceding host receipts. A
                # revoked lease or a changed candidate still aborts the attempt.
                self._check_grant(order)
                issues.append(f"操作被策略拒绝：{exc}")
            if verifier and not report.proposed_verification_commands:
                if commands:
                    observed = self.workspace.compute_snapshot()
                elif (not order.write_scope and self.workspace.compute_snapshot() == snapshot
                      and (self.review_evidence or "read_file" in allowed and stage.staging_before
                           or "diff_file" in allowed and (changes := self._review_changes(order))
                           and any(p.unified_diff for p in changes.patches))):
                    observed = snapshot
        return self._finish_execution(report, order, role, spec, phase, verifier, snapshot,
            self.workspace.compute_snapshot(), self.workspace.diff_since_snapshot(base), commands, issues, observed,
            deferred=deferred)


class CodexHarnessRunner(_ExternalRunner):
    backend = HarnessBackend.CODEX

    def _command(self, root, schema, output, prompt, writable):
        path = _binary(self.backend)
        if not path:
            raise OrchestratorError("未检测到 Codex CLI")
        mode = ["workspace-write", "--approve-for-me"] if writable else ["read-only", "-c", 'approval_policy="never"']
        return [path, "exec", "-s", *mode, "-c", "agents.enabled=false", "-C", str(root),
                *(["-c", "model_reasoning_effort=" + json.dumps(self.effort)] if self.effort else []),
                *(["-c", "service_tier=" + json.dumps(self.service_tier)] if self.service_tier else []),
                "--skip-git-repo-check", "--ephemeral",
                "--color", "never", "--json", "--output-schema", str(schema), "-o", str(output),
                *(["-m", self.model] if self.model else [])], prompt


class AntigravityHarnessRunner(_ExternalRunner):
    backend = HarnessBackend.ANTIGRAVITY

    def _command(self, root, schema, output, prompt, writable):
        path = _binary(self.backend)
        if not path:
            if schema is None or not _sdk_available():
                raise OrchestratorError("未检测到 agy CLI 或 google.antigravity SDK")
            if self._effort_option:
                raise OrchestratorError("指定思考强度需要安装 agy CLI")
            return [sys.executable, "-I", str(Path(__file__).with_name("_antigravity_sdk.py"))], _json(
                dict(prompt=prompt, schema=schema.read_text(), model=self.model, writable=writable))
        inputs, stdin = ["-p", prompt], ""
        if len(prompt.encode("utf-8")) > 65536:
            inputs = ["--input-format", "stream-json"]
            stdin = _json({"event": "user", "message": {"content": prompt}}) + "\n"
        return [path, *inputs, "--mode", "auto" if writable else "plan", "--sandbox",
                *(["--effort", self._effort_option] if self._effort_option else []),
                *(["--dangerously-skip-permissions"] if writable else []), "--disable-slash-commands",
                "--output-format", "stream-json", *(["--json-schema", str(schema)] if schema is not None else []),
                *(["--model", self.model] if self.model else [])], stdin


class _ModelOverride:
    def __init__(self, client, binding, concurrency, pm_backend, chat, activity, usage_scope):
        self.client = client
        self.concurrency, self.pm_backend, self.chat = concurrency, pm_backend, chat
        self.activity = activity
        self.usage_scope = usage_scope
        self.options = {}
        if binding.model:
            self.options["model"] = binding.model
        if binding.effort:
            self.options["reasoning_effort"] = binding.effort

    def _call(self, fn, *args, **kwargs):
        with self.concurrency.slot("custom_api", chat=self.chat, pm_backend=self.pm_backend):
            self.activity("turn.started")
            try:
                with usage.api_scope(self.usage_scope):
                    result = fn(*args, **(kwargs | self.options))
            except Exception as exc:
                if getattr(exc, "status_code", None) == 429:
                    self.concurrency.rate_limited("custom_api")
                    self.activity("turn.rate_limited")
                    raise HarnessRateLimit() from exc
                raise
            self.activity("turn.completed")
            return result

    def complete_json(self, *args, **kwargs):
        return self._call(self.client.complete_json, *args, **kwargs)

    def chat_with_tools(self, *args, **kwargs):
        return self._call(self.client.chat_with_tools, *args, **kwargs)


CODEX_EFFORT_CAPS = {"implementer": "high", "qa": "high", "ui": "high", "devops": "high", "docs": "medium"}


class RoutingAgentRunner:
    sessions = None
    _review_attachment: tuple[m.WorkOrder, str, ReviewEvidence] | None = None
    _handoff: VerificationHandoff | None = None

    def __init__(self, policy, workspace, harness_config: m.ProjectHarnessConfig, *, llm=None, config_root=None,
                 settings_file=None, pm_role=None, release_executor=None, event_sink=None, timeout_seconds=300,
                 total_timeout_seconds=1800, concurrency=None, usage_sink=None):
        self.policy, self.workspace, self.harness_config = policy, workspace, harness_config
        self.usage_sink = usage_sink
        self.concurrency = concurrency or ConcurrencyController()
        self.pm_backend = harness_config.resolve("pm").backend
        self.llm = llm
        self._owns_llm = False
        self.config_store = CustomAPIConfigStore(config_root or workspace.root_path, settings_file)
        self.options = dict(pm_role=pm_role, release_executor=release_executor)
        self.event_sink, self.timeout_seconds = event_sink, timeout_seconds
        self.total_timeout_seconds = total_timeout_seconds
        self._settings_lock = Lock()
        self._codex_efforts = None

    def close(self):
        if self._owns_llm:
            self.llm.client.close()
            self.llm = None
            self._owns_llm = False

    def attach_review_evidence(self, qa: m.WorkOrder, snapshot_hash: str, bundle: ReviewEvidence, *,
                               handoff: VerificationHandoff | None = None):
        """Pin a host-authorized bundle to this action's original QA and final PM only."""
        if self._review_attachment:
            raise PolicyViolationError("本次复核已绑定附件")
        bundle.validate(self.workspace, self.harness_config, qa, snapshot_hash)
        self._review_attachment = (qa.model_copy(deep=True), snapshot_hash, bundle)
        self._handoff = handoff

    def _review_runner(self, project_id, orders, snapshot, *, member=None):
        if not self._review_attachment:
            verify = member is None or (member.phase == Phase.VERIFICATION and not member.answer_for)
            return self._runner(project_id, member, review=verify)
        original, expected, bundle = self._review_attachment
        matched = [o for o in orders if o.order_id == original.order_id]
        if (project_id != original.project_id or snapshot != expected or len(matched) != 1
                or matched[0].base_snapshot != expected or matched[0].project_id != project_id
                or matched[0].instance_id != original.instance_id or matched[0].spec_version != original.spec_version
                or matched[0].allowed_tools != original.allowed_tools):
            raise PolicyViolationError("只读验收附件与工单或候选快照不匹配")
        bundle.validate(self.workspace, self.harness_config, matched[0], expected)
        runner = self._runner(project_id, member, review=True)
        if not isinstance(runner, CodexHarnessRunner):
            raise PolicyViolationError("当前执行引擎不支持只读验收附件")
        runner.review_evidence = bundle, expected
        runner.handoff = self._handoff
        return runner

    def effective_binding(
        self, role_id: str, instance_id: str, routing_tier: m.RoutingTier | None = None,
    ) -> m.RoleHarnessBinding:
        """Use the same preset and inherited Codex limits in planning and execution."""
        config = self.harness_config
        binding = config.resolve(role_id, instance_id, routing_tier)
        if preset := preset_effort(binding.backend, binding.model):
            return binding.model_copy(update={"model": binding.model.strip(), "effort": preset})
        if config.route_source(role_id, instance_id, routing_tier) != "default":
            return binding
        return binding.model_copy(update={"effort": self._role_effort(binding, role_id)})

    def _role_effort(self, binding, role_id):
        effort = binding.effort
        if binding.backend != HarnessBackend.CODEX or not effort:
            return effort
        cap = CODEX_EFFORT_CAPS.get(role_id)
        levels = get_args(m.ReasoningEffort)
        if not cap or levels.index(effort) <= levels.index(cap):
            return effort
        with self._settings_lock:
            if self._codex_efforts is None:
                model = binding.model or _codex_settings(_codex_home())[0]
                catalog = codex_catalog({"models": [model]}) if model else {}
                self._codex_efforts = catalog.get("options", {}).get(model, {}).get("efforts") or []
        if not self._codex_efforts:
            return cap
        return next((level for level in reversed(levels[:levels.index(cap) + 1])
                     if level in self._codex_efforts and level != "none"), effort)

    def model_bindings(self, member=None, orders=(), *, attachment=False):
        """Yield pinned routes in order. Only configured reviewers may receive the diff."""
        config = self.harness_config
        primary = self.effective_binding(member.role_id, member.instance_id, member.routing_tier) if member else None
        reviewers = [o for o in orders if o.phase == Phase.VERIFICATION and not o.answer_for]
        candidates = review_candidates(config, reviewers, primary)
        seen = set()
        for binding in candidates:
            if (attachment or self._review_attachment) and binding.backend != HarnessBackend.CODEX:
                continue
            model = resolved_model(binding, self.workspace.root_path, self.config_store, llm=self.llm)
            if (binding.backend, model) not in seen:
                seen.add((binding.backend, model))
                # Only the last fallback inherits the project default. Keep explicit
                # reviewer settings intact even when they happen to match it.
                effort = (self._role_effort(binding, member.role_id)
                          if member and binding is candidates[-1] else binding.effort)
                yield binding.model_copy(update={"model": model or None,
                                                 "effort": preset_effort(binding.backend, model) or effort})

    def _api_client(self):
        with self._settings_lock:
            if self.llm is None:
                self.llm = OpenAICompatibleClient(self.config_store.resolve(self.workspace.root_path))
                self._owns_llm = True
            return self.llm

    def _runner(self, project_id, member=None, *, chat=False, review=False, usage_phase=None):
        checkpoint()
        actor = member.instance_id if member else "pm"
        role_id = member.role_id if member else "pm"
        # Execution instances are model-proposed. Keep the host's read-only
        # consultant routes private to discussion(), including on old resumes.
        if role_id.startswith("consult:") or (actor.startswith("consult:") and (
                usage_phase != "consult" or actor != f"consult:{role_id}")):
            raise PolicyViolationError("consult: 前缀仅用于只读咨询，请为执行成员选择其他编号")
        dedicated = self.harness_config.role_bindings.get("review") if review and member is None else None
        tier = getattr(member, "routing_tier", None)
        binding = current_binding() or dedicated or self.effective_binding(role_id, actor, tier)
        if review:
            # A new delivery can change reviewer eligibility. Check the exact
            # route before staging files or handing the engine a prompt.
            check_review_sandbox({binding.backend})

        phase = usage_phase or getattr(member, "phase", None)
        if not phase:
            phase = "review" if review else "execution" if isinstance(member, m.WorkOrder) else "planning"
        scope = usage.Scope(self.usage_sink, project_id, actor, phase, binding.backend,
                            getattr(member, "spec_version", None), getattr(member, "order_id", ""),
                            getattr(member, "attempt_id", ""))

        def emit(kind, actor, payload):
            if self.event_sink:
                self.event_sink(m.ProjectEvent(project_id=project_id, event_type=kind, actor=actor, payload=payload))

        if isinstance(member, m.WorkOrder) and member.attempt_id and current_binding() is not None:
            # Only a coordinator-pinned dispatch has an auditable project and attempt.
            # A standalone host operation can use the runner without invoking a model.
            source = "independent" if using_alternate_reviewer() else self.harness_config.route_source(role_id, actor, tier)
            emit("work.routed", actor, dict(order_id=member.order_id, attempt_id=member.attempt_id,
                requested_tier=tier, source=source, backend=binding.backend, model=usage.label(binding.model),
                effort=binding.effort, service_tier=binding.service_tier, routing_reason=member.routing_reason))

        if binding.backend == HarnessBackend.CUSTOM_API:
            def activity(summary):
                emit("harness.activity", actor, dict(backend="custom_api", summary=summary))

            client = _ModelOverride(self._api_client(), binding, self.concurrency, self.pm_backend, chat, activity, scope)
            return AgentRunner(client, self.policy, self.workspace, **self.options)
        cls = CodexHarnessRunner if binding.backend == HarnessBackend.CODEX else AntigravityHarnessRunner

        runner = cls(self.policy, self.workspace, actor_name=actor, model=binding.model, event_sink=emit,
                   effort=binding.effort, service_tier=binding.service_tier,
                   timeout_seconds=self.timeout_seconds, total_timeout_seconds=self.total_timeout_seconds, **self.options)
        runner.concurrency, runner.pm_backend, runner.chat = self.concurrency, self.pm_backend, chat
        runner.usage_scope = scope
        if member:
            runner.read_scope = _stage_scope(member)
        return runner

    def discussion(self, pid, role_id, actor, messages, schema, images, session_id):
        member = None if actor == "pm" else m.RoleAssignment(instance_id=actor, role_id=role_id, rationale="只读咨询")
        runner = self._runner(pid, member, chat=actor == "pm", usage_phase="discussion" if actor == "pm" else "consult")
        if isinstance(runner, _ExternalRunner):
            key = (pid, actor, session_id, runner.backend, runner.model, runner.effort, runner.service_tier)
            lease = (self.sessions, key) if self.sessions else None
            with TemporaryDirectory(prefix="pm-readonly-") as root:
                return runner._invoke(Path(root), messages, schema, False, lease=lease, images=images)
        if images:
            messages[-1]["content"] = [{"type": "text", "text": messages[-1]["content"]},
                *[dict(type="image_url", image_url={"url": f"data:{a.mime};base64,{a.data}"}) for a in images]]
        return runner.llm.complete_json(messages, schema)

    def run_pm_intake(self, **kwargs):
        return self._runner(kwargs["project_id"], usage_phase="intake").run_pm_intake(
            **kwargs, available_tiers=tuple(sorted(self.harness_config.tier_bindings)))

    def run_member_proposal(self, **kwargs):
        return self._runner(kwargs["brief"].project_id, kwargs["assignment"]).run_member_proposal(**kwargs)

    def run_pm_synthesize_spec(self, **kwargs):
        return self._runner(kwargs["brief"].project_id).run_pm_synthesize_spec(**kwargs)

    def run_pm_resolve_review(self, **kwargs):
        return self._runner(kwargs["brief"].project_id).run_pm_resolve_review(**kwargs)

    def run_member_spec_review(self, **kwargs):
        return self._runner(kwargs["spec"].project_id, kwargs["assignment"]).run_member_spec_review(**kwargs)

    def prepare_reviewer(self, stack, spec, member):
        runner = self._runner(spec.project_id, member)
        if isinstance(runner, _ExternalRunner):
            runner.readonly_stage = stack.enter_context(StagingWorkspace(self.workspace, _stage_scope(member)))
        return runner.run_member_spec_review

    def can_stage(self, order):
        return self.harness_config.resolve(order.role_id, order.instance_id, order.routing_tier).backend in {
            HarnessBackend.CODEX, HarnessBackend.ANTIGRAVITY}

    def can_schedule(self, member, active):
        def backend(who):
            return self.harness_config.resolve(who.role_id, who.instance_id, who.routing_tier).backend

        engine = backend(member)
        status = self.concurrency.status()
        limits = status["effective"]
        keep = int(engine == self.pm_backend and limits[engine] > 1)
        return (len(active) < limits["global_limit"] - status["reserved_chat"]
                and sum(backend(a) == engine for a in active) < limits[engine] - keep
                and self.concurrency.available(engine, pm_backend=self.pm_backend) > 0)

    def stage_execution(self, stack, submit, spec, order, role):
        if self._review_attachment:
            raise PolicyViolationError("验收附件不能用于并行开发工单")
        # Do not take the coordinator's workspace lock on a worker thread.
        session = ReviewSession(binding=next(self.model_bindings(order)))
        with session.active():
            runner = self._runner(spec.project_id, order)
            runner._check_grant(order)
            stage = stack.enter_context(_execution_stage(self.workspace, order))
            future = submit(runner._stage_execution, stage, spec, order.model_copy(deep=True), role)

        def finish(**kwargs):
            adopt_stage(session)
            return runner.run_member_execution(prepared=(stage, future), **kwargs)

        return future, finish

    def run_member_execution(self, **kwargs):
        order = kwargs["work_order"]
        runner = self._review_runner(kwargs["spec"].project_id, [order], order.base_snapshot, member=order)
        return runner.run_member_execution(**kwargs)

    def run_pm_review(self, *, changeset=None, base_files=None, **kwargs):
        runner = self._review_runner(kwargs["brief"].project_id, kwargs["work_orders"], kwargs["current_snapshot"])
        return runner.run_pm_review(changeset=changeset, base_files=base_files, **kwargs)

    def run_pm_incremental_analysis(self, **kwargs):
        return self._runner(kwargs["brief"].project_id).run_pm_incremental_analysis(
            **kwargs, available_tiers=tuple(sorted(self.harness_config.tier_bindings)))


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
        runner = cls(policy, WorkspaceManager(root), model=model, timeout_seconds=45, total_timeout_seconds=45,
                     event_sink=activity)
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
