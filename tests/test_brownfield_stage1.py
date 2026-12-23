import hashlib
import os
from concurrent.futures import ThreadPoolExecutor

import pytest

from pm_orchestrator.interfaces import OrchestratorError, PolicyViolationError
from pm_orchestrator.workspace import WorkspaceManager


@pytest.mark.parametrize("name", [".env", ".env.local", "nested/secret.pem", "user.key", "id_rsa.pub",
                                  "id_ed25519", "service-credentials-prod.json"])
def test_sensitive_paths_never_exposed(tmp_path, name):
    ws = WorkspaceManager(tmp_path)
    path = tmp_path / name
    path.parent.mkdir(exist_ok=True)
    path.write_text("SECRET")
    base = ws.capture_file_hashes()
    for action in (lambda: ws.read_file(name), lambda: ws.read_file_chunk(name),
                   lambda: ws.search_files("SECRET", glob_pattern=name),
                   lambda: ws.write_file(name, "x", write_scope=["."]),
                   lambda: ws.edit_file(name, [{"target": "SECRET", "replacement": ""}], write_scope=["."]),
                   lambda: ws.diff_file(name, base_files=base)):
        with pytest.raises(PolicyViolationError):
            action()
    assert not ws.search_files("SECRET")["matches"]
    assert name not in ws.list_files()
    path.write_text("NEW_SECRET")
    changes = ws.build_changeset(base)
    assert changes.truncated and "SECRET" not in changes.model_dump_json()
    assert not (tmp_path / ".pm-agent/blobs" / base[name]).exists()


def test_discovery_search_and_binary(tmp_path):
    ws = WorkspaceManager(tmp_path)
    (tmp_path / ".gitignore").write_text("dist/\nbuild/\ncoverage/\n*.tmp\n!ok.tmp\n")
    for directory in ("dist", "build", "coverage", "tests"):
        (tmp_path / directory).mkdir()
        (tmp_path / directory / "main.py").write_text("needle\n")
    for name in (".env.example", ".env.sample", ".env.template", "ok.tmp", "bad.tmp"):
        ws.write_file(name, "Needle.\nNext", write_scope=["."])
    (tmp_path / "huge").write_bytes(b"needle" + b"a" * 1048576)
    for name, body in (("binary", b"needle\0"), ("invalid", b"needle\xff")):
        (tmp_path / name).write_bytes(body)
        with pytest.raises(OrchestratorError, match="binary"):
            ws.read_file(name)
    ctx = ws.build_repository_context()
    assert ctx.total_files == 6 and ctx.key_files == ["tests/main.py"]
    assert "Python" in ctx.detected_stack and "pytest" in ctx.test_entrypoints
    assert ws.build_repository_context(max_files=1).truncated
    assert len(ws.search_files("needle.")["matches"]) == 4
    assert ws.search_files("needle", case_sensitive=True)["matches"] == [
        dict(path="tests/main.py", line_number=1, line="needle", context=["needle"])]
    assert ws.search_files("^need.*", regex=True, max_results=1)["truncated"]
    with pytest.raises(OrchestratorError):
        ws.search_files("(", regex=True)
    assert "dist/main.py" in ws.capture_file_hashes()


