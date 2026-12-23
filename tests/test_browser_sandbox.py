"""Run the QA launcher against an isolated test interpreter and a synthetic browser cache."""

import json
import os
import subprocess
import sys
from pathlib import Path
from threading import Event

import pytest

from pm_orchestrator import delivery_tests
from pm_orchestrator import models as m
from pm_orchestrator.cancellation import Stopped, stop_signal
from pm_orchestrator.interfaces import (
    CandidateChangedError,
    OrchestratorError,
    PolicyViolationError,
)
from pm_orchestrator.policy import PolicyEngine
from pm_orchestrator.registry import RoleRegistry
from pm_orchestrator.workspace import WorkspaceManager

pytestmark = pytest.mark.skipif(sys.platform != 'linux', reason='Linux sandbox')


@pytest.fixture
def project(tmp_path, monkeypatch):
    root = tmp_path / 'candidate'
    (root / 'tests').mkdir(parents=True)
    (root / 'tests/test_app.py').touch()
    (root / '.env').write_text('hidden')
    (root / 'private').touch()
    venv = root / '.venv'
    (venv / 'bin').mkdir(parents=True)
    (venv / 'bin/python').symlink_to(sys.executable)
    (venv / 'bin/other').touch()
    (venv / 'private').touch()
    (venv / 'pyvenv.cfg').write_text('home = /usr/bin\ninclude-system-site-packages = false\n')
    package = venv / 'lib' / f'python{sys.version_info.major}.{sys.version_info.minor}' / 'site-packages'
    (package / 'playwright').mkdir(parents=True)
    # This probe stands in for pytest, so tests need neither a downloaded browser nor a second pytest installation.
    probe = package / 'pytest.py'
    cache = tmp_path / 'ms-playwright'
    (cache / 'chromium_headless_shell-123').mkdir(parents=True)
    (cache / 'private').touch()
    (cache / 'chromium-456').symlink_to(tmp_path, target_is_directory=True)
    monkeypatch.setenv('XDG_CACHE_HOME', str(tmp_path))
    monkeypatch.delenv('PLAYWRIGHT_BROWSERS_PATH', raising=False)
    for name in ('PM_AUTH_TOKEN', 'OPENAI_API_KEY', 'TRAVEL_WORKBENCH_QA_PORT', 'PYTEST_ADDOPTS'):
        monkeypatch.setenv(name, 'do-not-inherit')
    ws = WorkspaceManager(root)
    policy = PolicyEngine()
    role = RoleRegistry.load_default().get('qa')

    def run(command, *, actor='qa', permitted=None, **kwargs):
        order = m.WorkOrder(project_id='p', order_id='q', instance_id=actor, role_id=role.id, phase='verification',
            title='verify', goal='verify', spec_version=1, base_snapshot=ws.compute_snapshot(), status='in_progress',
            allowed_tools=['run_command'], allowed_environments=['isolated'], read_scope=['tests'],
            allowed_commands=[command if permitted is None else permitted])
        grant = policy.issue(order)
        try:
            result = ws.run_command(command, project_id='p', work_order=order, role=role, policy=policy,
                                    artifact_version=order.base_snapshot, **kwargs)
            assert result.command == command and result.snapshot_hash == order.base_snapshot
            assert result.attempt_id == grant.attempt_id and result.sandboxed and result.verification_eligible
            return result
        finally:
            policy.revoke(order, 'done')

    return ws, run, probe


