import time

import pytest
from fastapi.testclient import TestClient

from pm_orchestrator.server import create_app


@pytest.fixture
def login_client(tmp_path, monkeypatch):
    cli = tmp_path / "test-cli"
    cli.write_text("""#!/usr/bin/env python3
import sys, time
assert sys.argv[1] == 'login'
print('do-not-forward-logs')
if sys.argv[2] == '--device-auth':
    print('https://auth.openai.com/codex/device')
    print('  ABCD-12345', flush=True)
    time.sleep(20)
else:
    assert sys.argv[2] == '--no-browser'
    print('https://accounts.google.com/o/oauth2/auth?state=test', flush=True)
    sys.exit(0 if input() == 'test-code' else 1)
""")
    cli.chmod(0o700)
    monkeypatch.setenv("PM_CODEX_BIN", str(cli))
    monkeypatch.setenv("PM_ANTIGRAVITY_BIN", str(cli))
    with TestClient(create_app(tmp_path, auth_token="testing")) as client:
        assert client.post("/api/harnesses/codex/login", json={"action": "start"}).status_code == 401
        client.headers["Authorization"] = "Bearer testing"
        yield client


def test_device_auth_and_cancellation(login_client):
    url = "/api/harnesses/codex/login"
    start = {"action": "start"}
    assert login_client.post(url, json=start, headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert login_client.post("/api/harnesses/custom_api/login", json=start).status_code == 422
    response = login_client.post(url, json=start)
    assert response.headers["cache-control"] == "no-store"
    assert "do-not-forward" not in response.text
    assert response.json()["device_code"] == "ABCD-12345"
    assert login_client.post(url, json=start).status_code == 409
    assert login_client.post(url, json={"action": "cancel", "flow_id": "invalid"}).status_code == 410
    cancel = {"action": "cancel", "flow_id": response.json()["flow_id"]}
    assert login_client.post(url, json=cancel).json()["state"] == "cancelled"
    assert login_client.post(url, json=cancel).status_code == 410


@pytest.mark.parametrize("code,expected", [("test-code", "success"), ("invalid", "failed")])
def test_google_code(login_client, code, expected):
    url = "/api/harnesses/antigravity/login"
    flow = login_client.post(url, json={"action": "start"}).json()
    assert flow["url"].startswith("https://accounts.google.com/")
    body = {"flow_id": flow["flow_id"], "action": "submit"}
    assert login_client.post(url, json={**body, "code": "one\ntwo"}).status_code == 400
    response = login_client.post(url, json={**body, "code": code})
    assert code not in response.text
    for _ in range(30):
        response = login_client.post(url, json={**body, "action": "status"})
        if response.json()["state"] != "pending":
            break
        time.sleep(0.02)
    assert response.json() == {"state": expected}