def test_atomic_hunks_and_ranges(tmp_path):
    ws = WorkspaceManager(tmp_path)
    path = tmp_path / "src.py"
    original = b"first\r\nsecond\r\nthird\r\nthird\r\n"
    path.write_bytes(original)
    path.chmod(0o750)
    chunk = ws.read_file_chunk("src.py", start_line=2, end_line=3)
    assert chunk["sha256"] == hashlib.sha256(original).hexdigest()
    assert chunk["total_lines"] == 4 and chunk["numbered_content"] == "2: second\n3: third\n"
    assert ws.read_file("src.py", start_line=2, end_line=2) == "second\r\n"
    assert len(ws.read_file_chunk("src.py", max_bytes=4)["numbered_content"]) == 4
    edits = [{"target": "first", "replacement": "second"}, {"target": "second", "replacement": "a\nb"}]
    for target in ("", "missing", "third", "irst"):
        with pytest.raises(OrchestratorError):
            ws.edit_file("src.py", [edits[0], dict(target=target, replacement="")], write_scope=["."])
        assert path.read_bytes() == original
    for opts in (dict(write_scope=[]), dict(write_scope=["tests/**"]),
                 dict(write_scope=["."], shared_file_owners={"src.py": "other"})):
        with pytest.raises(PolicyViolationError):
            ws.edit_file("src.py", edits, **opts)
    result = ws.edit_file("src.py", edits, expected_sha256=chunk["sha256"], write_scope=["."])
    assert path.read_bytes() == b"second\r\na\r\nb\r\nthird\r\nthird\r\n"
    assert path.stat().st_mode & 0o777 == 0o750
    assert result["after_sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
    assert result["edits_applied"] == 2 and result["before_sha256"] == chunk["sha256"]
    with pytest.raises(OrchestratorError, match="Stale"):
        ws.edit_file("src.py", edits, expected_sha256=chunk["sha256"], write_scope=["."])


def test_persistent_baseline_and_budgets(tmp_path):
    ws = WorkspaceManager(tmp_path)
    (tmp_path / "old").write_text("gone\n")
    (tmp_path / "file").write_text("before\n")
    snapshot, base = ws.compute_snapshot(), ws.capture_file_hashes()
    (tmp_path / "old").unlink()
    (tmp_path / "file").write_text("after\n")
    ws.write_file("new", "hello", write_scope=["."])
    restored = WorkspaceManager(tmp_path)
    changes = restored.build_changeset(base)
    assert changes.base_snapshot == snapshot and changes.result_snapshot == ws.compute_snapshot()
    assert [p.change_type for p in changes.patches] == ["modified", "added", "deleted"]
    assert not changes.truncated
    assert "-before\n+after\n" in changes.patches[0].unified_diff
    assert changes.patches[1].unified_diff.startswith("--- /dev/null")
    assert "-gone" in changes.patches[2].unified_diff
    assert restored.diff_file("file", base_files=base) == changes.patches[0]
    assert restored.build_changeset(base, paths=["old"]).patches == changes.patches[2:]
    small = restored.build_changeset(base, max_patch_chars=7, max_total_chars=10)
    assert small.truncated and sum(len(p.unified_diff) for p in small.patches) == 10
    with pytest.raises(PolicyViolationError):
        restored.diff_file("../host", base_files=base)


def test_evidence_page_shares_the_existing_preview_budget_across_visible_changes(tmp_path):
    ws = WorkspaceManager(tmp_path)
    (tmp_path / "first").write_text("old")
    (tmp_path / "removed").write_text("gone")
    base = ws.capture_file_hashes()
    (tmp_path / "removed").unlink()
    (tmp_path / "first").write_text("changed" * 4000)
    (tmp_path / ".env.local").write_text("secret-content")
    for i in range(8):
        (tmp_path / f"module-{i}.py").write_text("added" * 4000)
    preview = ws.build_changeset(base, max_patch_chars=8000, max_total_chars=32000, preview_files=100)
    assert preview.result_snapshot == ws.compute_snapshot() and preview.truncated
    assert len(preview.patches) == 10 and preview.patches[-1].path == "removed"
    assert {p.change_type for p in preview.patches} == {"modified", "deleted", "added"}
    assert all(p.unified_diff for p in preview.patches) and all(p.truncated for p in preview.patches[:-1])
    assert sum(len(p.unified_diff) for p in preview.patches) <= 32000
    assert ".env.local" not in preview.model_dump_json() and "secret-content" not in preview.model_dump_json()
    limited = ws.build_changeset(base, preview_files=3)
    assert limited.truncated and len(limited.patches) == 3


def test_same_root_compare_and_swap_and_alias_guards(tmp_path):
    a, b = WorkspaceManager(tmp_path), WorkspaceManager(tmp_path / ".")
    assert a.lock is b.lock
    a.write_file("file", "old", write_scope=["."])
    sha = a.capture_file_hashes()["file"]

    def update(ws):
        try:
            ws.edit_file("file", [dict(target="old", replacement="older")], expected_sha256=sha, write_scope=["."])
            return True
        except OrchestratorError:
            return False

    with ThreadPoolExecutor(2) as pool:
        assert sum(pool.map(update, [a, b])) == 1
    (tmp_path / "link").symlink_to(tmp_path / "file")
    os.link(tmp_path / "file", tmp_path / "hard")
    for name in ("link", "hard", ".venv/file"):
        with pytest.raises(PolicyViolationError):
            a.edit_file(name, [dict(target="older", replacement="x")], write_scope=["."])