@pytest.mark.parametrize('case', ['unrelated', 'cache_alias', 'cache_inside_project', 'no_playwright', 'binary', 'firefox'])
def test_other_commands_keep_the_regular_sandbox_and_timeout(project, monkeypatch, tmp_path, case):
    ws, run, probe = project
    root = Path(ws.root_path)
    command = 'python -m pytest -q'
    if case == 'unrelated':
        command = 'python -c pass'
    elif case == 'cache_alias':
        alias = tmp_path / 'linked/ms-playwright'
        alias.parent.mkdir()
        alias.symlink_to(tmp_path / 'ms-playwright', target_is_directory=True)
        monkeypatch.setenv('PLAYWRIGHT_BROWSERS_PATH', str(alias))
    elif case == 'cache_inside_project':
        cache = root / 'ms-playwright'
        cache.mkdir()
        monkeypatch.setenv('PLAYWRIGHT_BROWSERS_PATH', str(cache))
    elif case == 'no_playwright':
        (probe.parent / 'playwright').rmdir()
    elif case == 'firefox':
        cache = tmp_path / 'ms-playwright'
        (cache / 'chromium_headless_shell-123').rename(cache / 'firefox-123')
    elif case == 'binary':
        python = root / '.venv/bin/python'
        python.unlink()
        python.write_text('not the host interpreter')
        python.chmod(0o700)
        monkeypatch.setenv('PATH', str(python.parent))

    def launch(args, cwd, env, timeout, validate_lease):
        assert timeout == 30 and any(a.endswith('/_command_sandbox.py') for a in args)
        if case in ('cache_alias', 'cache_inside_project'):
            assert 'PLAYWRIGHT_BROWSERS_PATH' not in env
        return subprocess.CompletedProcess(args, 0, '', '')

    monkeypatch.setattr(ws, '_launch_command', launch)
    run(command)


def test_redirected_runtime_never_mounted(project, monkeypatch, tmp_path):
    ws, run, _ = project
    config = Path(ws.root_path) / '.venv/pyvenv.cfg'
    config.rename(tmp_path / 'outside')
    config.symlink_to(tmp_path / 'outside')
    monkeypatch.setattr(delivery_tests, '_bwrap', lambda: Path('/trusted/bwrap'))
    monkeypatch.setattr(ws, '_launch_command', lambda *a, **kw: pytest.fail('unexpected launch'))
    with pytest.raises(PolicyViolationError, match='重定向'):
        run('pytest -q')


@pytest.mark.parametrize('actor,command,seconds', [
    ('qa@baseline', 'python -m pytest -q tests/test_workbench.py', None),
    ('qa@baseline', 'python -m pytest -q tests/test_web.py', 30),
    ('qa', 'python -m pytest -q tests/test_workbench.py tests/test_web.py', None),
    ('qa', 'python -m pytest -q -rs', 17),
    ('qa', 'pytest -q', None),
    ('qa', 'python3 -m pytest tests/test_app.py::test_example', None),
])
def test_original_pytest_selection_lease_and_timeout(project, monkeypatch, actor, command, seconds):
    ws, run, _ = project
    monkeypatch.setattr(delivery_tests, '_bwrap', lambda: Path('/trusted/bwrap'))

    def launch(args, cwd, env, timeout, validate_lease, *, pass_fds):
        validate_lease()
        assert args[args.index('--') + 1:] == ['/venv/bin/python', '-m', 'pytest', *command.partition('pytest')[2].split()]
        assert timeout == (180 if seconds is None else seconds)
        assert args[0] == '/trusted/bwrap' and '--unshare-all' in args and '--disable-userns' in args
        assert '--bind' not in args and str(pass_fds[0]) == args[args.index('--seccomp') + 1]
        assert os.fstat(pass_fds[0]).st_size > 0
        assert (cwd / 'tests/test_app.py').exists() and not (cwd / 'private').exists()
        assert env['PLAYWRIGHT_BROWSERS_PATH'] == '/browsers' and env['PYTHONPATH'] == '/candidate/src'
        assert 'do-not-inherit' not in env.values()
        assert not {'PM_AUTH_TOKEN', 'OPENAI_API_KEY', 'TRAVEL_WORKBENCH_QA_PORT'} & env.keys()
        return subprocess.CompletedProcess(args, 1, 'failed', 'diagnostic')

    monkeypatch.setattr(ws, '_launch_command', launch)
    with pytest.raises(PolicyViolationError, match='未授权该命令'):
        run(command + ' -s', actor=actor, permitted=command)
    result = run(command, actor=actor, **({'timeout_seconds': seconds} if seconds is not None else {}))
    assert result.exit_code == 1 and result.stdout_excerpt == 'failed' and result.stderr_excerpt == 'diagnostic'


