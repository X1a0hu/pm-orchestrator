"""A pinned evidence bundle is visible in each review sandbox, never in project files."""

import hashlib
import json
import os
import stat
import subprocess
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from pm_orchestrator import harnesses as h, models as m, review_evidence as r
from pm_orchestrator.cli import DemoRunner
from pm_orchestrator.interfaces import PolicyViolationError, WorkspaceChangedError
from pm_orchestrator.policy import PolicyEngine
from pm_orchestrator.registry import RoleRegistry
from pm_orchestrator.workspace import WorkspaceManager

pytestmark = pytest.mark.skipif(os.name != "posix", reason="Private POSIX evidence directories")


def _digest(data):
    return hashlib.sha256(data).hexdigest()


@pytest.fixture
def context(tmp_path, monkeypatch):
    monkeypatch.setattr(h, "codex_sandbox", lambda: True)
    host = tmp_path / "host"
    monitor = host / ".pm-agent/monitor"
    monitor.mkdir(parents=True, mode=0o700)
    monkeypatch.setattr(r, "_HOST_ROOT", host)
    package = monitor / "case"
    package.mkdir(mode=0o700)

    def install(files):
        sums = ""
        for name, data in files.items():
            path = package / name
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            path.write_bytes(data)
            path.chmod(0o600)
            sums += f"{_digest(data)}  ./{name}\n"
        manifest = package / "SHA256SUMS"
        manifest.write_text(sums)
        manifest.chmod(0o600)
        return r.ReviewEvidence(package="case", manifest_sha256=_digest(manifest.read_bytes()))

    entries = {"report.md": b"untrusted text", "before/file.txt": b"baseline",
               "after/screen.png": b"\x89PNG\r\n\x1a\nimage", "after/print.pdf": b"%PDF-review",
               "after/log.json": b"{}", "review.patch": b"--- before"}
    bundle = install(entries)
    root = tmp_path / "candidate"
    workspace = WorkspaceManager(root)
    (root / "file.txt").write_text("candidate")
    snapshot = workspace.compute_snapshot()
    cfg = m.ProjectHarnessConfig(default_backend="codex")
    policy = PolicyEngine()
    demo = DemoRunner("contract", workspace, policy)
    brief = demo.run_pm_intake(project_id="p", user_request="Review", available_roles=[], workspace_files=[])
    spec = demo.run_pm_synthesize_spec(brief=brief, proposals=[])
    qa = m.WorkOrder(order_id="q", project_id="p", phase="verification", role_id="qa", instance_id="qa-1",
                     title="QA", goal="Review", spec_version=1, base_snapshot=snapshot, criteria_ids=["AC1"],
                     allowed_tools=["list_files", "read_file", "search_files", "diff_file"])
    runner = h.RoutingAgentRunner(policy, workspace, cfg)
    return SimpleNamespace(**locals())


def test_original_qa_and_pm_see_verified_private_copies(context, monkeypatch):
    c = context
    roots = []

    def invoke(backend, binary, env, root, writable, model, prompt, schema, *args, **kwargs):
        roots.append(root)
        assert not writable and backend == "codex" and not kwargs.get("lease")
        assert c.bundle.manifest_sha256 in prompt and "view_image" in prompt and "sha256sum -c" in prompt
        assert str(c.package) not in prompt
        folder = root / "review-evidence"
        assert stat.S_IMODE(folder.stat().st_mode) == 0o500
        assert (root / "file.txt").read_text() == "candidate"
        for name, original in c.entries.items():
            assert (folder / name).read_bytes() == original
            assert stat.S_IMODE((folder / name).stat().st_mode) == 0o400
            assert not (folder / name).samefile(c.package / name)
        assert subprocess.run(["sha256sum", "-c", "SHA256SUMS"], cwd=folder, capture_output=True).returncode == 0
        assert c.workspace.compute_snapshot() == c.snapshot
        if schema["title"] == "_ExternalExecutionReport":
            return json.dumps(dict(summary="observed", criteria_claimed=["AC1"], verification_passed=False))
        assert schema["title"] == "ReviewReport"
        return json.dumps(dict(review_id="r", project_id="p", snapshot_hash=c.snapshot, spec_version=1,
                               summary="Incomplete", verdict="blocked",
                               criteria_statuses=[dict(criterion_id="AC1", status="unverified")]))

    monkeypatch.setattr(h, "_binary", lambda *a: "fake-codex")
    monkeypatch.setattr(h, "_env", lambda *a: {})
    monkeypatch.setattr(h, "run_primary", invoke)
    c.runner.attach_review_evidence(c.qa, c.snapshot, c.bundle)
    delivery, evidence = c.runner.run_member_execution(spec=c.spec, work_order=c.qa,
                                                       role=RoleRegistry.load_default().get("qa"))
    assert not delivery.changed_files and not evidence[0].passed
    result = c.runner.run_pm_review(brief=c.brief, spec=c.spec, work_orders=[c.qa],
        deliverables=[delivery], evidence=evidence, diff_findings={}, current_snapshot=c.snapshot)
    assert result.verdict == "blocked"
    assert len(set(roots)) == 2 and not any(p.exists() for p in roots)
    assert not (c.root / "review-evidence").exists() and c.workspace.compute_snapshot() == c.snapshot


