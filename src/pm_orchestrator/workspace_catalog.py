"""Read the workbench sidebar without activating or migrating other workspaces."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

from pm_orchestrator.memory import redact
from pm_orchestrator.project_session import WorkspacePaths
from pm_orchestrator.workspace import _linked, _opaque_path
from pm_orchestrator.workspace_history import valid_paths


def has_database(root: Path) -> bool:
    db = root / '.pm-agent' / 'state.db'
    try:
        return (not _linked(db.parent) and not _linked(db) and db.is_file()
                and db.stat().st_nlink == 1 and db.stat().st_size > 0)
    except OSError:
        return False


def _nearby(roots: list[Path], paths: WorkspacePaths) -> list[Path]:
    # Look one level deep in project containers. Never walk an entire disk,
    # follow a link, or enumerate a parent above an allowed root.
    containers = [*roots, *paths.allowed]
    for root in roots:
        if paths.allowed or root.parent.is_relative_to(Path.home()):
            containers.append(root.parent)
    found = set()
    for folder in valid_paths([str(p) for p in containers if p != p.parent], paths):
        if has_database(folder):
            found.add(folder)
        try:
            for child in folder.iterdir():
                if (child.name.startswith('.') or child.name in {'node_modules', '__pycache__'}
                        or _opaque_path(child.name) or _linked(child) or not has_database(child)):
                    continue
                found.add(child)
        except OSError:
            continue
    return valid_paths(sorted(map(str, found)), paths)


def _summary(db: Path, include_sessions: bool) -> dict:
    # StateStore bootstraps the schema on open. Discovery must leave even a
    # legacy database untouched and see committed changes in an active WAL.
    wal = db.with_name(db.name + '-wal')
    shm = db.with_name(db.name + '-shm')
    for sidecar in (wal, shm, db.with_name(db.name + '-journal')):
        if _linked(sidecar) or (sidecar.exists() and (not sidecar.is_file() or sidecar.stat().st_nlink != 1)):
            raise OSError('工作区状态文件不可用')
    uri = db.absolute().as_uri() + '?mode=ro'
    if not wal.exists() or not wal.stat().st_size:
        uri += '&immutable=1'  # Avoid creating journal files for a closed workspace.
    elif not shm.exists():
        raise OSError('工作区日志暂时不可用')
    with closing(sqlite3.connect(uri, uri=True, timeout=0.1)) as conn:
        conn.execute('PRAGMA query_only=ON')
        conn.execute('PRAGMA trusted_schema=OFF')
        columns = {row[1] for row in conn.execute('PRAGMA table_info(project_meta)')}
        source = 'FROM project_meta m JOIN projects p USING(project_id)'
        if 'session_state' in columns:
            source += " WHERE m.session_state='active'"
        if not include_sessions:
            return {'session_count': conn.execute('SELECT count(*) ' + source).fetchone()[0]}
        title = "COALESCE(NULLIF(m.title,''),p.user_request)" if 'title' in columns else 'p.user_request'
        rows = conn.execute(f'SELECT m.project_id, m.created_at, {title} {source} ORDER BY m.updated_at DESC, p.rowid DESC')
        sessions = [{'project_id': pid, 'created_at': created, 'title': ' '.join(redact(text).split())[:120]}
                    for pid, created, text in rows]
        return {'session_count': len(sessions), 'sessions': sessions}


def list_workspaces(active: Path, known: list[str], paths: WorkspacePaths, *, fixed_db: Path | None,
                    include_sessions: bool, workspace: str | None) -> list[dict]:
    roots = valid_paths([str(active), *known], paths)
    candidates = dict.fromkeys(roots)
    if fixed_db is None:
        candidates.update(dict.fromkeys(_nearby(roots, paths)))
    entries = []
    for root in candidates:
        if workspace is not None and str(root) != workspace:
            continue
        try:
            if fixed_db is None and not has_database(root):
                continue
            summary = _summary(fixed_db or root / '.pm-agent/state.db', include_sessions)
        except (OSError, sqlite3.Error, ValueError, TypeError):
            if root not in roots:
                continue
            summary = {'session_count': None}
        entries.append({'path': str(root), **summary})
    return entries
