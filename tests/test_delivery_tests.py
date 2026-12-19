"""Delivery tests never require a configured Trip service or model credentials."""

import json
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import Event
import xml.etree.ElementTree as ET

import pytest

from pm_orchestrator import delivery_tests as delivery
from pm_orchestrator.cancellation import Stopped, stop_signal


@pytest.fixture
def report(tmp_path):
    workbench = tmp_path / "test_workbench.py"
    workbench.write_text("async def test_browser_workbench(): pass\n")
    xml = tmp_path / "report.xml"
    suite = ET.Element("testsuite")
    for module, name in (("test_workbench", "test_browser_workbench"),
                         ("test_workbench", "test_gap_replay_duplicate_eof_and_expiry"),
                         ("test_tools", "test_real_stdio_across_async_tasks")):
        ET.SubElement(suite, "testcase", classname="tests." + module, name=name)
    for width in (375, 768, 1440):
        case = ET.SubElement(suite, "testcase", classname="tests.test_workbench", name=f"test_live_workbench[{width}]")
        ET.SubElement(case, "skipped", message="No isolated live workbench port provided by QA")

    def check():
        ET.ElementTree(suite).write(xml)
        return delivery._read_report(xml, workbench)

    return suite, workbench, check


def test_counts_only_executed_tests_and_reports_live_skips(report):
    result = json.loads(json.dumps(report[-1]()))
    assert (result["passed"], result["browser_passed"], result["skipped"]) == (3, 1, 3)
    assert "跳过 3 项" in result["summary"]


@pytest.mark.parametrize("case", ["empty", "failed", "browser_skip", "wrong_skip", "missing_browser",
                                   "missing_parameterized_test", "missing_node", "missing_mcp"])
def test_rejects_incomplete_suite(report, case):
    suite, workbench, check = report
    if case == "empty":
        suite.clear()
    elif case == "failed":
        ET.SubElement(suite[0], "failure")
    elif case == "browser_skip":
        ET.SubElement(suite[0], "skipped", message="no playwright")
    elif case == "wrong_skip":
        suite[-1][0].set("message", "missing browser")
    elif case == "missing_parameterized_test":
        workbench.write_text("async def test_browser_more(width): pass\n")
    else:
        del suite[{"missing_browser": 0, "missing_node": 1, "missing_mcp": 2}[case]]
    with pytest.raises(RuntimeError):
        check()


@pytest.mark.parametrize("stop", [True, False])
def test_stop_and_timeout_reap_the_runner(tmp_path, monkeypatch, stop):
    running = []
    cancel = Event()
    popen = subprocess.Popen

    def launch(*args, **kwargs):
        proc = popen(*args, **kwargs)
        running.append(proc)
        if stop:
            cancel.set()
        return proc

    monkeypatch.setattr(delivery, "_network_filter", lambda file: None)
    monkeypatch.setattr(delivery, "_sandbox", lambda *args: [sys.executable, "-I", "-c", "import time; time.sleep(30)"])
    monkeypatch.setattr(subprocess, "Popen", launch)
    token = stop_signal.set(cancel)
    try:
        with pytest.raises(Stopped if stop else RuntimeError):
            delivery.run_tests(tmp_path, python=Path(sys.executable), browsers=tmp_path, timeout=1)
    finally:
        stop_signal.reset(token)
    assert len(running) == 1 and running[0].returncode is not None


@pytest.mark.skipif(sys.platform != "linux", reason="bubblewrap requires Linux")
def test_namespace_hides_host_and_denies_network(tmp_path):
    try:
        helper = delivery._bwrap()
    except RuntimeError:
        pytest.skip("bubblewrap is not installed")
    probe = subprocess.run([helper, "--unshare-all", "--unshare-user", "--disable-userns",
                            "--ro-bind", "/usr", "/usr", "--symlink", "usr/lib", "/lib",
                            "--symlink", "usr/lib64", "/lib64", "--", "/usr/bin/true"],
                           capture_output=True, timeout=5)
    if probe.returncode:
        pytest.skip("Linux user namespaces are unavailable")
    candidate = tmp_path / "candidate"
    (candidate / "tests").mkdir(parents=True)
    secret = tmp_path / "outside"
    secret.write_text("must remain hidden")
    browsers = tmp_path / "browsers"
    (browsers / "chromium_headless_shell-123").mkdir(parents=True)
    (browsers / "unrelated").write_text("must remain hidden")
    report = tmp_path / "report"
    report.touch()
    venv = tmp_path / "venv"
    (venv / "bin").mkdir(parents=True)
    (venv / "pyvenv.cfg").write_text("home = /usr/bin\n")
    python = venv / "bin" / "python"
    python.symlink_to("/usr/bin/python3")
    with tempfile.TemporaryFile() as rules:
        delivery._network_filter(rules)
        cmd = delivery._sandbox(candidate, python, browsers, report, rules.fileno())
        code = """
from pathlib import Path
import socket, sys
assert not Path(sys.argv[1]).exists()
assert not Path('/browsers/unrelated').exists()
for path in ('/candidate', '/venv', '/browsers/chromium_headless_shell-123'):
    try:
        Path(path, 'write').touch()
    except OSError:
        pass
    else:
        raise AssertionError('mount is writable')
for family in (socket.AF_INET, socket.AF_INET6, socket.AF_UNIX):
    try:
        socket.socket(family)
    except PermissionError:
        pass
    else:
        raise AssertionError('socket creation was allowed')
Path('/tmp/test').touch()
Path('/home/test/test').touch()
Path('/report.xml').write_text('isolated')
"""
        subprocess.run([*cmd, "-I", "-S", "-c", code, str(secret)], env={}, pass_fds=(rules.fileno(),),
                       check=True, timeout=10)
    assert report.read_text() == "isolated"
    assert secret.read_text() == "must remain hidden"
