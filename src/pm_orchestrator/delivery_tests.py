"""Run the travel workbench's offline suite in a disposable Linux namespace."""

from __future__ import annotations

import ctypes
import errno
import os
from pathlib import Path
import re
import signal
import subprocess
import tempfile
import time
import xml.etree.ElementTree as ET

from pm_orchestrator.cancellation import checkpoint


_WORKBENCH = "tests.test_workbench"
_LIVE = {f"test_live_workbench[{width}]" for width in (375, 768, 1440)}
_SKIP_REASON = "No isolated live workbench port provided by QA"
_PYTEST = (
    "-B", "-I", "-m", "pytest", "-c", "/dev/null", "--rootdir=/candidate", "--confcutdir=/candidate",
    "-o", "pythonpath=/candidate/src", "-o", "asyncio_mode=auto", "-o", "asyncio_default_fixture_loop_scope=function",
    "-p", "pytest_asyncio.plugin", "-p", "no:cacheprovider", "-q", "-rs", "--tb=short", "--junitxml=/report.xml", "tests",
)


def _bwrap() -> Path:
    # Ubuntu may grant unprivileged user namespaces only to the installed Codex helper.
    helpers = sorted(Path("/opt/pm-orchestrator").glob("codex-*/codex-resources/bwrap"), reverse=True)
    for path in [*helpers, Path("/usr/bin/bwrap")]:
        if path.is_file() and os.access(path, os.X_OK):
            info = path.stat()
            if info.st_uid == 0 and not info.st_mode & 0o022:
                return path
    raise RuntimeError("离线验证需要受信任的 bubblewrap 与 Linux 用户命名空间")


def _network_filter(file) -> None:
    """Deny socket creation even on the sandbox's own loopback. Pipes and socketpair still work."""
    lib = ctypes.CDLL("libseccomp.so.2")
    lib.seccomp_init.restype = ctypes.c_void_p
    ctx = ctypes.c_void_p(lib.seccomp_init(0x7FFF0000))  # SCMP_ACT_ALLOW
    if not ctx:
        raise RuntimeError("无法初始化离线测试的 seccomp 规则")
    try:
        number = lib.seccomp_syscall_resolve_name(b"socket")
        deny = 0x00050000 | errno.EACCES  # SCMP_ACT_ERRNO
        if (number < 0 or lib.seccomp_rule_add_array(ctx, deny, number, 0, None)
                or lib.seccomp_export_bpf(ctx, file.fileno())):
            raise RuntimeError("无法生成离线测试的网络限制规则")
        file.seek(0)
    finally:
        lib.seccomp_release(ctx)


def browser_runtimes(browsers: Path) -> list[Path]:
    """A Playwright cache can also contain unrelated projects and linked installations."""
    return [path for path in browsers.iterdir()
            if re.fullmatch(r"(?:chromium(?:_headless_shell)?|ffmpeg)-\d+", path.name)
            and not path.is_symlink() and path.is_dir()]


def browser_sandbox(candidate: Path, browsers: Path, filter_fd: int, *, workspace: Path | None = None,
                    configs=("/etc/ssl/openssl.cnf", "/etc/ssl/certs", "/etc/mime.types")) -> list[str]:
    """Shared read-only runtime for offline browser checks. Callers add only their own dependencies."""
    if not browsers.is_dir() or not (candidate / "tests").is_dir():
        raise RuntimeError("候选测试目录或 Playwright 浏览器缓存不存在")
    if any((candidate / name).exists() for name in (".env", ".git", ".pm-agent", "config/servers_config.json")):
        raise RuntimeError("离线测试只接受不含私有配置和运行状态的独立候选目录")
    cmd = [str(_bwrap()), "--unshare-all", "--unshare-user", "--disable-userns", "--die-with-parent",
           "--new-session", "--hostname", "pm-test", "--seccomp", str(filter_fd),
           "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp", "--dir", "/home/test",
           "--symlink", "usr/bin", "/bin", "--symlink", "usr/lib", "/lib", "--symlink", "usr/lib64", "/lib64"]
    for path in ("/usr/bin", "/usr/lib", "/usr/lib64", "/usr/share", "/etc/ld.so.cache", "/etc/fonts",
                 "/etc/localtime", "/var/cache/fontconfig", *configs):
        if workspace is not None:
            runtime = Path(path).resolve()
            if runtime.is_relative_to(workspace) or workspace.is_relative_to(runtime):
                raise RuntimeError("项目目录与命令运行时重叠，拒绝执行")
        cmd.extend(("--ro-bind-try", path, path))
    # Never mount the whole parent of a cache path. It can contain unrelated host data.
    chromium = False
    for path in browser_runtimes(browsers):
        chromium |= path.name.startswith("chromium")
        cmd.extend(("--ro-bind", str(path), f"/browsers/{path.name}"))
    if not chromium:
        raise RuntimeError("未安装 Playwright Chromium，无法执行浏览器回归")
    return [*cmd, "--ro-bind", str(candidate), "/candidate", "--chdir", "/candidate"]


def _sandbox(candidate: Path, python: Path, browsers: Path, report: Path, filter_fd: int) -> list[str]:
    root = python.parent.parent.resolve()
    if not python.is_file() or python.parent.name != "bin" or not (root / "pyvenv.cfg").is_file():
        raise RuntimeError("请指定已安装旅行项目测试依赖的虚拟环境 bin/python")
    cmd = browser_sandbox(candidate, browsers, filter_fd)
    return [*cmd, "--ro-bind", str(root), "/venv", "--bind", str(report), "/report.xml",
            "--", f"/venv/bin/{python.name}"]