@pytest.mark.parametrize("problem", ["unlisted", "drift", "manifest", "link", "dir_link", "hardlink",
                                      "perms", "exec", "script", "token", "private", "traversal", "duplicate"])
def test_disallow_unsafe_evidence(context, problem):
    c = context
    bundle = c.bundle
    file = c.package / "report.md"
    if problem == "unlisted":
        (c.package / "other").write_text("extra")
    elif problem == "drift":
        file.write_text("changed")
    elif problem == "manifest":
        (c.package / "SHA256SUMS").write_text("other")
    elif problem in ("link", "hardlink"):
        prior = c.package.parent / "original"
        file.rename(prior)
        (file.symlink_to if problem == "link" else file.hardlink_to)(prior)
    elif problem == "dir_link":
        prior = c.package.parent / "original"
        c.package.rename(prior)
        c.package.symlink_to(prior, target_is_directory=True)
    elif problem in ("perms", "exec"):
        file.chmod(0o644 if problem == "perms" else 0o700)
    elif problem == "script":
        bundle = c.install(c.entries | {"check.py": b"print(1)"})
    elif problem == "token":
        bundle = c.install(c.entries | {"auth_token.txt": b"data"})
    elif problem == "private":
        bundle = c.install(c.entries | {"sample.txt": b"-----BEGIN PRIVATE KEY-----"})
    elif problem in ("traversal", "duplicate"):
        manifest = c.package / "SHA256SUMS"
        name = "../outside.txt" if problem == "traversal" else "report.md"
        manifest.write_text(manifest.read_text() + f"{_digest(file.read_bytes())}  {name}\n")
        bundle = r.ReviewEvidence(package="case", manifest_sha256=_digest(manifest.read_bytes()))
    with pytest.raises(PolicyViolationError):
        c.runner.attach_review_evidence(c.qa, c.snapshot, bundle)


@pytest.mark.parametrize("problem", ["qa_backend", "pm_backend", "write", "command", "other", "drift", "collision"])
def test_reject_unsupported_context(context, problem):
    c = context
    if problem in {"qa_backend", "pm_backend"}:
        c.cfg.role_bindings[problem.split("_")[0]] = m.RoleHarnessBinding(backend="custom_api")
    elif problem == "write":
        c.qa.write_scope.append("tests")
    elif problem == "command":
        c.qa.allowed_tools.append("run_command")
    elif problem == "other":
        c.runner.attach_review_evidence(c.qa, c.snapshot, c.bundle)
        c.qa.order_id = "other"
        with pytest.raises(PolicyViolationError):
            c.runner.run_member_execution(spec=c.spec, work_order=c.qa, role=RoleRegistry.load_default().get("qa"))
        return
    elif problem == "drift":
        (c.root / "file.txt").write_text("changed")
    elif problem == "collision":
        (c.root / "review-evidence").mkdir()
    with pytest.raises((PolicyViolationError, WorkspaceChangedError)):
        c.runner.attach_review_evidence(c.qa, c.snapshot, c.bundle)
    with pytest.raises(ValidationError):
        r.ReviewEvidence(package="../outside", manifest_sha256=c.bundle.manifest_sha256)


