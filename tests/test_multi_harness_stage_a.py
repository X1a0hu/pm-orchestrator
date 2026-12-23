"""Offline integration coverage for local harnesses and promotion boundaries."""

import json
import os
import sqlite3
import subprocess
import sys
from types import SimpleNamespace

import pytest

from pm_orchestrator import harnesses as h, models as m
from pm_orchestrator.interfaces import ApprovalRequiredError, OrchestratorError, PolicyViolationError
from pm_orchestrator.orchestrator import create_orchestrator
from pm_orchestrator.state import StateStore
from pm_orchestrator.workspace import WorkspaceManager


FAKE = r'''
import json, os, sys
from pathlib import Path

args = sys.argv
codex = Path(args[0]).name == "codex"
if args[1] == "sandbox":
    legacy = Path(__file__).with_name("legacy-cli").exists()
    if args[2:] == ["--help"]:
        print("Commands:\n  linux   Run on Linux" if legacy else "Usage: codex sandbox [OPTIONS] [COMMAND]...")
        sys.exit()
    assert args[2:] == (["linux"] if legacy else []) + [
        "-c", 'sandbox_mode="workspace-write"', "--", "/bin/sh", "-c", "cat input > output"]
    Path("output").write_text(Path("input").read_text())
    sys.exit()
if args[1] in ("app-server", "acp"):
    sys.exit(2)  # Legacy CLI fixture exercises the fallback path.
if "--version" in args:
    print("1.2.3")
    sys.exit()
if "login" in args:
    print("Logged in" if os.getenv("CODEX_HOME") == "/logged" else "Not logged in", file=sys.stderr)
    sys.exit()
if "usage" in args:
    print('{"status":"ready"}')
    sys.exit()
assert not any(key in os.environ for key in ("PROD_TEST", "PM_AUTH_TOKEN", "OPENAI_API_KEY", "AWS_SECRET"))
assert not Path(".env").exists() and not Path(".pm-agent").exists()
assert Path.cwd().name.startswith(("pm-stage-", "pm-readonly-"))
if not codex and "--input-format" in args:
    assert "-p" not in args and args[args.index("--input-format")+1] == "stream-json"
    line = sys.stdin.read()
    assert line.endswith("\n") and json.loads(line)["event"] == "user"
    prompt = json.loads(line)["message"]["content"]
else:
    prompt = sys.stdin.read() if codex else args[args.index("-p") + 1]
    assert codex or len(prompt.encode()) <= 65536
schema = json.loads(Path(args[args.index("--output-schema" if codex else "--json-schema")+1]).read_text())
kind = schema["title"]
data = json.loads(prompt.splitlines()[-1])
assert set(schema["required"]) == set(schema["properties"])
if codex:
    print(json.dumps(dict(type="turn.started", detail="never-publish-secret")), flush=True)
else:
    print(json.dumps(dict(event="init", init={})))
    print(json.dumps(dict(event="step_update", step_update=dict(step_type="tool",
        tool_name="write_to_file", detail="never-publish-secret"))), flush=True)
with Path(__file__).with_name("log").open("a") as log:
    print(kind, data.get("work_order", {}).get("instance_id", ""), file=log)
if kind == "Reply":
    out = dict(reply="ready", plan="build", write_scope=["backend","frontend","qa","ui","devops"])
elif kind == "RequirementBrief":
    members = []
    for who in ("backend", "frontend", "ui", "qa", "devops"):
        role = "implementer" if who in ("backend", "frontend") else who
        members.append(dict(instance_id="implementer-"+who if role=="implementer" else who,
            role_id=role, deliverable_owner_for=[] if role=="qa" else ["A"], rationale="release" if role=="devops" else who,
            write_scope=[who+"/**"]))
    out = dict(project_id="p", user_request="build", summary="build", selected_members=members,
        acceptance_criteria=[dict(id="A", description="pass", verifiable_by="qa")])
elif kind == "Proposal":
    a = data["assignment"]
    out = dict(instance_id=a["instance_id"], role_id=a["role_id"], design_summary="plan", round_number=1)
elif kind == "UnifiedSpec":
    out = dict(project_id="p", summary="build", version=1, status="reviewing", shared_file_owners="{}",
        clauses=[dict(clause_id="C", title="change", details="build", related_criteria_ids=["A"],
                      owner_instance_id="implementer-backend", required_reviewers=["ui","implementer-frontend","qa","devops"])],
        acceptance_criteria=data["brief"]["acceptance_criteria"],
        preservation_contract=dict(preserved_behaviors=["pass"], allowed_changes=["impl"],
                                   baseline_checks=["true"], regression_checks=["test -f backend/new"]))
elif kind == "SpecReview":
    out = dict(reviewer_instance_id=data["reviewer_instance_id"], role_id=data["role_id"], spec_version=1,
        round_number=1, clause_feedbacks=[dict(clause_id="C",decision="approve",basis_or_conflict="ok")])
elif kind == "_ExternalExecutionReport":
    who = data["work_order"]["instance_id"]
    assert codex == (who not in ("implementer-frontend","ui"))
    if not codex:
        assert "--sandbox" in args and "--dangerously-skip-permissions" in args
    out = dict(summary="done", criteria_claimed=["A"])
    if who == "qa":
        out.update(verification_passed=True, proposed_verification_commands=["test -f backend/new && echo host-ok"])
    elif who == "devops" and not Path(__file__).with_name("skip-release").exists():
        assert "read-only" in args
        out.update(requested_operations=[dict(tool_name="deploy_release",operation="deploy release",
            target_environment="production",diff_summary="new",impact="public",rollback_plan="restore")])
    elif who.startswith("implementer"):
        folder = Path(who.split("-")[1])
        folder.mkdir(exist_ok=True)
        (folder/"new").write_text("ok")
elif kind == "IncrementalPlan":
    out = dict(feedback=data["feedback"], summary="check", affected_criteria_ids=["A"],
               affected_roles=data["brief"]["selected_members"][:1])
elif kind == "ReviewReport":
    out = dict(review_id="r", project_id="p", spec_version=1, snapshot_hash=data["current_snapshot"],
        verdict="accepted", summary="ok", code_accepted=True, criteria_statuses=[dict(criterion_id="A",
        status="verified", evidence_ids=[e["evidence_id"] for e in data["evidence"]])])
else:
    raise AssertionError(kind)
if codex:
    Path(args[args.index("-o")+1]).write_text(json.dumps(out))
else:
    print(json.dumps(dict(event="result",result=dict(status="SUCCESS", structured_output=out))))
'''


