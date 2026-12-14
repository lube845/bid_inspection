"""HttpOnly Cookie 认证：登录种 Cookie、Cookie 访问、续期与退出。"""

from __future__ import annotations

from fastapi.testclient import TestClient

from app.core.config import settings
from app.main import app


def _login(client: TestClient, username: str = "admin", password: str = "admin123"):
    response = client.post(
        "/api/v1/auth/login", json={"username": username, "password": password}
    )
    assert response.status_code == 200, response.text
    return response


def test_login_keeps_json_token_and_sets_httponly_cookie():
    with TestClient(app) as client:
        response = _login(client)

        # 既有 JSON 返回保持不变（脚本 / 旧客户端继续可用）
        body = response.json()
        assert body["access_token"]
        assert body["token_type"] == "bearer"
        assert body["user"]["username"] == "admin"

        cookie = response.headers["set-cookie"].lower()
        assert settings.auth_cookie_name.lower() in cookie
        assert "httponly" in cookie
        assert "path=/" in cookie
        assert f"samesite={settings.auth_cookie_samesite}" in cookie


def test_cookie_alone_authenticates_protected_endpoint():
    with TestClient(app) as client:
        _login(client)
        # 不带 Authorization，浏览器 Cookie 自动随请求发送
        response = client.get("/api/v1/auth/me")
        assert response.status_code == 200, response.text
        assert response.json()["username"] == "admin"


def test_bearer_takes_priority_over_cookie():
    with TestClient(app) as client:
        token = _login(client).json()["access_token"]
        # 伪造 / 过期的 Cookie 不应覆盖显式传入的 Bearer
        client.cookies.set(settings.auth_cookie_name, "not-a-valid-token")
        response = client.get(
            "/api/v1/auth/me", headers={"Authorization": f"Bearer {token}"}
        )
        assert response.status_code == 200, response.text


def test_refresh_reissues_token_and_rewrites_cookie():
    with TestClient(app) as client:
        _login(client)
        response = client.post("/api/v1/auth/refresh")
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["access_token"]
        assert body["token_type"] == "bearer"
        assert body["user"]["username"] == "admin"
        assert settings.auth_cookie_name.lower() in response.headers["set-cookie"].lower()

        # 新令牌可直接用于 Bearer
        me = client.get(
            "/api/v1/auth/me",
            headers={"Authorization": f"Bearer {body['access_token']}"},
        )
        assert me.status_code == 200


def test_logout_clears_cookie_and_revokes_token():
    with TestClient(app) as client:
        token = _login(client).json()["access_token"]

        response = client.post("/api/v1/auth/logout")
        assert response.status_code == 200, response.text
        assert response.json() == {"ok": True}
        cookie = response.headers["set-cookie"].lower()
        assert settings.auth_cookie_name.lower() in cookie
        assert "max-age=0" in cookie

        # Cookie 已清除；同一 Bearer 令牌也因令牌版本递增而失效
        assert client.get("/api/v1/auth/me").status_code == 401
        assert (
            client.get(
                "/api/v1/auth/me", headers={"Authorization": f"Bearer {token}"}
            ).status_code
            == 401
        )


def test_logout_without_login_is_idempotent():
    with TestClient(app) as client:
        response = client.post("/api/v1/auth/logout")
        assert response.status_code == 200, response.text
        assert response.json() == {"ok": True}
