"""Check host baseline parsing and tool resolution in isolated workspaces."""

import os
import sys
from pathlib import Path

import pytest

from pm_orchestrator import models as m
from pm_orchestrator.interfaces import ApprovalRequiredError, OrchestratorError
from pm_orchestrator.policy import PolicyEngine
from pm_orchestrator.registry import RoleRegistry
from pm_orchestrator.workspace import WorkspaceManager


@pytest.fixture
def run_check(tmp_path):
    workspace = WorkspaceManager(tmp_path)
    order = m.WorkOrder(order_id="baseline", project_id="p", role_id="qa", instance_id="qa@baseline",
                        phase=m.Phase.VERIFICATION, title="baseline", goal="check", spec_version=1,
                        base_snapshot="snap", allowed_tools=["run_command"])
    role = RoleRegistry.load_default().get("qa")

    def check(command, *, qa=False):
        order.instance_id = "qa-integration" if qa else "qa@baseline"
        return workspace.run_command(command, project_id="p", role=role, work_order=order, policy=PolicyEngine())

    return check


@pytest.mark.parametrize("command", [
    "执行 `touch marker` 并归档结果。",
    "请检查当前环境",
    "test -f x; touch marker",
    "echo $(touch marker)",
    "echo `touch marker`",
    "true\ntouch marker",
    "true && touch marker",
    "echo ok > marker",
    'sh -c "touch marker"',
    "Run the baseline checks",
    "python -c 'incomplete",
])
def test_malformed_baseline_never_launches_a_process(run_check, monkeypatch, command):
    def reject(*args, **kwargs):
        pytest.fail("a rejected baseline must not start a process")

    monkeypatch.setattr("subprocess.Popen", reject)
    with pytest.raises(OrchestratorError):
        run_check(command)


def test_policy_runs_before_parsing(run_check):
    with pytest.raises(ApprovalRequiredError):
        run_check("printenv > marker")


@pytest.mark.skipif(os.name != "posix", reason="POSIX host tool names")
@pytest.mark.parametrize("qa", [False, True])
def test_venv_python_and_pytest_without_injecting_path(tmp_path, monkeypatch, run_check, qa):
    venv = tmp_path / ".venv"
    (venv / "bin").mkdir(parents=True)
    (venv / "pyvenv.cfg").write_text(f"home = {Path(sys.executable).resolve().parent}\n")
    (venv / "bin/python").symlink_to(sys.executable)
    (tmp_path / "pytest.py").write_text("import os; print(os.getenv('PATH'))\n")
    monkeypatch.setenv("PATH", "/empty")
    result = run_check("pytest -q", qa=qa)
    assert result.exit_code == 0 and result.stdout_excerpt.strip() == "/empty"
    result = run_check('python -c "print(1); print(2)"', qa=qa)
    assert result.exit_code == 0 and result.stdout_excerpt.splitlines() == ["1", "2"]


@pytest.mark.skipif(os.name != "posix", reason="POSIX host tool names")
def test_uv_outside_workspace_and_bare_python3(tmp_path, monkeypatch, run_check):
    home = tmp_path.parent / (tmp_path.name + "-home")
    tool = home / ".local/bin/uv"
    tool.parent.mkdir(parents=True)
    tool.write_text("#!/bin/sh\necho local-uv\n")
    tool.chmod(0o700)
    (home / "python3").symlink_to(sys.executable)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", str(home))
    assert run_check("uv --version").stdout_excerpt.strip() == "local-uv"
    assert run_check('python -c "print(42)"').stdout_excerpt.strip() == "42"


def test_candidate_can_find_browser_cache_without_sharing_home_or_credentials(tmp_path, monkeypatch):
    import subprocess

    workspace = WorkspaceManager(tmp_path / "project")
    workspace.write_file("visible", "test", write_scope=["visible"])
    cache = tmp_path / "host-cache" / "ms-playwright"
    cache.mkdir(parents=True)
    monkeypatch.setenv("XDG_CACHE_HOME", str(cache.parent))
    monkeypatch.delenv("PLAYWRIGHT_BROWSERS_PATH", raising=False)
    monkeypatch.setenv("TRAVEL_WORKBENCH_QA_PORT", "12345")
    monkeypatch.setenv("OPENAI_API_KEY", "private")
    order = m.WorkOrder(order_id="r", project_id="p", role_id="qa", instance_id="qa@regression",
                        phase=m.Phase.VERIFICATION, title="test", goal="test", spec_version=1,
                        base_snapshot="snap", allowed_tools=["run_command"])

    def run(args, cwd, env, timeout, validate_lease):
        validate_lease()
        assert cwd != Path(workspace.root_path) and (cwd / "visible").read_text() == "test"
        assert env["HOME"] == env["TMPDIR"] and env["HOME"] != str(cwd)
        assert env["PLAYWRIGHT_BROWSERS_PATH"] == str(cache)
        assert "TRAVEL_WORKBENCH_QA_PORT" not in env and "OPENAI_API_KEY" not in env
        return subprocess.CompletedProcess(args, 0, "passed", "")

    monkeypatch.setattr(workspace, "_launch_command", run)
    workspace.run_command("python -m pytest -q -rs", project_id="p", role=RoleRegistry.load_default().get("qa"),
                          policy=PolicyEngine(), work_order=order)