@pytest.mark.parametrize("location", ["stage", "host", "project"])
def test_changed_read_only_inputs_rejected_on_exit(context, location):
    c = context
    with h.StagingWorkspace(c.workspace) as stage:
        with pytest.raises((PolicyViolationError, WorkspaceChangedError)):
            with c.bundle.staged(stage.root, c.workspace, c.snapshot):
                if location == "project":
                    (c.root / "file.txt").write_text("changed")
                else:
                    path = (c.package if location == "host" else stage.root / "review-evidence") / "report.md"
                    mode = path.stat().st_mode
                    path.chmod(0o600)
                    path.write_text("changed")
                    path.chmod(mode)
    assert not (c.root / "review-evidence").exists()


def test_verification_handoff_requires_two_itemized_reports_on_new_candidate(context, monkeypatch):
    c = context
    c.qa.dependencies = ["dev"]
    c.qa.status = m.WorkOrderStatus.AWAITING_REVIEW
    old = m.Deliverable(order_id="dev", instance_id="dev-1", role_id="implementer", spec_version=1,
        base_snapshot="base", result_snapshot="earlier", summary="Need browser",
        unresolved_issues=["browser unavailable", "no isolated service"],
        help_requests=[dict(request_id="help", work_order_id="dev", from_instance_id="dev-1",
                            needed_capability="browser", discovered_dependency="no browser",
                            suggested_role_id="qa-1", blocks_current_order=False)])
    digest = r.VerificationHandoff.fingerprint(old)
    handoff = r.VerificationHandoff(old, digest)
    assert handoff.matches(old, c.qa, digest)
    assert not handoff.matches(old, c.qa, "wrong")
    assert not handoff.matches(old.model_copy(update={"unresolved_issues": ["changed"]}), c.qa, digest)
    blocked = old.model_copy(deep=True)
    blocked.help_requests[0].blocks_current_order = True
    assert not handoff.matches(blocked, c.qa, handoff.fingerprint(blocked))
    c.runner.attach_review_evidence(c.qa, c.snapshot, c.bundle, handoff=handoff)

    def invoke(backend, binary, env, root, writable, model, prompt, schema, *args, **kwargs):
        assert not writable and "no isolated service" in prompt
        items = [dict(issue_number=n, verified=True, finding="observed", artifact=path)
                 for n, path in enumerate(["after/screen.png", "after/log.json"], 1)]
        if schema["title"] == "_HandoffExecution":
            return json.dumps(dict(summary="checked", criteria_claimed=["AC1"], verification_passed=True,
                                   handoff_checks=items))
        assert schema["title"] == "_HandoffReview"
        return json.dumps(dict(review_id="r", project_id="p", snapshot_hash=c.snapshot, spec_version=1,
                               summary="OK", verdict="accepted", code_accepted=True, handoff_checks=items,
                               criteria_statuses=[dict(criterion_id="AC1", status="verified")]))

    monkeypatch.setattr(h, "_binary", lambda *a: "fake-codex")
    monkeypatch.setattr(h, "_env", lambda *a: {})
    monkeypatch.setattr(h, "run_primary", invoke)
    delivery, evidence = c.runner.run_member_execution(spec=c.spec, work_order=c.qa,
                                                       role=RoleRegistry.load_default().get("qa"))
    assert set(handoff.checks) == {"qa"}
    report = c.runner.run_pm_review(brief=c.brief, spec=c.spec, work_orders=[c.qa],
        deliverables=[old, delivery], evidence=evidence, diff_findings={}, current_snapshot=c.snapshot)
    before = set()

    def resolved():
        return handoff.resolved(old, (c.qa, set(), before), evidence, report, c.bundle)

    assert resolved() and len(old.unresolved_issues) == 2
    before.add(evidence[0].evidence_id)
    assert not resolved()
    before.clear()
    evidence[0].passed = False
    assert not resolved()
    evidence[0].passed = True
    report.blocking_reasons.append("unverified")
    assert not resolved()
    report.blocking_reasons.clear()
    for actor in ("qa", "pm"):
        checks = handoff.checks.pop(actor)
        assert not resolved()
        handoff.checks[actor] = checks[:1]
        assert not resolved()
        handoff.checks[actor] = [checks[0], checks[0]]
        assert not resolved()
        for changed in ({"verified": False}, {"artifact": "nonexistent"}, {"finding": " "}):
            handoff.checks[actor] = [checks[0], checks[1].model_copy(update=changed)]
            assert not resolved()
        handoff.checks[actor] = checks
    assert resolved()