@pytest.fixture
def namespace():
    try:
        helper = delivery_tests._bwrap()
    except RuntimeError:
        pytest.skip('bubblewrap is unavailable')
    probe = subprocess.run([helper, '--unshare-all', '--unshare-user', '--disable-userns', '--ro-bind', '/usr', '/usr',
                            '--symlink', 'usr/lib', '/lib', '--symlink', 'usr/lib64', '/lib64', '--', '/usr/bin/true'],
                           capture_output=True, check=False, timeout=5)
    if probe.returncode:
        pytest.skip('Linux user namespaces are unavailable')


def test_namespace_hides_host_and_denies_network_writes_and_unrelated_runtime_files(project, namespace):
    ws, run, probe = project
    before = ws.compute_snapshot()
    probe.write_text(f'''
import json, mimetypes, os, shutil, socket, sys
from pathlib import Path
assert mimetypes.guess_type('index.html')[0] == 'text/html'
assert Path.cwd() == Path('/candidate') and Path('tests/test_app.py').is_file()
assert all(Path(shutil.which(name)).samefile(sys.executable) for name in ('python', 'python3'))
for name in ({ws.root_path!r}, 'private', '.env', '/venv/private', '/venv/bin/other',
             '/browsers/private', '/browsers/chromium-456', '/etc/hosts'):
    assert not Path(name).exists(), name
for folder in ('/candidate', '/venv/lib', '/browsers/chromium_headless_shell-123'):
    assert Path(folder).is_dir()
    try:
        Path(folder, 'write').touch()
    except OSError:
        continue
    raise AssertionError('writable dependency')
for family in (socket.AF_INET, socket.AF_INET6, socket.AF_UNIX):
    try:
        socket.socket(family)
    except PermissionError:
        continue
    raise AssertionError('socket creation allowed')
assert 'do-not-inherit' not in os.environ.values()
Path('/tmp/scratch').touch()
print('x' * 40000, file=sys.stderr)
print(json.dumps(sys.argv[1:]))
''')
    result = run('python -m pytest -q tests/test_app.py')
    assert result.exit_code == 0, result.stderr_excerpt
    assert json.loads(result.stdout_excerpt) == ['-q', 'tests/test_app.py']
    assert len(result.stderr_excerpt) == 8192 and ws.compute_snapshot() == before


@pytest.mark.parametrize('stop', [False, True])
def test_timeout_and_stop_reap_bubblewrap(project, namespace, monkeypatch, stop):
    _, run, probe = project
    probe.write_text('import time; time.sleep(30)')
    started, cancel = [], Event()
    popen = subprocess.Popen

    def launch(*args, **kwargs):
        proc = popen(*args, **kwargs)
        started.append(proc)
        if stop:
            cancel.set()
        return proc

    monkeypatch.setattr(subprocess, 'Popen', launch)
    token = stop_signal.set(cancel)
    try:
        with pytest.raises(Stopped if stop else OrchestratorError) as error:
            run('python -m pytest -q', timeout_seconds=1)
        if not stop:
            assert '超过 1 秒' in str(error.value) and '/venv/' not in str(error.value)
    finally:
        stop_signal.reset(token)
    assert len(started) == 1 and started[0].returncode is not None


def test_browser_sandbox_unavailable_cannot_fall_back(project, monkeypatch):
    ws, run, _ = project

    def missing():
        raise RuntimeError('unavailable')

    monkeypatch.setattr(delivery_tests, '_bwrap', missing)
    monkeypatch.setattr(ws, '_launch_command', lambda *a, **kw: pytest.fail('unexpected launch'))
    with pytest.raises(PolicyViolationError, match='unavailable'):
        run('pytest -q')


@pytest.mark.parametrize('drift', ['stage', 'source'])
def test_browser_result_rejected_on_drift(project, monkeypatch, drift):
    ws, run, _ = project
    monkeypatch.setattr(delivery_tests, '_bwrap', lambda: Path('/trusted/bwrap'))

    def launch(args, cwd, *a, **kwargs):
        (cwd if drift == 'stage' else Path(ws.root_path)).joinpath('other').touch()
        return subprocess.CompletedProcess(args, 0, 'passed', '')

    monkeypatch.setattr(ws, '_launch_command', launch)
    with pytest.raises(CandidateChangedError):
        run('pytest -q')