def _read_report(report: Path, workbench: Path) -> dict:
    # Read structured results rather than inferring success from pytest's last line.
    if report.stat().st_size > 16 * 1024 * 1024:
        raise RuntimeError("pytest 报告超出大小限制")
    try:
        cases = ET.parse(report).iter("testcase")
    except ET.ParseError as exc:
        raise RuntimeError("pytest 未生成有效的 JUnit 报告") from exc
    passed, browsers, skipped = 0, [], []
    seen = set()
    for case in cases:
        module, name = case.get("classname", ""), case.get("name", "")
        node = f"{module}::{name}"
        if case.find("failure") is not None or case.find("error") is not None:
            raise RuntimeError(f"离线用例失败：{node}")
        skip = case.find("skipped")
        if skip is not None:
            reason = skip.get("message", "")
            if module != _WORKBENCH or name not in _LIVE or reason != _SKIP_REASON or name in skipped:
                raise RuntimeError(f"离线用例意外跳过：{node}（{reason[:300]}）")
            skipped.append(name)
            continue
        passed += 1
        base = name.partition("[")[0]
        seen.add((module, base))
        if module == _WORKBENCH and base.startswith("test_browser_"):
            browsers.append(base)
    if not passed:
        raise RuntimeError("pytest 未通过任何用例")
    if not browsers:
        raise RuntimeError("未执行 Playwright 浏览器用例")
    if not workbench.is_file() or workbench.resolve() != workbench or workbench.stat().st_nlink != 1:
        raise RuntimeError("无法核对候选版本的浏览器测试清单")
    expected = set(re.findall(r"^(?:async\s+)?def\s+(test_browser_\w+)\s*\(", workbench.read_text(), re.M))
    expected.add("test_browser_workbench")
    missing = expected - set(browsers)
    if missing:
        raise RuntimeError("遗漏浏览器用例：" + ", ".join(sorted(missing)))
    for key in ((_WORKBENCH, "test_gap_replay_duplicate_eof_and_expiry"),
                ("tests.test_tools", "test_real_stdio_across_async_tasks")):
        if key not in seen:
            raise RuntimeError(f"缺少 Node 或 MCP 回归：{key[1]}")
    summary = f"离线测试通过 {passed} 项，含浏览器 {len(browsers)} 项"
    if skipped:
        summary += f"。未配置独立 QA 服务，跳过 {len(skipped)} 项真实服务测试"
    return dict(passed=passed, skipped=len(skipped), browser_passed=len(browsers),
                skipped_tests=skipped, summary=summary)


def _tail(log) -> str:
    log.seek(max(0, os.fstat(log.fileno()).st_size - 6000))
    return log.read().decode("utf-8", errors="replace").strip()


def run_tests(candidate: Path, *, python: Path, browsers: Path, timeout: int = 600, on_progress=None) -> dict:
    """Test a sanitized candidate using trusted, read-only dependencies. Never fall back to host pytest."""
    checkpoint()
    if timeout <= 0:
        raise RuntimeError("离线测试超时时限必须为正数")
    env = dict(HOME="/home/test", TMPDIR="/tmp", LANG="C.UTF-8", PATH="/venv/bin:/usr/bin:/bin",
               PLAYWRIGHT_BROWSERS_PATH="/browsers", PYTEST_DISABLE_PLUGIN_AUTOLOAD="1", ANONYMIZED_TELEMETRY="False")
    try:
        candidate = Path(candidate).resolve()
        with tempfile.TemporaryDirectory(prefix="pm-tests-") as folder, tempfile.TemporaryFile() as rules, \
                tempfile.TemporaryFile() as log:
            report = Path(folder) / "report.xml"
            report.touch(mode=0o600)
            _network_filter(rules)
            cmd = _sandbox(candidate, Path(python).absolute(), Path(browsers).resolve(), report, rules.fileno())
            if on_progress:
                on_progress("正在隔离环境中执行完整离线测试，包含 Node、MCP 与 Chromium")
            checkpoint()
            started = time.monotonic()
            last = started
            with subprocess.Popen([*cmd, *_PYTEST], env=env, cwd=folder, stdin=subprocess.DEVNULL,
                                  stdout=log, stderr=subprocess.STDOUT, pass_fds=(rules.fileno(),),
                                  start_new_session=True) as proc:
                try:
                    while proc.poll() is None:
                        checkpoint()
                        now = time.monotonic()
                        if now - started >= timeout:
                            raise RuntimeError(f"离线测试超过 {timeout} 秒")
                        if on_progress and now - last >= 10:
                            last = now
                            on_progress(f"离线测试仍在进行，已运行 {int(now - started)} 秒")
                        try:
                            proc.wait(timeout=0.2)
                        except subprocess.TimeoutExpired:
                            pass
                finally:
                    if proc.poll() is None:
                        # Killing bubblewrap tears down the PID namespace, including detached Chromium children.
                        try:
                            os.killpg(proc.pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
            checkpoint()
            if proc.returncode:
                raise RuntimeError(f"隔离测试失败（退出码 {proc.returncode}）\n{_tail(log)}")
            result = _read_report(report, candidate / "tests" / "test_workbench.py")
    except (OSError, UnicodeError) as exc:
        raise RuntimeError(f"无法执行离线验证：{exc}") from exc
    if on_progress:
        on_progress(result["summary"])
    return result
