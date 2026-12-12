import hashlib
import hmac
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from pm_orchestrator import __version__, server
from pm_orchestrator.server import create_app


@pytest.fixture(autouse=True)
def clear_auth_env(monkeypatch):
    monkeypatch.delenv('PM_AUTH_TOKEN', raising=False)
    monkeypatch.delenv('PM_AUTH_TOKEN_FILE', raising=False)


def test_public_and_protected_routes(tmp_path):
    static = tmp_path / 'dist'
    static.mkdir()
    (static / 'index.html').write_text('<html>SPA</html>')
    with TestClient(create_app(tmp_path, static_dir=static, auth_token='secret')) as client:
        assert client.get('/').text == '<html>SPA</html>'
        assert client.get('/api/auth/status').json() == {'auth_required': True, 'authenticated': False}
        assert client.get('/api/health').json() == {'status': 'ok', 'version': __version__}
        for path in ('config', 'roles', 'projects', 'workspaces/browse', 'docs', 'openapi.json',
                     'projects/missing/events/stream', 'future'):
            response = client.get(f'/api/{path}')
            assert response.status_code == 401
            assert response.json() == {'detail': '未授权访问，请输入有效的访问 Token'}
        assert client.post('/api/workspace').status_code == 401
        assert client.options('/api/config', headers={
            'Origin': 'http://localhost:5173', 'Access-Control-Request-Method': 'GET'}).status_code == 200


def test_login_stream_logout_and_rotation(tmp_path):
    with TestClient(create_app(tmp_path, auth_token='secret')) as client:
        login = client.post('/api/auth/login', json={'token': ' secret '})
        assert login.status_code == 200
        assert login.json() == {'auth_required': True, 'authenticated': True}
        cookie = login.headers['set-cookie']
        for flag in ('HttpOnly', 'Max-Age=2592000', 'Path=/', 'SameSite=lax'):
            assert flag in cookie
        session = client.cookies['pm_session']
        assert session == hmac.new(b'secret', b'pm-orchestrator-web-session-v1', hashlib.sha256).hexdigest()
        assert client.get('/api/health').json()['workspace'] == str(tmp_path)
        assert client.get('/api/config').status_code == 200
        project = {'project_id': 'release', 'demo_scenario': 'devops', 'sync': True}
        assert client.post('/api/projects', json=project).status_code == 201
        assert 'project_event' in client.get('/api/projects/release/events/stream?once=true').text
        assert client.post('/api/auth/logout').json() == {'auth_required': True, 'authenticated': False}
        assert 'pm_session' not in client.cookies
        assert client.get('/api/config').status_code == 401
    with TestClient(create_app(tmp_path, auth_token='rotated')) as client:
        client.cookies.set('pm_session', session)
        assert client.get('/api/config').status_code == 401


def test_login_limit(tmp_path, monkeypatch):
    clock = SimpleNamespace(monotonic=lambda: 100)
    monkeypatch.setattr(server, 'time', clock)
    with TestClient(create_app(tmp_path, auth_token='secret')) as client:
        for _ in range(10):
            response = client.post('/api/auth/login', json={'token': '错误'})
            assert response.status_code == 401
            assert response.json()['detail'] == '访问 Token 无效'
        assert client.post('/api/auth/login', json={'token': 'secret'}).status_code == 429
        clock.monotonic = lambda: 161
        login = client.post('/api/auth/login', json={'token': 'secret'}, headers={'X-Forwarded-Proto': 'HTTPS, http'})
        assert login.status_code == 200
        assert 'Secure' in login.headers['set-cookie']


@pytest.mark.parametrize('auto', [True, False])
def test_persisted_token(tmp_path, auto):
    file = tmp_path / ('.pm-agent/auth_token' if auto else 'private/token')
    options = {'auto_token': True} if auto else {'auth_token_file': file}
    with TestClient(create_app(tmp_path, **options)) as client:
        token = file.read_text().strip()
        assert token.startswith('pm_') and len(token) == 35
        assert file.stat().st_mode & 0o777 == 0o600
        assert file.parent.stat().st_mode & 0o777 == 0o700
        assert client.get('/api/config', headers={'Authorization': f'Bearer {token}'}).status_code == 200
    with TestClient(create_app(tmp_path, **options)) as client:
        assert client.get('/api/projects', headers={'X-PM-Token': token}).status_code == 200


def test_token_precedence_and_disabled_default(tmp_path, monkeypatch):
    with TestClient(create_app(tmp_path)) as client:
        expected = {'auth_required': False, 'authenticated': True}
        assert client.get('/api/auth/status').json() == expected
        assert client.post('/api/auth/login', json={'token': ''}).json() == expected
        assert client.post('/api/auth/logout').json() == expected
    path = tmp_path / 'token'
    path.write_text(' file\n')
    monkeypatch.setenv('PM_AUTH_TOKEN_FILE', str(path))
    for explicit, env, expected in [(' explicit ', 'env', 'explicit'), (' ', ' env ', 'env'), ('', '', 'file')]:
        monkeypatch.setenv('PM_AUTH_TOKEN', env)
        with TestClient(create_app(tmp_path, auth_token=explicit)) as client:
            assert client.get('/api/config', headers={'X-PM-Token': expected}).status_code == 200
            assert client.get('/api/config', headers={'Authorization': 'Basic wrong'}).status_code == 401