@pytest.fixture
def fakes(tmp_path, monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setenv("PM_CODEX_HOME", "/logged")
    for key in ("PROD_TEST", "PM_AUTH_TOKEN", "AWS_SECRET"):
        monkeypatch.setenv(key, "secret")
    for name, key in [("codex", "PM_CODEX_BIN"), ("agy", "PM_ANTIGRAVITY_BIN")]:
        path = tmp_path / name
        path.write_text(f"#!{sys.executable}\n" + FAKE)
        path.chmod(0o700)
        monkeypatch.setenv(key, str(path))
    root = tmp_path / "repo"
    root.mkdir()
    (root / ".env").write_text("EXAMPLE=private")
    return root


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux-only sandbox probe")
@pytest.mark.parametrize("legacy", [False, True])
def test_codex_sandbox_cli_syntax(fakes, legacy):
    if legacy:
        (fakes.parent / "legacy-cli").touch()
    assert h.codex_sandbox() is True


def test_agy_large_prompt(fakes):
    runner = h.AntigravityHarnessRunner(None, WorkspaceManager(fakes))
    prompt = "长" * 22000 + '\n{}'
    assert runner.complete_json([{"content": prompt}], m.RequirementBrief).project_id == "p"


def test_probe_and_config(fakes, monkeypatch):
    monkeypatch.setenv("PM_CODEX_HOME", "/missing")
    status, agy, api = h.probe_all_harnesses(fakes)
    assert status.available and not status.authenticated and "codex login" in status.detail
    assert agy.authenticated and not api.authenticated
    monkeypatch.setenv("PM_CODEX_HOME", "/logged")
    assert h.probe_codex().authenticated
    sub2api_home = fakes.parent / "codex-sub2api"
    sub2api_home.mkdir()
    (sub2api_home / "config.toml").write_text(
        'model_provider = "custom"\nmodel = "gpt-6.2-astra"\n'
        '[model_providers.custom]\nname = "sub2api"\nbase_url = "https://sub.example/v1"\n'
        'experimental_bearer_token = "tok"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("PM_CODEX_HOME", str(sub2api_home))
    sub_status = h.probe_codex()
    assert sub_status.authenticated and sub_status.default_model == "gpt-6.2-astra" and "sub2api" in sub_status.detail
    store = h.CustomAPIConfigStore(fakes)
    monkeypatch.setenv("OPENAI_API_KEY", "fallback")
    assert store.resolve().api_key == "fallback"
    view = store.update(preset="deepseek", api_key="sk-test-1234")
    assert view.masked_api_key == "sk-****1234" and "test" not in view.model_dump_json()
    assert store.path.stat().st_mode & 0o777 == 0o600
    assert store.resolve().base_url == "https://api.deepseek.com/v1"
    for key in ("", None):
        store.update(api_key=key, model="other")
        assert store.resolve().api_key == "sk-test-1234"
    with pytest.raises(OrchestratorError, match="API Key"):
        store.update(preset="openai")
    assert store.update(preset="openai", api_key="sk-different-key").base_url is None
    assert h.probe_all_harnesses(fakes)[2].default_model == "gpt-4.1-mini"


def test_migration(tmp_path):
    path = tmp_path / "db"
    with StateStore(path) as store:
        store.create_project("p", "request", "hash")
    with sqlite3.connect(path) as db:
        db.execute("ALTER TABLE project_meta DROP COLUMN harness_config")
    db.close()
    with StateStore(path) as store:
        assert store.list_projects()[0].harness_config == m.ProjectHarnessConfig()
        config = m.ProjectHarnessConfig(default_backend="codex")
        store.set_project_meta("p", harness_config=config)
        store.set_project_meta("p", workspace_path="/repo")
        assert store.get_project_detail("p").harness_config == config


@pytest.mark.parametrize("case", ["ok", "scope", "ownership", "symlink", "hardlink", "fifo", "protected",
                                  "secret", "drift", "readonly", "verification"])
def test_gate(tmp_path, case):
    ws = WorkspaceManager(tmp_path)
    for name in [".env", ".env.dev", ".env.example", ".git/config", ".pm-agent/token", "a.key", "a.pem",
                 "node_modules/file", ".venv/file", "src/edit", "src/remove"]:
        path = tmp_path / name
        path.parent.mkdir(exist_ok=True)
        path.write_text("old\n")
    base = ws.capture_file_hashes()
    order = SimpleNamespace(instance_id="me", write_scope=[] if case == "readonly" else ["src/**"])
    spec = SimpleNamespace(shared_file_owners={"src/remove": "other"} if case == "ownership" else {})
    phase = m.Phase.VERIFICATION if case == "verification" else m.Phase.EXECUTION
    with h.StagingWorkspace(ws) as stage:
        assert set(stage.staging_before) == {".env.example", "src/edit", "src/remove"}
        src = stage.root / "src"
        (src / "edit").write_text("new\n")
        (src / "remove").unlink()
        (src / "add").write_text("new\n")
        (src / "add").chmod(0o755)
        if case == "scope":
            (stage.root / "outside").touch()
        if case == "secret":
            (src / ".env").touch()
        if case == "protected":
            (src / ".pm-agent").mkdir()
        if case == "symlink":
            (src / "link").symlink_to(tmp_path)
        if case == "hardlink":
            (src / "link").hardlink_to(src / "add")
        if case == "fifo":
            os.mkfifo(src / "pipe")
        if case == "drift":
            (tmp_path / "src/remove").write_text("external")
        before = ws.compute_snapshot()
        args = stage.root, stage.staging_before, ws, base, order, spec, phase
        if case != "ok":
            with pytest.raises(PolicyViolationError):
                h.PromotionGate.promote(*args)
            assert ws.compute_snapshot() == before
        else:
            assert h.PromotionGate.promote(*args) == ["src/add", "src/edit", "src/remove"]
            assert (tmp_path / "src/add").stat().st_mode & 0o111
            assert {p.change_type for p in ws.build_changeset(base).patches} == {"added", "modified", "deleted"}
            assert "-old" in ws.diff_file("src/edit", base_files=base).unified_diff


def test_python_self_check_does_not_prevent_asset_promotion(tmp_path):
    ws = WorkspaceManager(tmp_path)
    base = ws.capture_file_hashes()
    order = SimpleNamespace(instance_id="web", write_scope=["static/**", "tests/**"])
    spec = SimpleNamespace(shared_file_owners={})
    with h.StagingWorkspace(ws) as stage:
        (stage.root / "static").mkdir()
        (stage.root / "tests").mkdir()
        asset = b"RIFF\x00\x00\x00\x00WEBPVP8 "
        (stage.root / "static/peak.webp").write_bytes(asset)
        (stage.root / "tests/test_asset.py").write_text(
            'from pathlib import Path\ndef test_asset():\n    assert Path("static/peak.webp").read_bytes()[8:12] == b"WEBP"\n')
        subprocess.run([sys.executable, "-I", "-m", "pytest", "-q"], cwd=stage.root,
                       check=True, timeout=30, env={**os.environ, "PYTEST_ADDOPTS": ""})
        assert (stage.root / "tests/__pycache__").is_dir() and (stage.root / ".pytest_cache").is_dir()
        args = stage.root, stage.staging_before, ws, base, order, spec, m.Phase.EXECUTION
        assert h.PromotionGate.promote(*args) == ["static/peak.webp", "tests/test_asset.py"]
        assert (tmp_path / "static/peak.webp").read_bytes() == asset
        assert not (tmp_path / "tests/__pycache__").exists() and not (tmp_path / ".pytest_cache").exists()


@pytest.mark.parametrize("name", ["__pycache__", ".pytest_cache"])
def test_cache_symlinks_still_rejected(tmp_path, name):
    ws = WorkspaceManager(tmp_path)
    with h.StagingWorkspace(ws) as stage:
        (stage.root / name).symlink_to(tmp_path, target_is_directory=True)
        with pytest.raises(PolicyViolationError, match="Forbidden staging entry"):
            list(h._files(stage.root, reject=True))


@pytest.mark.skipif(os.name != "posix", reason="native byte filenames")
@pytest.mark.parametrize("raw", [b"\xffbad", b"\x01control", b"src\\edit"])
def test_unaddressable_entries_are_audited_but_never_copied(tmp_path, raw):
    ws = WorkspaceManager(tmp_path)
    name = os.fsdecode(raw)
    path = tmp_path / name
    path.write_bytes(b"original")
    base = ws.capture_file_hashes()
    assert json.dumps(base, ensure_ascii=False).encode()
    assert ws.list_files() == [] and ws.diff_since_snapshot(base) == []
    key, = base
    with pytest.raises(PolicyViolationError):
        ws.write_file(key, "tamper", write_scope=["."])
    with h.StagingWorkspace(ws) as stage:
        assert not stage.staging_before and not (stage.root / name).exists()
        (stage.root / name).touch()
        with pytest.raises(PolicyViolationError):
            list(h._files(stage.root, reject=True))
    assert path.read_bytes() == b"original"
    path.write_bytes(b"new")
    assert ws.compute_snapshot() != ws.snapshot_for(base)
    assert ws.diff_since_snapshot(base) == [key]
    patch, = ws.build_changeset(base).patches
    assert patch.truncated and not patch.unified_diff


def test_mixed(fakes):
    config = m.ProjectHarnessConfig(default_backend="codex", default_model="reviewer", role_bindings={
        "ui": {"backend": "antigravity", "model": "flash"}, "implementer": {"backend": "codex", "model": "coder"},
        "implementer-frontend": {"backend": "antigravity", "model": "flash"}})
    releases = []

    def release(**args):
        releases.append(args)
        return m.CommandExecutionRecord(command=args["operation"], environment=args["target_environment"],
                                        exit_code=0, stdout_excerpt="released")

    pm = create_orchestrator(fakes, harness_config=config, release_executor=release)
    with pm.store:
        view = pm.start_project("build", project_id="p", change_intent=m.ChangeIntent.REFACTOR)
        assert view.status == "waiting_approval", view
        assert not releases
        request, = view.pending_approvals
        result = pm.approve_and_resume("p", request.approval_id, approved=True, approver="test")
        assert result.status == "completed", result
        assert result.deployed_to_production and len(releases) == 1
        assert (fakes.parent / "log").read_text().count("_ExternalExecutionReport devops") == 1
        detail = pm.store.get_project_detail("p")
        assert detail.harness_config == config
        qa = next(e for e in detail.evidence if e.role_id == "qa")
        assert qa.passed and qa.check_kind == "command_verification"
        assert qa.commands[0].stdout_excerpt.strip() == "host-ok"
        events = [e for e in detail.events if e.event_type == "harness.activity"]
        assert {e.payload["backend"] for e in events} == {"codex", "antigravity"}
        assert "never-publish-secret" not in str(events)


def test_stream_limits(tmp_path, monkeypatch):
    for code, error in [("import time; time.sleep(5)", "timeout"), ("print('x'*10000)", "output limit")]:
        monkeypatch.setattr(h, "_OUTPUT_LIMIT", 1024)
        with pytest.raises(OrchestratorError, match=error):
            h._stream([sys.executable, "-c", code], tmp_path, "codex", "", .5, lambda line: None)


def test_command_resume_without_cli(tmp_path, monkeypatch):
    monkeypatch.setenv("PM_ANTIGRAVITY_BIN", "/missing")
    config = m.ProjectHarnessConfig(default_backend="antigravity")
    pm = create_orchestrator(tmp_path, harness_config=config)
    with pm.store:
        role = pm.registry.get("qa")
        spec = m.UnifiedSpec(project_id="p", version=1, status="reviewing", summary="check",
            clauses=[dict(clause_id="c", owner_instance_id="qa", title="test", details="test")],
            acceptance_criteria=[dict(id="A", description="test", verifiable_by="qa")])
        snapshot = pm.workspace.compute_snapshot()
        order = m.WorkOrder(order_id="o", project_id="p", instance_id="qa", role_id="qa", title="test",
            goal="test", spec_version=1, phase="verification", allowed_tools=["run_command"], base_snapshot=snapshot)
        order.status = m.WorkOrderStatus.IN_PROGRESS
        pm.policy.issue(order)
        with pytest.raises(ApprovalRequiredError) as exc:
            pm.policy.check_operation(project_id="p", work_order=order, role=role, tool_name="run_command",
                operation="echo approved", target_environment="production", artifact_version=snapshot)
        request = exc.value.approval_request
        decision = m.ApprovalDecision(approval_id=request.approval_id, approved=True, approver="user",
            operation=request.operation, artifact_version=snapshot)
        args = dict(role=role, work_order=order, spec=spec, approvals=[decision], approval_requests=[request])
        deliverable, evidence = pm.runner.run_member_execution(**args)
        assert deliverable.self_check_commands[0].stdout_excerpt.strip() == "approved"
        assert not any(e.passed for e in evidence)
        (tmp_path / "changed").touch()
        with pytest.raises(PolicyViolationError):
            pm.runner.run_member_execution(**args)
        pm.policy.revoke(order, "done")


def test_search_and_sanitization(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PATH", "/bin")
    monkeypatch.delenv("PM_CODEX_BIN", raising=False)
    monkeypatch.setenv("GEMINI_API_KEY", "gemini")
    monkeypatch.setenv("OPENAI_API_KEY", "openai")
    monkeypatch.setenv("PM_CODEX_HOME", "/custom")
    binary = tmp_path / ".local/bin/codex"
    binary.parent.mkdir(parents=True)
    binary.touch(mode=0o700)
    assert h._binary("codex") == str(binary)
    assert "GEMINI_API_KEY" not in h._env("codex")
    assert "CODEX_HOME" not in h._env("antigravity")
    assert "OPENAI_API_KEY" not in h._env("codex")


def test_cli_status(fakes, capsys):
    from pm_orchestrator.cli import main
    assert main(["harnesses", "--workspace", str(fakes)]) == 0
    statuses = json.loads(capsys.readouterr().out)
    assert [s["backend"] for s in statuses] == ["codex", "antigravity", "custom_api"]
